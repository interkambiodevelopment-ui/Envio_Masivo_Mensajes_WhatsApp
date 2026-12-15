# -*- coding: utf-8 -*-
"""
dashboard.py - Reporte de estado de Gusanito Lector.

Muestra: enviados hoy, pendientes, fallidos, bloqueados, tasa de entrega, tasa de fallos,
cupo disponible, próximo lote, alertas de Meta y (con --calidad) la calidad del número.

Uso:
    python dashboard.py
    python dashboard.py --campaña=oferta_gusanito
    python dashboard.py --calidad
"""
from __future__ import annotations

import argparse
import re
import sys
from datetime import datetime
from typing import Callable, Optional

import config
from database import Database
from guardian_agent import Guardian
from whatsapp_client import ErrorMeta, WhatsAppClient, clasificar_error

RESUMEN_CAMPANAS = """
SELECT c.id, c.nombre, c.plantilla, c.estado,
       COUNT(e.id) AS total,
       SUM(CASE WHEN e.estado = 'PENDIENTE' THEN 1 ELSE 0 END) AS pendientes,
       SUM(CASE WHEN e.estado = 'ENVIADO' THEN 1 ELSE 0 END) AS enviados,
       SUM(CASE WHEN e.estado IN ('FALLIDO', 'NO_ENTREGADO') THEN 1 ELSE 0 END) AS fallidos,
       SUM(CASE WHEN e.estado = 'BLOQUEADO' THEN 1 ELSE 0 END) AS bloqueados
FROM "campañas" c LEFT JOIN envios e ON e."campaña_id" = c.id
GROUP BY c.id ORDER BY c.id DESC LIMIT 8
"""


def _pct(parte: int, total: int) -> str:
    return f"{parte / total:.1%}" if total else "n/d"


def _fecha_lima(iso: str) -> str:
    return config.desde_iso(iso).astimezone(config.TZ).strftime("%d/%m %H:%M")


def limite_desde_tier(tier) -> Optional[int]:
    """'TIER_250' -> 250 | 'TIER_2K' -> 2000 | desconocido o ilimitado -> None."""
    m = re.fullmatch(r"TIER_(\d+)(K|M)?", str(tier or "").upper())
    if not m:
        return None
    return int(m.group(1)) * {"K": 1000, "M": 1_000_000}.get(m.group(2), 1)


def seleccionar_campana(db: Database, campana_id: Optional[int] = None,
                        nombre: Optional[str] = None) -> Optional[dict]:
    """Por ID, por nombre, o la más relevante (activas y detenidas primero)."""
    if campana_id:
        return db.obtener_campana(int(campana_id))
    if nombre:
        return db.obtener_ultima_campana_por_nombre(nombre)
    filas = db.consultar(
        """SELECT * FROM "campañas"
           ORDER BY (estado IN ('EN_CURSO', 'PROGRAMADA', 'DETENIDA')) DESC, id DESC LIMIT 1""")
    return filas[0] if filas else None


def describir_proximo(proximo: Optional[dict], ahora: datetime) -> str:
    if not proximo:
        return "no quedan lotes pendientes"
    fecha = proximo["fecha_programada"]
    base = f"lote {proximo['lote'] or '-'} ({proximo['cantidad']} mensajes)"
    if not fecha:
        return base + ", sin fecha asignada (se programa al ejecutar)"
    if fecha == config.fecha_local_str(ahora):
        hora = ahora.astimezone(config.TZ).time()
        if hora >= config.HORARIO_FIN:
            return base + ", hoy ya cerró el horario: pasará a mañana"
        if hora < config.HORARIO_INICIO:
            return base + f", hoy desde las {config.HORARIO_INICIO:%H:%M}"
        return base + ", hoy (ya dentro del horario)"
    return base + f", {fecha} desde las {config.HORARIO_INICIO:%H:%M}"


def _nombre_codigo(estado: str, codigo: str) -> str:
    if estado == "BLOQUEADO" or codigo in ("-", "", "None"):
        return ""
    return clasificar_error(codigo)["nombre"]


def _detalle_campana(db: Database, guardian: Guardian, campana: dict, ahora: datetime) -> dict:
    cid = campana["id"]
    est = db.estadisticas_campana(cid)
    aceptados = est["ENVIADO"] + est["NO_ENTREGADO"]          # los que Meta aceptó
    fallos, intentados, tasa = db.tasa_fallos_campana(cid)
    errores = db.consultar(
        """SELECT estado, COALESCE(error_code, '-') AS codigo, COUNT(*) AS n FROM envios
           WHERE "campaña_id" = ? AND estado IN ('FALLIDO', 'NO_ENTREGADO', 'BLOQUEADO')
           GROUP BY estado, codigo ORDER BY n DESC""", (cid,))
    por_dia = db.consultar(
        """SELECT fecha_programada AS fecha, COUNT(*) AS n FROM envios
           WHERE "campaña_id" = ? AND estado = 'PENDIENTE'
           GROUP BY fecha_programada ORDER BY fecha_programada""", (cid,))
    return {
        "campana": campana, "estadisticas": est, "aceptados": aceptados,
        "fallos": fallos, "intentados": intentados, "tasa_fallos": tasa,
        "errores": errores, "pendientes_por_dia": por_dia,
        "proximo": describir_proximo(db.proximo_lote_pendiente(cid), ahora),
        "freno": guardian.evaluar_freno(cid),
    }


