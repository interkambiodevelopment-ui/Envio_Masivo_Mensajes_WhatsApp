# -*- coding: utf-8 -*-
"""
progreso.py - Barra de progreso + resumen del día (Bloque 6, amistoso).
No toca la lógica de envío, solo muestra por dónde vas.
"""
from __future__ import annotations
from datetime import datetime
import config

def mostrar_progreso(enviados_hoy: int, total_hoy: int, enviados_total: int, total_campana: int,
                     dia_actual: int, total_dias: int, salida=print) -> None:
    """Una línea: Día 3 de 13 | Hoy 120/180 | Total 660/2200 | Faltan ~1h 40min"""
    if total_hoy <= 0:
        return
    pct_hoy = enviados_hoy / total_hoy * 100
    faltan = max(0, total_hoy - enviados_hoy)
    # Estimación: ~75 seg por mensaje en promedio (45-120 + pausas repartidas)
    mins = int(faltan * 75 / 60)
    barra_llena = int(pct_hoy // 10)
    barra = "█" * barra_llena + "░" * (10 - barra_llena)
    salida(f"Día {dia_actual} de {total_dias} | Hoy {enviados_hoy}/{total_hoy} [{barra}] {pct_hoy:.0f}% "
           f"| Total {enviados_total}/{total_campana} | Faltan {faltan} (~{mins//60}h {mins%60:02d}min)")

def imprimir_resumen_dia(db, campana: dict, ahora: datetime, salida=print) -> None:
    """Resumen al final del día, sin tener que correr 'estado' a mano."""
    from database import Database
    from guardian_agent import Guardian
    cid = campana["id"]
    est = db.estadisticas_campana(cid)
    dia = db.estadisticas_dia(ahora)
    total = est["total"]
    enviados_total = est["ENVIADO"] + est["NO_ENTREGADO"]
    pendientes = est["PENDIENTE"]
    # Día actual = cuántos días ya tienen enviados
    dias_con_envio = db.consultar(
        'SELECT COUNT(DISTINCT fecha_programada) AS n FROM envios '
        'WHERE "campaña_id" = ? AND estado IN (\'ENVIADO\',\'NO_ENTREGADO\')', (cid,))[0]["n"]
    total_dias = (total + config.MAX_POR_DIA - 1) // config.MAX_POR_DIA if total else 1
    salida("")
    salida("=" * 72)
    salida(f"RESUMEN DEL DÍA - Campaña '{campana['nombre']}'")
    salida("=" * 72)
    salida(f"Hoy: {dia['enviados_hoy']} enviados | {dia['entregados_hoy']} entregados | "
           f"{dia['fallidos_hoy']} fallidos | {dia['bloqueados_hoy']} bloqueados")
    salida(f"Total: {enviados_total} de {total} enviados | {pendientes} pendientes")
    salida(f"Avance: Día {dias_con_envio} de {total_dias} | Quedan {pendientes} mensajes")
    if pendientes:
        salida(f"Mañana: salen hasta {min(pendientes, config.MAX_POR_DIA)} mensajes. "
               f"Comando: py main.py mañana --campaña={campana['nombre']}")
    else:
        salida("¡Campaña terminada! Ya no queda nada pendiente.")
    freno = Guardian(db).evaluar_freno(cid)
    if freno:
        salida(f"FRENO ACTIVO: {freno}")
    else:
        salida("Calidad: revisa con 'py main.py estado --calidad' (GREEN = puedes seguir)")
    salida("=" * 72)