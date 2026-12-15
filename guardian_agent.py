# -*- coding: utf-8 -*-
"""
guardian_agent.py - AGENTE 3: GUARDIÁN.

Última barrera antes de CADA mensaje. Lee el estado fresco de la base de datos (así un STOP que
llegó por webhook hace un segundo se respeta) y devuelve un Veredicto con una de estas acciones:

    ENVIAR           todo en orden.
    OMITIR           el envío ya no está pendiente (lo cerró el webhook u otro proceso).
    BLOQUEAR         este cliente NO debe recibir esta campaña (STOP, sin opt-in, oferta repetida...).
    DIFERIR          hoy no; queda PENDIENTE y pasa al día siguiente.
    ESPERAR_CUPO     la ventana móvil de 24 h está llena; hay que esperar a que se libere un cupo.
    DETENER_DIA      terminó el día (fuera de horario o límite diario alcanzado).
    DETENER_CAMPANA  freno de emergencia o error de configuración.

Reglas de 7 días:
  - plantilla_oferta_gusanito y plantilla_nuevo_ingreso: NO se repite la misma oferta a un cliente
    en menos de 7 días. Cuenta como "ya enviada" cualquier salida previa de esa oferta,
    incluido un recordatorio.
  - plantilla_recordatorio_oferta: la regla NO aplica, pero solo sale 1 vez por cliente y campaña.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

import config
import templates
from database import Database

log = logging.getLogger("guardian")

ENVIAR = "ENVIAR"
OMITIR = "OMITIR"
BLOQUEAR = "BLOQUEAR"
DIFERIR = "DIFERIR"
ESPERAR_CUPO = "ESPERAR_CUPO"
DETENER_DIA = "DETENER_DIA"
DETENER_CAMPANA = "DETENER_CAMPANA"

CODIGO_REANUDADA = "REANUDADA"      # marca en log_errores: el freno cuenta desde esta marca


@dataclass(frozen=True)
class Veredicto:
    accion: str
    codigo: str = "OK"
    motivo: str = ""
    espera_seg: Optional[int] = None

    @property
    def permitido(self) -> bool:
        return self.accion == ENVIAR


class Guardian:
    def __init__(self, db: Database):
        self.db = db

    # ------------------------------------------------------------------ cliente
    @staticmethod
    def _aplica_regla_7_dias(plantilla: str) -> bool:
        try:
            return templates.obtener_definicion(plantilla).aplica_regla_7_dias
        except templates.PlantillaError:
            return True          # ante la duda, la regla más estricta

    def _ya_recibio_en_campana(self, cliente_id: int, campana_id: int) -> bool:
        filas = self.db.consultar(
            """SELECT 1 FROM envios WHERE cliente_id = ? AND "campaña_id" = ?
               AND fecha_envio IS NOT NULL LIMIT 1""",
            (cliente_id, campana_id))
        return bool(filas)

    def verificar_cliente(self, cliente: Optional[dict], campana: dict,
                          ahora: Optional[datetime] = None) -> Veredicto:
        """
        Reglas que dependen solo del cliente y de la oferta. Sirve igual para el dry-run
        (campana sin id, no escribe nada) y para el envío real.
        """
        ahora = ahora or config.ahora_utc()
        if not cliente:
            return Veredicto(BLOQUEAR, "CLIENTE_INEXISTENTE", "El cliente no existe en la base.")
        if cliente["estado"] == "BAJA":
            return Veredicto(BLOQUEAR, "OPT_OUT", "El cliente pidió BAJA: no recibe más marketing.")
        if cliente["estado"] == "INVALIDO":
            return Veredicto(BLOQUEAR, "NUMERO_INVALIDO", "El número está marcado como inválido.")
        if not cliente["opt_in"]:
            return Veredicto(BLOQUEAR, "SIN_OPT_IN", "El cliente no tiene opt_in = TRUE.")

        campana_id = campana.get("id")
        if campana_id and self._ya_recibio_en_campana(cliente["id"], campana_id):
            return Veredicto(BLOQUEAR, "YA_ENVIADO_EN_CAMPANA",
                             "Ya recibió esta campaña: máximo 1 vez por cliente y campaña.")

        if self._aplica_regla_7_dias(campana.get("plantilla", "")):
            if self.db.cliente_recibio_oferta_reciente(cliente["id"], campana.get("oferta", ""), dt=ahora):
                return Veredicto(
                    BLOQUEAR, "OFERTA_REPETIDA_7D",
                    f"Ya recibió esta misma oferta hace menos de {config.DIAS_SIN_REPETIR_OFERTA} días.")

        if self.db.cliente_fallo_hoy(cliente["id"], ahora):
            return Veredicto(DIFERIR, "FALLO_HOY",
                             "Ya falló un envío a este cliente hoy: no se reintenta el mismo día.")
        return Veredicto(ENVIAR)

    # ------------------------------------------------------------------ globales
    @staticmethod
    def _chequeo_configuracion(campana: dict) -> Optional[Veredicto]:
        if campana["plantilla"] not in config.PLANTILLAS_PERMITIDAS:
            return Veredicto(DETENER_CAMPANA, "PLANTILLA_NO_PERMITIDA",
                             f"Plantilla no permitida: {campana['plantilla']!r}.")
        if not campana.get("media_id"):
            return Veredicto(DETENER_CAMPANA, "SIN_FLYER",
                             "La campaña no tiene media_id: el flyer siempre va como header de la plantilla.")
        return None

    def _chequeo_limites(self, ahora: datetime) -> Optional[Veredicto]:
        if not config.en_horario_permitido(ahora):
            return Veredicto(
                DETENER_DIA, "FUERA_HORARIO",
                f"Fuera del horario permitido ({config.HORARIO_INICIO:%H:%M}-"
                f"{config.HORARIO_FIN:%H:%M} {config.TIMEZONE}).")
        unicos_dia = self.db.contar_unicos_dia(ahora)
        if unicos_dia >= config.MAX_POR_DIA:
            return Veredicto(DETENER_DIA, "LIMITE_DIARIO",
                             f"Se alcanzó el tope de {config.MAX_POR_DIA} personas únicas hoy.")
        unicos_24h = self.db.contar_unicos_24h(ahora)
        if unicos_24h >= config.LIMITE_ROLLING_24H:
            return Veredicto(
                ESPERAR_CUPO, "LIMITE_ROLLING",
                f"Ya hay {unicos_24h} personas únicas en las últimas 24 h (tope {config.LIMITE_ROLLING_24H}).",
                espera_seg=self.segundos_hasta_cupo(ahora))
        return None

    def cupo_restante(self, ahora: Optional[datetime] = None) -> dict:
        ahora = ahora or config.ahora_utc()
        dia = max(0, config.MAX_POR_DIA - self.db.contar_unicos_dia(ahora))
        rolling = max(0, config.LIMITE_ROLLING_24H - self.db.contar_unicos_24h(ahora))
        return {"dia": dia, "rolling_24h": rolling, "efectivo": min(dia, rolling)}

    def segundos_hasta_cupo(self, ahora: Optional[datetime] = None) -> Optional[int]:
        """Segundos hasta que la ventana móvil de 24 h libere un cupo (0 si ya hay)."""
        ahora = ahora or config.ahora_utc()
        desde = config.iso_utc(ahora - timedelta(hours=24))
        filas = self.db.consultar(
            """SELECT MAX(fecha_envio) AS ultimo FROM envios
               WHERE fecha_envio IS NOT NULL AND fecha_envio > ?
               GROUP BY cliente_id ORDER BY ultimo ASC""", (desde,))
        exceso = len(filas) - config.LIMITE_ROLLING_24H + 1
        if exceso <= 0:
            return 0
        if exceso > len(filas):
            return None
        liberacion = config.desde_iso(filas[exceso - 1]["ultimo"]) + timedelta(hours=24)
        return max(1, math.ceil((liberacion - ahora).total_seconds())) + 2

    # ------------------------------------------------------------------ freno
    def _marca_reanudacion(self, campana_id: int) -> Optional[dict]:
        filas = self.db.consultar(
            """SELECT id, fecha FROM log_errores WHERE "campaña_id" = ? AND codigo = ?
               ORDER BY id DESC LIMIT 1""", (campana_id, CODIGO_REANUDADA))
        return filas[0] if filas else None

    def reiniciar_freno(self, campana_id: int, motivo: str) -> None:
        """Tras una reanudación manual el freno cuenta solo lo que ocurra desde este momento."""
        self.db.registrar_error(campana_id, None, CODIGO_REANUDADA, motivo, "MANUAL")

    def evaluar_freno(self, campana_id: int) -> Optional[str]:
        """
        FRENO DE EMERGENCIA. Devuelve el motivo (texto) si hay que detener TODA la campaña:
          - 3 errores de la lista de protección (131047, 132000, 130429, ...), o
          - tasa de fallos > 10 % (con una muestra mínima de intentos).
        """
        marca = self._marca_reanudacion(campana_id)
        codigos = [str(c) for c in config.CODIGOS_FRENO_EMERGENCIA]
        marcas = ",".join("?" for _ in codigos)
        sql = (f'SELECT codigo, COUNT(*) AS n FROM log_errores '
               f'WHERE "campaña_id" = ? AND codigo IN ({marcas})')
        params: list = [campana_id, *codigos]
        if marca:
            sql += " AND id > ?"
            params.append(marca["id"])
        sql += " GROUP BY codigo"
        filas = self.db.consultar(sql, params)
        total = sum(f["n"] for f in filas)
        if total >= config.MAX_ERRORES_FRENO:
            detalle = ", ".join(f"{f['codigo']} x{f['n']}" for f in filas)
            return (f"Meta devolvió {total} errores de protección ({detalle}); "
                    f"el límite es {config.MAX_ERRORES_FRENO}.")

        if marca:
            fila = self.db.consultar(
                """SELECT
                     SUM(CASE WHEN estado IN ('FALLIDO', 'NO_ENTREGADO') THEN 1 ELSE 0 END) AS fallos,
                     SUM(CASE WHEN estado IN ('ENVIADO', 'FALLIDO', 'NO_ENTREGADO') THEN 1 ELSE 0 END) AS intentados
                   FROM envios
                   WHERE "campaña_id" = ? AND COALESCE(fecha_envio, fecha_actualizacion) > ?""",
                (campana_id, marca["fecha"]))[0]
            fallos, intentados = fila["fallos"] or 0, fila["intentados"] or 0
        else:
            fallos, intentados, _ = self.db.tasa_fallos_campana(campana_id)
        tasa = fallos / intentados if intentados else 0.0
        if intentados >= config.MIN_ENVIOS_PARA_TASA and tasa > config.UMBRAL_FALLOS:
            return (f"La tasa de fallos es {tasa:.1%} ({fallos} de {intentados}); "
                    f"el límite es {config.UMBRAL_FALLOS:.0%}.")
        return None

    # ------------------------------------------------------------------ veredicto final
    def verificar(self, envio: dict, ahora: Optional[datetime] = None) -> Veredicto:
        """Verificación completa justo antes de enviar. Re-lee envío, campaña y cliente de la base."""
        ahora = ahora or config.ahora_utc()
        fresco = self.db.obtener_envio(envio["id"])
        if fresco is None:
            return Veredicto(OMITIR, "ENVIO_INEXISTENTE", "El envío ya no existe.")
        campana = self.db.obtener_campana(fresco["campana_id"])
        if campana is None:
            return Veredicto(DETENER_CAMPANA, "CAMPANA_INEXISTENTE", "La campaña ya no existe.")

        if campana["estado"] == "DETENIDA":
            return Veredicto(DETENER_CAMPANA, "CAMPANA_DETENIDA",
                             campana.get("motivo_detencion") or "La campaña está detenida.")
        motivo_freno = self.evaluar_freno(campana["id"])
        if motivo_freno:
            return Veredicto(DETENER_CAMPANA, "FRENO_EMERGENCIA", motivo_freno)

        if fresco["estado"] != "PENDIENTE":
            return Veredicto(OMITIR, "NO_PENDIENTE", f"Estado actual del envío: {fresco['estado']}.")

        cliente = self.db.obtener_cliente(fresco["cliente_id"])
        veredicto = self.verificar_cliente(cliente, campana, ahora)
        if veredicto.accion != ENVIAR:
            log.info("Guardián: cliente %s -> %s (%s)", fresco["cliente_id"], veredicto.accion, veredicto.codigo)
            return veredicto

        veredicto_cfg = self._chequeo_configuracion(campana)
        if veredicto_cfg:
            return veredicto_cfg
        veredicto_lim = self._chequeo_limites(ahora)
        if veredicto_lim:
            return veredicto_lim
        return Veredicto(ENVIAR)