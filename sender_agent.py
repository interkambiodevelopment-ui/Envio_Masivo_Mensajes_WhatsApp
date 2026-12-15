# -*- coding: utf-8 -*-
"""
sender_agent.py - AGENTE 2: ENVIADOR.

Envía UNO por UNO los mensajes programados para HOY:
  - delay aleatorio de 45-120 s entre mensajes y pausa de 15 min cada 45;
  - antes de cada envío pregunta al Guardián (opt_in, 7 días, horario, límites, freno);
  - guarda el message_id de Meta; reintenta con backoff exponencial solo errores transitorios;
  - FRENO DE EMERGENCIA: tasa de fallos > 10 % o 3 errores de protección => detiene TODA la campaña;
  - si un día hay muchos fallos, se detiene ESE día y lo pendiente pasa al día siguiente;
  - lo pendiente NUNCA se recupera el mismo día: pasa a mañana en modo PENDIENTE.

La confirmación manual S/N y el dry-run previo los exige main.py antes de llamar a ejecutar().
"""
from __future__ import annotations

import logging
import os
import random
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Optional

import config
import scheduler_agent as scheduler
import progreso
import templates
from database import Database
from guardian_agent import (BLOQUEAR, DETENER_CAMPANA, DETENER_DIA, DIFERIR, ENVIAR,
                            ESPERAR_CUPO, OMITIR, Guardian, Veredicto)
from whatsapp_client import ErrorMeta, PlantillaNoAprobada, WhatsAppClient

log = logging.getLogger("sender")

# Corte suave del DÍA (distinto del freno de emergencia de la campaña, que es del 10 %)
FALLOS_CONSECUTIVOS_DIA = 5       # 5 fallos seguidos => se detiene hoy
TASA_FALLOS_DIA = 0.05            # más de 5 % de fallos hoy ...
MIN_INTENTOS_TASA_DIA = 20        # ... con al menos 20 intentos hoy => se detiene hoy

MAX_ESPERA_CUPO_SEG = 3600        # espera máxima por un cupo de la ventana de 24 h
MAX_ESPERAS_CUPO = 4
MEDIA_VIDA_DIAS = 25              # el media_id de Meta caduca a los 30 días: se vuelve a subir antes


@dataclass
class ResultadoEjecucion:
    campana_id: int
    enviados: int = 0
    fallidos: int = 0
    bloqueados: int = 0
    diferidos: int = 0
    motivo_fin: str = ""
    mensaje: str = ""
    campana_detenida: bool = False
    pendientes_total: int = 0
    proximo_dia: Optional[str] = None


@dataclass
class _Contadores:
    intentos: int = 0
    fallos: int = 0
    consecutivos: int = 0