def generar_reporte(db: Database, campana: Optional[dict] = None,
                    ahora: Optional[datetime] = None) -> dict:
    ahora = ahora or config.ahora_utc()
    guardian = Guardian(db)
    inicio, fin = config.limites_dia_local(ahora)
    return {
        "fecha_local": config.fecha_local_str(ahora),
        "hora_local": ahora.astimezone(config.TZ).strftime("%H:%M"),
        "en_horario": config.en_horario_permitido(ahora),
        "dia": db.estadisticas_dia(ahora),
        "unicos_dia": db.contar_unicos_dia(ahora),
        "unicos_24h": db.contar_unicos_24h(ahora),
        "cupo": guardian.cupo_restante(ahora),
        "bajas_hoy": db.consultar(
            "SELECT COUNT(*) AS n FROM clientes WHERE fecha_baja >= ? AND fecha_baja < ?",
            (inicio, fin))[0]["n"],
        "clientes": db.contar_clientes_por_estado(),
        "alertas": db.consultar(
            "SELECT fecha, codigo, detalle FROM log_errores WHERE origen = 'WEBHOOK_ALERTA' "
            "ORDER BY id DESC LIMIT 5"),
        "campanas": db.consultar(RESUMEN_CAMPANAS),
        "campana": _detalle_campana(db, guardian, campana, ahora) if campana else None,
    }


def imprimir_reporte(rep: dict, salida: Callable[[str], None] = print) -> None:
    d = rep["dia"]
    c = rep["clientes"]
    salida("=" * 72)
    salida(f"GUSANITO LECTOR - ESTADO    {rep['fecha_local']} {rep['hora_local']} ({config.TIMEZONE})")
    salida("=" * 72)
    salida(f"Horario de envío {config.HORARIO_INICIO:%H:%M}-{config.HORARIO_FIN:%H:%M}: "
           f"{'ABIERTO' if rep['en_horario'] else 'CERRADO'}")
    salida(f"Clientes: {c['ACTIVO_OPT_IN']} con opt_in | {c['ACTIVO_SIN_OPT_IN']} sin opt_in | "
           f"{c['BAJA']} en baja | {c['INVALIDO']} inválidos")
    salida("")
    salida("HOY")
    salida(f"  Enviados hoy ............ {d['enviados_hoy']}")
    salida(f"  Entregados hoy .......... {d['entregados_hoy']}")
    salida(f"  Fallidos hoy ............ {d['fallidos_hoy']}")
    salida(f"  Bloqueados hoy .......... {d['bloqueados_hoy']}")
    salida(f"  Bajas (STOP) hoy ........ {rep['bajas_hoy']}")
    cupo = rep["cupo"]
    salida(f"  Personas únicas hoy ..... {rep['unicos_dia']} de {config.MAX_POR_DIA}"
           f"   | ventana de 24 h: {rep['unicos_24h']} de {config.LIMITE_ROLLING_24H}")
    salida(f"  Cupo disponible ahora ... {cupo['efectivo']}")

    det = rep["campana"]
    if det is None:
        salida("")
        salida("Todavía no hay campañas. Crea una con: python main.py simular --campaña=...")
    else:
        camp, est = det["campana"], det["estadisticas"]
        salida("")
        salida(f"CAMPAÑA #{camp['id']} '{camp['nombre']}'   estado: {camp['estado']}")
        salida(f"  Plantilla ............... {camp['plantilla']}")
        salida(f"  Oferta .................. {camp['oferta']}  (vigencia: {camp['vigencia']})")
        salida(f"  Segmento ................ {camp.get('segmento') or 'todos'}")
        salida(f"  Programados ............. {est['total']}")
        salida(f"  Pendientes .............. {est['PENDIENTE']}")
        salida(f"  Enviados (aceptados) .... {det['aceptados']}")
        salida(f"  Entregados .............. {est['entregados']}   "
               f"(tasa de entrega {_pct(est['entregados'], det['aceptados'])})")
        salida(f"  Leídos .................. {est['leidos']}   "
               f"(tasa de lectura {_pct(est['leidos'], det['aceptados'])})")
        salida(f"  Fallidos / no entregados  {det['fallos']}   "
               f"(tasa de fallos {_pct(det['fallos'], det['intentados'])}; el freno actúa por encima de "
               f"{config.UMBRAL_FALLOS:.0%})")
        salida(f"  Bloqueados .............. {est['BLOQUEADO']}")
        salida(f"  Próximo lote ............ {det['proximo']}")
        if det["pendientes_por_dia"]:
            partes = [f"{f['fecha'] or 'sin fecha'}: {f['n']}" for f in det["pendientes_por_dia"]]
            salida("  Pendientes por día ...... " + " | ".join(partes))
        if det["errores"]:
            salida("  Detalle de fallos y bloqueos:")
            for e in det["errores"]:
                nombre = _nombre_codigo(e["estado"], str(e["codigo"]))
                salida(f"    {e['estado']:13} {str(e['codigo']):22} x{e['n']}  {nombre}")
        if det["aceptados"] and not est["entregados"]:
            salida("  AVISO: aún no llegó ninguna confirmación de entrega. Normal si acabas de enviar; "
                   "si pasaron minutos, revisa que el webhook esté encendido.")
        if det["freno"]:
            salida("")
            salida(f"  FRENO DE EMERGENCIA ACTIVO: {det['freno']}")
        if camp["estado"] == "DETENIDA":
            salida("")
            salida(f"  CAMPAÑA DETENIDA: {camp.get('motivo_detencion') or 'sin motivo registrado'}")
            salida("  No se enviará nada hasta que revises el motivo y la reanudes con --reanudar.")

    if rep["campanas"]:
        salida("")
        salida("CAMPAÑAS RECIENTES")
        salida(f"  {'#':>3}  {'nombre':26} {'estado':11} {'pend':>5} {'env':>5} {'fall':>5} {'bloq':>5}")
        for f in rep["campanas"]:
            salida(f"  {f['id']:>3}  {f['nombre'][:26]:26} {f['estado']:11} {f['pendientes']:>5} "
                   f"{f['enviados']:>5} {f['fallidos']:>5} {f['bloqueados']:>5}")
    if rep["alertas"]:
        salida("")
        salida("ALERTAS RECIENTES DE META")
        for a in rep["alertas"]:
            salida(f"  {_fecha_lima(a['fecha'])}  {a['codigo']}  {a['detalle'] or ''}")


