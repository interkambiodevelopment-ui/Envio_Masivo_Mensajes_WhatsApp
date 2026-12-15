# -*- coding: utf-8 -*-
"""
scheduler_agent.py - AGENTE 1: PLANIFICADOR.

  - Divide a los clientes elegibles en días (máx. MAX_POR_DIA = 180) y lotes (máx. 45).
    Con 600 clientes: 180 / 180 / 180 / 60.
  - Permite filtrar por segmento (uno o varios).
  - Usa al Guardián para descartar desde el principio a quien no debe recibir la oferta.
  - Lo que no se envía queda PENDIENTE y pasa al día siguiente. NUNCA se recupera el atraso
    el mismo día (RECUPERAR_MISMO_DIA = False).
  - construir_plan() solo LEE la base: es lo que usa el dry-run.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

import config
import templates
from database import Database, normalizar_segmentos
from guardian_agent import BLOQUEAR, Guardian

log = logging.getLogger("scheduler")

MARGEN_DURACION = 1.15           # colchón sobre la duración estimada de un día de envío
RECUPERAR_MISMO_DIA = False      # Regla del negocio: lo atrasado NO se recupera el mismo día
DIAS_SEMANA = ("lun", "mar", "mié", "jue", "vie", "sáb", "dom")


class PlanError(Exception):
    """El plan no se puede construir o la campaña ya estaba programada."""


# ----------------------------------------------------------------------------
# Utilidades
# ----------------------------------------------------------------------------


def resolver_ruta_flyer(ruta) -> Path:
    """Ruta absoluta del flyer (las relativas se interpretan desde la carpeta del proyecto)."""
    p = Path(str(ruta or "")).expanduser()
    return p if p.is_absolute() else (config.BASE_DIR / p).resolve()


def enmascarar_telefono(telefono: str) -> str:
    t = str(telefono or "")
    return t if len(t) <= 6 else t[:3] + "*" * (len(t) - 6) + t[-3:]


def duracion_estimada_seg(cantidad: int) -> int:
    promedio = (config.DELAY_MIN_SEG + config.DELAY_MAX_SEG) / 2
    pausas = max(0, (cantidad - 1) // config.PAUSA_CADA_N)
    return int(cantidad * promedio + pausas * config.PAUSA_MINUTOS * 60)


def formatear_duracion(segundos: int) -> str:
    minutos = int(round(segundos / 60))
    return f"{minutos // 60} h {minutos % 60:02d} min"


def dividir_en_lotes(cantidad: int, tamano: Optional[int] = None) -> list[int]:
    """180 -> [45, 45, 45, 45] | 60 -> [45, 15]."""
    tamano = tamano or config.TAMANO_LOTE
    lotes = [tamano] * (cantidad // tamano)
    if cantidad % tamano:
        lotes.append(cantidad % tamano)
    return lotes


def _cabe_hoy(local: datetime, cantidad: int) -> bool:
    """¿Alcanza el horario de hoy para enviar `cantidad` mensajes con los delays y pausas?"""
    if cantidad <= 0:
        return False
    inicio = datetime.combine(local.date(), config.HORARIO_INICIO, tzinfo=config.TZ)
    fin = datetime.combine(local.date(), config.HORARIO_FIN, tzinfo=config.TZ)
    arranque = max(local, inicio)
    duracion = timedelta(seconds=duracion_estimada_seg(cantidad) * MARGEN_DURACION)
    return arranque + duracion <= fin


def _capacidad_por_tiempo_restante(ahora) -> int:
    """Bloque 8A - Cuántos mensajes caben hoy hasta las 19:00."""
    # Tiempo promedio por mensaje: delay promedio + parte de la pausa
    delay_prom = (config.DELAY_MIN_SEG + config.DELAY_MAX_SEG) / 2
    pausa_por_mensaje = (config.PAUSA_MINUTOS * 60) / config.PAUSA_CADA_N if config.PAUSA_CADA_N else 0
    seg_por_mensaje = delay_prom + pausa_por_mensaje
    if seg_por_mensaje <= 0:
        return config.MAX_POR_DIA

    lima = ahora.astimezone(config.TZ)
    fin = lima.replace(hour=config.HORARIO_FIN.hour, minute=config.HORARIO_FIN.minute, second=0, microsecond=0)
    segundos_restantes = (fin - lima).total_seconds()
    if segundos_restantes <= 0:
        return 0
    # Dejamos 5 min de colchón para no cortar pegado a las 19:00
    segundos_restantes = max(0, segundos_restantes - 300)
    return int(segundos_restantes // seg_por_mensaje)


def distribuir_en_dias(total: int, ahora, ya_enviados_hoy: int = 0, permitir_hoy: bool = True):
    """Reparte el total en días. Si hoy no cabe todo el día, manda lo que alcance y mañana sigue."""
    if total <= 0:
        return []
    hoy = config.fecha_local_str(ahora)
    distribucion = []
    restante = total

    if permitir_hoy:
        # Cupo que queda hoy = tope diario - lo que ya se envió hoy
        capacidad_hoy = min(max(0, config.MAX_POR_DIA - ya_enviados_hoy), _capacidad_por_tiempo_restante(ahora))
        # Si caben menos de 20, no vale la pena empezar hoy, se deja para mañana
        if capacidad_hoy < 20:
            capacidad_hoy = 0
        if capacidad_hoy > 0:
            tomar = min(restante, capacidad_hoy)
            distribucion.append((hoy, tomar))
            restante -= tomar

    # El resto en los días siguientes, de 180 en 180
    fecha = datetime.strptime(hoy, "%Y-%m-%d").date()
    while restante > 0:
        fecha = fecha + timedelta(days=1)
        tomar = min(restante, config.MAX_POR_DIA)
        distribucion.append((fecha.strftime("%Y-%m-%d"), tomar))
        restante -= tomar

    return distribucion


def _asignar(ids: list, distribucion: list[tuple[str, int]]) -> list[tuple]:
    """[(id, fecha, lote)]: los lotes se numeran 1..n dentro de cada día."""
    asignaciones: list[tuple] = []
    indice = 0
    for fecha, cantidad in distribucion:
        for numero, tamano in enumerate(dividir_en_lotes(cantidad), start=1):
            for _ in range(tamano):
                asignaciones.append((ids[indice], fecha, numero))
                indice += 1
    return asignaciones


# ----------------------------------------------------------------------------
# Plan
# ----------------------------------------------------------------------------


@dataclass
class DiaPlan:
    fecha: str
    cantidad: int
    lotes: list
    duracion_seg: int

    @property
    def dia_semana(self) -> str:
        return DIAS_SEMANA[datetime.strptime(self.fecha, "%Y-%m-%d").weekday()]


@dataclass
class Plan:
    campana: dict
    segmento: Optional[str] = None
    base: dict = field(default_factory=dict)
    elegibles: int = 0
    dias: list = field(default_factory=list)
    asignaciones: list = field(default_factory=list)     # (cliente_id, fecha, lote)
    excluidos: list = field(default_factory=list)        # {cliente_id, nombre, telefono, codigo, motivo}
    errores: list = field(default_factory=list)          # impiden enviar
    avisos: list = field(default_factory=list)
    ejemplos: list = field(default_factory=list)
    creados: int = 0

    @property
    def total_a_enviar(self) -> int:
        return len(self.asignaciones)


def _clientes_elegibles(db: Database, segmentos: list) -> list[dict]:
    if not segmentos:
        return db.listar_clientes_elegibles()
    vistos: dict[int, dict] = {}
    for segmento in segmentos:
        for cliente in db.listar_clientes_elegibles(segmento):
            vistos.setdefault(cliente["id"], cliente)
    return [vistos[i] for i in sorted(vistos)]


def construir_plan(db: Database, campana: dict, segmento: Optional[str] = None,
                   ahora: Optional[datetime] = None,
                   guardian: Optional[Guardian] = None) -> Plan:
    """Plan de envío SIN escribir nada en la base (lo usa el dry-run)."""
    ahora = ahora or config.ahora_utc()
    guardian = guardian or Guardian(db)
    seg_texto = segmento if segmento is not None else campana.get("segmento")
    seg_norm = normalizar_segmentos(seg_texto) if seg_texto else ""
    segmentos = [s for s in seg_norm.split("|") if s]

    plan = Plan(campana=campana, segmento=seg_norm or None, base=db.contar_clientes_por_estado())

    # --- validaciones de la campaña (errores que impiden enviar)
    try:
        templates.obtener_definicion(campana["plantilla"])
    except templates.PlantillaError as error:
        plan.errores.append(str(error))
    try:
        templates.armar_variables("Prueba", campana["oferta"], campana["vigencia"])
    except templates.PlantillaError as error:
        plan.errores.append(f"Oferta o vigencia inválidas: {error}")
    flyer = campana.get("flyer_path")
    if flyer:
        if not resolver_ruta_flyer(flyer).is_file():
            plan.errores.append(f"No encuentro el flyer: {flyer}. Colócalo en {config.CARPETA_FLYERS}")
    elif not campana.get("media_id"):
        plan.errores.append("La campaña no tiene flyer (usa --flyer flyers/tu_imagen.jpg).")

    # --- clientes
    clientes = _clientes_elegibles(db, segmentos)
    plan.elegibles = len(clientes)
    incluidos: list[dict] = []
    for cliente in clientes:
        veredicto = guardian.verificar_cliente(cliente, campana, ahora)
        if veredicto.accion == BLOQUEAR:
            plan.excluidos.append({"cliente_id": cliente["id"], "nombre": cliente["nombre"],
                                   "telefono": cliente["telefono_e164"],
                                   "codigo": veredicto.codigo, "motivo": veredicto.motivo})
        else:
            incluidos.append(cliente)
    if not incluidos:
        plan.errores.append("No hay clientes elegibles (activos con opt_in = TRUE) para esta campaña.")
        return plan

    # --- días y lotes
    ya_hoy = db.contar_unicos_dia(ahora)
    distribucion = distribuir_en_dias(len(incluidos), ahora, ya_hoy)
    for fecha, cantidad in distribucion:
        plan.dias.append(DiaPlan(fecha, cantidad, dividir_en_lotes(cantidad),
                                 duracion_estimada_seg(cantidad)))
    plan.asignaciones = _asignar([c["id"] for c in incluidos], distribucion)

    hoy = config.fecha_local_str(ahora)
    if plan.dias[0].fecha != hoy:
        plan.avisos.append("no se bloquea el día: si no cabe todo, se manda lo que alcance y mañana sigue.")
    if ya_hoy:
        plan.avisos.append(f"Hoy ya se enviaron {ya_hoy} personas únicas; el cupo de hoy se reduce.")

    # --- ejemplos de mensaje
    if not plan.errores:
        for cliente in incluidos[:3]:
            variables = templates.armar_variables(cliente["nombre"], campana["oferta"], campana["vigencia"])
            plan.ejemplos.append(templates.renderizar_body(campana["plantilla"], variables))
    return plan


def programar(db: Database, campana_id: int, segmento: Optional[str] = None,
              ahora: Optional[datetime] = None, guardian: Optional[Guardian] = None) -> Plan:
    """Crea los envíos PENDIENTE con su día y lote. Los excluidos quedan BLOQUEADO con su motivo."""
    campana = db.obtener_campana(campana_id)
    if campana is None:
        raise PlanError(f"No existe la campaña {campana_id}.")
    existentes = db.consultar('SELECT COUNT(*) AS n FROM envios WHERE "campaña_id" = ?',
                              (campana_id,))[0]["n"]
    if existentes:
        raise PlanError("Esta campaña ya está programada. Para moverla usa replanificar().")

    plan = construir_plan(db, campana, segmento, ahora, guardian)
    if plan.errores:
        raise PlanError(" | ".join(plan.errores))

    for cliente_id, fecha, lote in plan.asignaciones:
        if db.crear_envio_pendiente(cliente_id, campana_id, fecha, lote):
            plan.creados += 1
    for ex in plan.excluidos:
        envio_id = db.crear_envio_pendiente(ex["cliente_id"], campana_id)
        if envio_id:
            db.marcar_bloqueado(envio_id, ex["motivo"], ex["codigo"])
    db.actualizar_estado_campana(campana_id, "PROGRAMADA")
    log.info("Campaña %s programada: %d envíos en %d días, %d excluidos",
             campana_id, plan.creados, len(plan.dias), len(plan.excluidos))
    return plan


# ----------------------------------------------------------------------------
# Reprogramación (PENDIENTE pasa al día siguiente)
# ----------------------------------------------------------------------------


def replanificar(db: Database, campana_id: int, ahora: Optional[datetime] = None,
                 desde_manana: bool = False) -> list[tuple[str, int]]:
    """
    Reasigna día y lote a TODOS los envíos pendientes de la campaña, en su orden actual.
    desde_manana=True garantiza que nada se envíe hoy.
    """
    ahora = ahora or config.ahora_utc()
    pendientes = db.listar_envios_pendientes(campana_id)
    if not pendientes:
        return []
    distribucion = distribuir_en_dias(len(pendientes), ahora, db.contar_unicos_dia(ahora),
                                      permitir_hoy=not desde_manana)
    for envio_id, fecha, lote in _asignar([p["id"] for p in pendientes], distribucion):
        db.programar_envio(envio_id, fecha, lote)
    log.info("Campaña %s replanificada: %s", campana_id, distribucion)
    return distribucion


def normalizar_atrasos(db: Database, campana_id: int, ahora: Optional[datetime] = None) -> int:
    """Pendientes con fecha anterior a hoy (el proceso se cortó): se reprograman, no se 'recuperan'."""
    ahora = ahora or config.ahora_utc()
    hoy = config.fecha_local_str(ahora)
    atrasados = db.consultar(
        """SELECT COUNT(*) AS n FROM envios WHERE "campaña_id" = ? AND estado = 'PENDIENTE'
           AND (fecha_programada IS NULL OR fecha_programada < ?)""",
        (campana_id, hoy))[0]["n"]
    if atrasados:
        replanificar(db, campana_id, ahora, desde_manana=False)
    return atrasados


def hay_corte_hoy(db: Database, campana_id: int, ahora: Optional[datetime] = None) -> bool:
    """
    True si hoy ya salieron mensajes de esta campaña y aún quedan pendientes de hoy: eso solo ocurre
    si una ejecución anterior se cortó sin cerrar el día. Regla: lo que falta pasa a mañana.
    """
    ahora = ahora or config.ahora_utc()
    inicio, fin = config.limites_dia_local(ahora)
    enviados = db.consultar(
        """SELECT COUNT(*) AS n FROM envios WHERE "campaña_id" = ?
           AND fecha_envio >= ? AND fecha_envio < ?""", (campana_id, inicio, fin))[0]["n"]
    return enviados > 0 and db.contar_pendientes(campana_id, config.fecha_local_str(ahora)) > 0


def cerrar_dia(db: Database, campana_id: int, ahora: Optional[datetime] = None) -> list[tuple[str, int]]:
    """Todo lo pendiente pasa a partir de mañana (180 por día)."""
    return replanificar(db, campana_id, ahora, desde_manana=True)


# ----------------------------------------------------------------------------
# Salida del dry-run
# ----------------------------------------------------------------------------


def imprimir_plan(plan: Plan, salida: Callable[[str], None] = print) -> None:
    c = plan.campana
    salida("=" * 72)
    salida("SIMULACIÓN (dry-run): NO se envía nada y NO se guarda nada")
    salida("=" * 72)
    salida(f"Campaña   : {c.get('nombre')}")
    salida(f"Plantilla : {c.get('plantilla')}")
    salida(f"Oferta    : {c.get('oferta')}   (vigencia: {c.get('vigencia')})")
    salida(f"Flyer     : {c.get('flyer_path') or '(media_id existente)'}")
    salida(f"Segmento  : {plan.segmento or 'TODOS los clientes con opt_in'}")
    b = plan.base
    salida(f"Base      : {b.get('ACTIVO_OPT_IN', 0)} activos con opt_in | "
           f"{b.get('ACTIVO_SIN_OPT_IN', 0)} sin opt_in | {b.get('BAJA', 0)} en baja | "
           f"{b.get('INVALIDO', 0)} inválidos")
    salida(f"Elegibles : {plan.elegibles}  ->  se enviarán {plan.total_a_enviar}  "
           f"(excluidos por el Guardián: {len(plan.excluidos)})")
    if plan.excluidos:
        motivos: dict[str, int] = {}
        for ex in plan.excluidos:
            motivos[ex["codigo"]] = motivos.get(ex["codigo"], 0) + 1
        salida("  Motivos de exclusión: " + ", ".join(f"{k} x{v}" for k, v in motivos.items()))
        for ex in plan.excluidos[:5]:
            salida(f"    - {ex['nombre'] or '(sin nombre)'} {enmascarar_telefono(ex['telefono'])}: {ex['motivo']}")
        if len(plan.excluidos) > 5:
            salida(f"    ... y {len(plan.excluidos) - 5} más")
    if plan.dias:
        salida("")
        salida("Plan de envío:")
        for numero, d in enumerate(plan.dias, start=1):
            salida(f"  Día {numero}  {d.dia_semana} {d.fecha}   {d.cantidad:>3} mensajes   "
                   f"lotes: {'+'.join(str(x) for x in d.lotes)}   duración aprox. "
                   f"{formatear_duracion(d.duracion_seg)}")
    salida("")
    salida(f"Ritmo     : {config.DELAY_MIN_SEG}-{config.DELAY_MAX_SEG} s entre mensajes, pausa de "
           f"{config.PAUSA_MINUTOS} min cada {config.PAUSA_CADA_N}, horario "
           f"{config.HORARIO_INICIO:%H:%M}-{config.HORARIO_FIN:%H:%M} {config.TIMEZONE}")
    salida(f"Topes     : {config.MAX_POR_DIA} por día de Lima y {config.LIMITE_ROLLING_24H} en cualquier ventana de 24 h")
    if plan.ejemplos:
        salida("")
        salida("Así verán el mensaje los primeros clientes (más el flyer como imagen):")
        for ejemplo in plan.ejemplos:
            salida(f"  > {ejemplo}")
    for aviso in plan.avisos:
        salida(f"AVISO: {aviso}")
    if plan.errores:
        salida("")
        salida("ERRORES QUE IMPIDEN ENVIAR:")
        for error in plan.errores:
            salida(f"  - {error}")
    else:
        salida("")
        salida("Pendiente al enviar: el estado APPROVED de la plantilla se verifica en Meta antes del primer mensaje.")