class SenderAgent:
    def __init__(self, db: Database, client: WhatsAppClient, guardian: Optional[Guardian] = None,
                 sleep_fn: Callable[[float], None] = time.sleep,
                 rand_fn: Callable[[float, float], float] = random.uniform,
                 ahora_fn: Callable[[], datetime] = config.ahora_utc,
                 salida: Callable[[str], None] = print, continuar_corte: bool = False):
        self.db = db
        # En el hosting el proceso puede cortarse y otro retoma el mismo día (ver trabajador.py)
        self.continuar_corte = continuar_corte
        self.client = client
        self.guardian = guardian or Guardian(db)
        self.sleep_fn = sleep_fn
        self.rand_fn = rand_fn
        self.ahora_fn = ahora_fn
        self.salida = salida
        self._c = _Contadores()

    # ------------------------------------------------------------------ utilidades
    def _say(self, texto: str) -> None:
        log.info(texto.strip())
        self.salida(texto)

    def _dormir(self, segundos: float) -> None:
        self.sleep_fn(max(0.0, float(segundos)))

    # ------------------------------------------------------------------ preparación
    def _asegurar_media(self, campana: dict) -> None:
        vigente = False
        if campana.get("media_id") and campana.get("media_fecha"):
            edad = self.ahora_fn() - config.desde_iso(campana["media_fecha"])
            vigente = edad < timedelta(days=MEDIA_VIDA_DIAS)
        if vigente:
            return
        ruta = scheduler.resolver_ruta_flyer(campana.get("flyer_path") or "")
        if not os.path.exists(ruta):
            raise FileNotFoundError(f"No se encontró el flyer: {ruta}")
        media_id = self.client.subir_media(ruta)
        self.db.guardar_media(campana["id"], media_id)
        self._say(f"Flyer subido a Meta (media_id {media_id}).")

    def preparar(self, campana_id: int) -> dict:
        """Plantilla APPROVED + MARKETING y flyer subido. Lanza PlantillaNoAprobada o ErrorMeta."""
        campana = self.db.obtener_campana(campana_id)
        self.client.verificar_plantilla_aprobada(campana["plantilla"])
        self._asegurar_media(campana)
        return self.db.obtener_campana(campana_id)

    def reanudar_campana(self, campana_id: int) -> None:
        """Reanuda una campaña DETENIDA (acción manual). El freno vuelve a contar desde cero."""
        campana = self.db.obtener_campana(campana_id)
        if campana is None:
            raise ValueError(f"No existe la campaña {campana_id}.")
        if campana["estado"] != "DETENIDA":
            raise ValueError(f"La campaña no está detenida (estado: {campana['estado']}).")
        self.guardian.reiniciar_freno(
            campana_id, f"Reanudada manualmente. Motivo previo: {campana.get('motivo_detencion')}")
        self.db.actualizar_estado_campana(campana_id, "PROGRAMADA")
        log.warning("Campaña %s reanudada manualmente", campana_id)

    # ------------------------------------------------------------------ ejecución
    def ejecutar(self, campana_id: int) -> ResultadoEjecucion:
        """Envía el lote de HOY de la campaña. Devuelve un resumen; nunca envía fuera de las reglas."""
        res = ResultadoEjecucion(campana_id=campana_id)
        campana = self.db.obtener_campana(campana_id)
        if campana is None:
            raise ValueError(f"No existe la campaña {campana_id}.")
        if campana["estado"] == "DETENIDA":
            res.motivo_fin = "CAMPANA_DETENIDA"
            res.campana_detenida = True
            res.mensaje = ("La campaña está DETENIDA: "
                           f"{campana.get('motivo_detencion') or 'sin motivo registrado'}. "
                           "Corrige el problema y reanúdala manualmente.")
            return res
        if campana["estado"] == "COMPLETADA":
            res.motivo_fin = "CAMPANA_COMPLETADA"
            res.mensaje = "La campaña ya está completada."
            return res

        ahora = self.ahora_fn()
        hoy = config.fecha_local_str(ahora)

        # 1) Atrasos de días anteriores: se reprograman (no se recuperan a la fuerza)
        movidos = scheduler.normalizar_atrasos(self.db, campana_id, ahora)
        if movidos:
            self._say(f"{movidos} envíos atrasados de días anteriores fueron reprogramados.")

        # 2) Ejecución cortada hoy: lo que falta pasa a mañana
        if not (scheduler.RECUPERAR_MISMO_DIA or self.continuar_corte) and \
                scheduler.hay_corte_hoy(self.db, campana_id, ahora):
            scheduler.cerrar_dia(self.db, campana_id, ahora)
            res.motivo_fin = "CORTE_PREVIO"
            res.mensaje = ("Hoy ya salió una parte y la ejecución anterior se cortó. Por seguridad "
                           "el resto pasa a mañana en modo PENDIENTE; no se recupera el mismo día.")
            return self._finalizar(res, campana_id)

        pendientes = self.db.listar_envios_pendientes(campana_id, fecha_programada=hoy)
        if not pendientes:
            res.motivo_fin = "SIN_ENVIOS_HOY"
            res.mensaje = "No hay envíos programados para hoy."
            return self._finalizar(res, campana_id)

        # 3) Horario
        if not config.en_horario_permitido(ahora):
            if ahora.astimezone(config.TZ).time() >= config.HORARIO_FIN:
                scheduler.cerrar_dia(self.db, campana_id, ahora)
                res.mensaje = "Ya pasó el horario de envío de hoy: el lote pasa a mañana."
            else:
                res.mensaje = (f"Todavía no abre la ventana de envío ({config.HORARIO_INICIO:%H:%M} "
                               f"{config.TIMEZONE}). Vuelve a ejecutar dentro del horario.")
                res.motivo_fin = "FUERA_HORARIO"
                return self._finalizar(res, campana_id)

        # 4) Plantilla aprobada y flyer
        try:
            campana = self.preparar(campana_id)
        except PlantillaNoAprobada as error:
            res.motivo_fin = "PLANTILLA_NO_APROBADA"
            res.mensaje = str(error)
            return self._finalizar(res, campana_id)
        except ErrorMeta as error:
            res.motivo_fin = "ERROR_CONFIG"
            res.mensaje = f"No se pudo preparar la campaña: {error}"
            return self._finalizar(res, campana_id)

        self.db.actualizar_estado_campana(campana_id, "EN_CURSO")
        cupo = self.guardian.cupo_restante(ahora)
        self._say(f"Campaña '{campana['nombre']}' | plantilla {campana['plantilla']} | "
                  f"{len(pendientes)} mensajes programados para hoy.")
        self._say(f"Cupo restante hoy: {cupo['dia']} (tope diario) / {cupo['rolling_24h']} (ventana de 24 h).")

        # Bloque 6: datos para la barra de progreso
        est_total = self.db.estadisticas_campana(campana_id)
        total_campana = est_total["total"]
        total_hoy = len(pendientes)
        ya_enviados_total = est_total["ENVIADO"] + est_total["NO_ENTREGADO"]
        total_dias = (total_campana + config.MAX_POR_DIA - 1) // config.MAX_POR_DIA if total_campana else 1
        dia_actual = self.db.consultar(
            'SELECT COUNT(DISTINCT fecha_programada) AS n FROM envios '
            'WHERE "campaña_id" = ? AND estado IN (\'ENVIADO\',\'NO_ENTREGADO\')', (campana_id,))[0]["n"] + 1
        progreso.mostrar_progreso(0, total_hoy, ya_enviados_total, total_campana, dia_actual, total_dias, salida=self._say)

        self._c = _Contadores()
        try:
            self._bucle(campana, pendientes, res)
            # Bloque 6: barra al final del lote
            est_final = self.db.estadisticas_campana(campana_id)
            enviados_hoy_final = est_final["ENVIADO"] + est_final["NO_ENTREGADO"] - ya_enviados_total
            enviados_total_final = est_final["ENVIADO"] + est_final["NO_ENTREGADO"]
            progreso.mostrar_progreso(enviados_hoy_final, total_hoy, enviados_total_final, total_campana, dia_actual, total_dias, salida=self._say)

        except KeyboardInterrupt:
            res.motivo_fin = "INTERRUMPIDO"
            res.mensaje = "Interrumpido por el usuario (Ctrl+C). Lo pendiente pasa a mañana."
            self._say("Interrumpido por el usuario.")
        if not res.motivo_fin:
            res.motivo_fin = "LOTE_DEL_DIA_COMPLETO"
            res.mensaje = "Se procesó todo el lote de hoy."

        # 5) Lo que quedó pendiente de hoy pasa a mañana (no se recupera hoy)
        if not res.campana_detenida and self.db.contar_pendientes(campana_id, hoy) > 0:
            dias = scheduler.cerrar_dia(self.db, campana_id, self.ahora_fn())
            if dias:
                self._say(f"Lo pendiente de hoy pasa a {dias[0][0]} en modo PENDIENTE (no se recupera hoy).")
        return self._finalizar(res, campana_id)

    # ------------------------------------------------------------------ bucle principal
    def _bucle(self, campana: dict, pendientes: list, res: ResultadoEjecucion) -> None:
        total = len(pendientes)
        debe_esperar = False
        desde_pausa = 0
        lote_actual = None

        for posicion, envio in enumerate(pendientes, start=1):
            if debe_esperar:
                if desde_pausa >= config.PAUSA_CADA_N:
                    self._say(f"--- Pausa de {config.PAUSA_MINUTOS} min tras {desde_pausa} mensajes ---")
                    self._dormir(config.PAUSA_MINUTOS * 60)
                    desde_pausa = 0
                else:
                    self._dormir(self.rand_fn(config.DELAY_MIN_SEG, config.DELAY_MAX_SEG))
                debe_esperar = False

            veredicto = self._verificar(envio)
            control = self._aplicar_veredicto(veredicto, envio, res)
            if control in ("FIN_DIA", "FIN_CAMPANA"):
                return
            if control == "SALTAR":
                continue

            if envio.get("lote") != lote_actual:
                lote_actual = envio.get("lote")
                self._say(f"Lote {lote_actual}")
            self._say(f"[{posicion}/{total}] {envio['cliente_nombre'] or '(sin nombre)'} "
                      f"{scheduler.enmascarar_telefono(envio['telefono_e164'])}")

            control = self._enviar_uno(envio, campana, res)
            if control in ("FIN_DIA", "FIN_CAMPANA"):
                return
            debe_esperar = True
            desde_pausa += 1

            # Corte suave del día por muchos fallos
            c = self._c
            if c.consecutivos >= FALLOS_CONSECUTIVOS_DIA:
                res.motivo_fin = "MUCHOS_FALLOS_DIA"
                res.mensaje = f"{c.consecutivos} fallos seguidos: se detiene HOY y lo pendiente pasa a mañana."
                self._say(res.mensaje)
                return
            if c.intentos >= MIN_INTENTOS_TASA_DIA and c.fallos / c.intentos > TASA_FALLOS_DIA:
                res.motivo_fin = "MUCHOS_FALLOS_DIA"
                res.mensaje = (f"{c.fallos} fallos en {c.intentos} intentos hoy "
                               f"({c.fallos / c.intentos:.1%}): se detiene HOY y lo pendiente pasa a mañana.")
                self._say(res.mensaje)
                return

    # ------------------------------------------------------------------ guardián
    def _verificar(self, envio: dict) -> Veredicto:
        """Pregunta al Guardián; si la ventana de 24 h está llena, espera un cupo (con tope)."""
        for _ in range(MAX_ESPERAS_CUPO):
            veredicto = self.guardian.verificar(envio, ahora=self.ahora_fn())
            if veredicto.accion != ESPERAR_CUPO:
                return veredicto
            ahora = self.ahora_fn()
            fin = datetime.combine(ahora.astimezone(config.TZ).date(), config.HORARIO_FIN, tzinfo=config.TZ)
            espera = veredicto.espera_seg
            if espera is None or espera > MAX_ESPERA_CUPO_SEG or ahora + timedelta(seconds=espera) >= fin:
                break
            self._say(f"Ventana móvil de 24 h llena ({config.LIMITE_ROLLING_24H} personas). "
                      f"Espero {espera // 60 + 1} min a que se libere un cupo...")
            self._dormir(espera)
        return Veredicto(DETENER_DIA, "LIMITE_ROLLING",
                         "No hay cupo en la ventana móvil de 24 h antes de que cierre el horario de hoy.")

    def _aplicar_veredicto(self, v: Veredicto, envio: dict, res: ResultadoEjecucion) -> Optional[str]:
        """None => se puede enviar. Si no: 'SALTAR' | 'FIN_DIA' | 'FIN_CAMPANA'."""
        if v.accion == ENVIAR:
            return None
        if v.accion == OMITIR:
            return "SALTAR"
        if v.accion == BLOQUEAR:
            self.db.marcar_bloqueado(envio["id"], v.motivo, v.codigo)
            res.bloqueados += 1
            self._say(f"   BLOQUEADO (cliente {envio['cliente_id']}): {v.motivo}")
            return "SALTAR"
        if v.accion == DIFERIR:
            res.diferidos += 1
            self._say(f"   Diferido a mañana (cliente {envio['cliente_id']}): {v.motivo}")
            return "SALTAR"
        if v.accion in (DETENER_DIA, ESPERAR_CUPO):
            res.motivo_fin = v.codigo
            res.mensaje = v.motivo
            self._say(f"Se detiene el día: {v.motivo}")
            return "FIN_DIA"
        self._detener_campana(res, v.motivo, v.codigo)
        return "FIN_CAMPANA"

    def _detener_campana(self, res: ResultadoEjecucion, motivo: str, codigo: str) -> None:
        if codigo != "CAMPANA_DETENIDA":
            self.db.actualizar_estado_campana(res.campana_id, "DETENIDA", motivo)
        res.campana_detenida = True
        res.motivo_fin = "FRENO_EMERGENCIA" if codigo == "FRENO_EMERGENCIA" else codigo
        res.mensaje = motivo
        log.error("CAMPAÑA %s DETENIDA (%s): %s", res.campana_id, codigo, motivo)
        self._say("")
        self._say("!" * 72)
        self._say(f"CAMPAÑA DETENIDA: {motivo}")
        self._say("No se enviará nada más hasta que revises el problema y la reanudes a mano.")
        self._say("!" * 72)

    # ------------------------------------------------------------------ envío de un mensaje
    def _registrar_fallo(self, res: ResultadoEjecucion, envio_id: int, codigo, detalle: str) -> None:
        self.db.marcar_fallido(envio_id, codigo, detalle)
        res.fallidos += 1
        self._c.intentos += 1
        self._c.fallos += 1
        self._c.consecutivos += 1

    def _enviar_uno(self, envio: dict, campana: dict, res: ResultadoEjecucion) -> Optional[str]:
        """
        Envía un mensaje con reintentos y backoff. Devuelve None si hubo llamada a Meta y el envío
        quedó resuelto, 'FIN_DIA' o 'FIN_CAMPANA' si hay que parar.
        """
        envio_id = envio["id"]
        telefono = envio["telefono_e164"]
        try:
            variables = templates.armar_variables(envio["cliente_nombre"], campana["oferta"], campana["vigencia"])
        except templates.PlantillaError as error:
            self._detener_campana(res, f"Variables inválidas de la campaña: {error}", "VARIABLES_INVALIDAS")
            return "FIN_CAMPANA"

        for intento in range(1 + config.MAX_REINTENTOS):
            if intento > 0:
                espera = config.BACKOFF_BASE_SEG * (2 ** (intento - 1)) + self.rand_fn(0, 5)
                self._say(f"   Reintento {intento}/{config.MAX_REINTENTOS} en {int(espera)} s...")
                self._dormir(espera)
                control = self._aplicar_veredicto(self._verificar(envio), envio, res)
                if control in ("FIN_DIA", "FIN_CAMPANA"):
                    return control
                if control == "SALTAR":
                    return None

            self.db.incrementar_intentos(envio_id)
            try:
                respuesta = self.client.enviar_plantilla_marketing(
                    telefono, campana["plantilla"], variables, campana["media_id"],
                    payloads_botones=templates.payloads_botones(campana["plantilla"]))
            except KeyboardInterrupt:
                # No sabemos si el mensaje salió: se marca para NO duplicarlo mañana
                self.db.marcar_fallido(envio_id, "INTERRUMPIDO_INCIERTO",
                                       "Interrumpido durante el envío; pudo salir. Revisa en WhatsApp Manager.")
                raise
            except ValueError as error:                      # teléfono o variable mal formados
                self.db.registrar_error(campana["id"], envio_id, "DATOS_INVALIDOS", str(error), "LOCAL")
                self.db.marcar_cliente_invalido(envio["cliente_id"], str(error))
                self._registrar_fallo(res, envio_id, "DATOS_INVALIDOS", str(error))
                self._say(f"   FALLO de datos: {error}")
                return None
            except ErrorMeta as error:
                self.db.registrar_error(campana["id"], envio_id, error.codigo,
                                        f"{error.mensaje} {error.detalle}".strip(), "API")
                info = error.info
                self._say(f"   Meta devolvió {error.codigo} ({info['nombre']}): {info['descripcion']}")
                motivo_freno = self.guardian.evaluar_freno(campana["id"])

                if info["accion"] == "BAJA_CLIENTE":
                    self.db.marcar_opt_out(telefono, f"META_{error.codigo}")
                    res.bloqueados += 1
                    resultado = "BAJA"
                elif info["accion"] == "DETENER_CAMPANA":
                    # Error de configuración: el mensaje NO es culpa del cliente, queda PENDIENTE
                    self._detener_campana(res, f"Meta {error.codigo} ({info['nombre']}): {info['descripcion']}",
                                          str(error.codigo))
                    return "FIN_CAMPANA"
                elif info["accion"] == "REINTENTAR" and intento < config.MAX_REINTENTOS and not motivo_freno:
                    continue
                else:
                    detalle = str(error)
                    if error.codigo == "TIMEOUT_INCIERTO":
                        detalle += " | Puede haber salido: verifica en WhatsApp Manager antes de reenviar."
                    self._registrar_fallo(res, envio_id, error.codigo, detalle)
                    resultado = "FALLIDO"

                if motivo_freno:
                    self._detener_campana(res, motivo_freno, "FRENO_EMERGENCIA")
                    return "FIN_CAMPANA"
                self._say(f"   Resultado: {resultado}")
                return None
            else:
                self.db.marcar_enviado(envio_id, respuesta["message_id"], self.ahora_fn())
                res.enviados += 1
                self._c.intentos += 1
                self._c.consecutivos = 0
                self._say(f"   Enviado. message_id={respuesta['message_id'][:24]}...")
                return None
        return None

    # ------------------------------------------------------------------ cierre
    def _finalizar(self, res: ResultadoEjecucion, campana_id: int) -> ResultadoEjecucion:
        res.pendientes_total = self.db.contar_pendientes(campana_id)
        siguiente = self.db.proximo_lote_pendiente(campana_id)
        res.proximo_dia = siguiente["fecha_programada"] if siguiente else None
        if not res.campana_detenida:
            estado = "COMPLETADA" if res.pendientes_total == 0 else "PROGRAMADA"
            self.db.actualizar_estado_campana(campana_id, estado)
        return res


def imprimir_resultado(res: ResultadoEjecucion, salida: Callable[[str], None] = print) -> None:
    salida("-" * 72)
    salida("RESULTADO DE LA EJECUCIÓN")
    salida(f"  Enviados ............ {res.enviados}")
    salida(f"  Fallidos ............ {res.fallidos}")
    salida(f"  Bloqueados .......... {res.bloqueados}")
    salida(f"  Diferidos ........... {res.diferidos}")
    salida(f"  Motivo de fin ....... {res.motivo_fin}")
    if res.mensaje:
        salida(f"  Detalle ............. {res.mensaje}")
    salida(f"  Pendientes en total . {res.pendientes_total}")
    if res.campana_detenida:
        salida("  La campaña quedó DETENIDA. Revisa el motivo antes de reanudar.")
    elif res.pendientes_total and res.proximo_dia:
        salida(f"  Próximo envío ....... {res.proximo_dia} (vuelve a ejecutar ese día; se pedirá confirmación)")
    elif res.pendientes_total == 0:
        salida("  Campaña completada: no quedan envíos pendientes.")