def imprimir_calidad(salida: Callable[[str], None] = print) -> int:
    """Calidad del número y nivel de mensajería, directo desde Meta."""
    try:
        config.validar(requiere_api=True)
        info = WhatsAppClient().consultar_numero()
    except config.ConfigError as error:
        salida(f"No se puede consultar la calidad: {error}")
        return 1
    except ErrorMeta as error:
        salida(f"Meta respondió con un error: {error}")
        return 1
    calidad = str(info.get("quality_rating", "NA")).upper()
    tier = info.get("messaging_limit_tier", "?")
    salida("")
    salida("NÚMERO DE WHATSAPP BUSINESS")
    salida(f"  Nombre verificado ....... {info.get('verified_name', '?')}")
    salida(f"  Número .................. {info.get('display_phone_number', '?')}")
    salida(f"  Estado .................. {info.get('status', '?')}")
    salida(f"  Calidad ................. {calidad}")
    salida(f"  Nivel de mensajería ..... {tier}  (tu tope propio sigue en {config.MAX_POR_DIA}/día)")
    lectura = {
        "GREEN": "Calidad alta. Sigue con el ritmo actual.",
        "YELLOW": "Calidad media: baja el ritmo o pausa hasta que se recupere.",
        "RED": "Calidad baja: NO envíes marketing hasta que se recupere.",
    }.get(calidad)
    if lectura:
        salida(f"  Lectura ................. {lectura}")
    limite = limite_desde_tier(tier)
    if limite is not None and limite < config.LIMITE_ROLLING_24H:
        salida(f"  AVISO: tu nivel permite {limite} personas únicas por 24 h, menos que tu tope "
               f"de {config.LIMITE_ROLLING_24H}. Meta te frenará antes.")
    return 0


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Estado de Gusanito Lector")
    parser.add_argument("--campaña", "--campana", dest="campana", help="Nombre o ID de la campaña")
    parser.add_argument("--calidad", action="store_true", help="Consulta la calidad del número en Meta")
    args = parser.parse_args(argv)
    config.configurar_logging()
    db = Database()
    if args.campana:
        if args.campana.isdigit():
            campana = seleccionar_campana(db, campana_id=int(args.campana))
        else:
            campana = seleccionar_campana(db, nombre=args.campana)
        if campana is None:
            print(f"No existe la campaña {args.campana!r}.")
            return 1
    else:
        campana = seleccionar_campana(db)
    imprimir_reporte(generar_reporte(db, campana))
    return imprimir_calidad() if args.calidad else 0


if __name__ == "__main__":
    sys.exit(main())