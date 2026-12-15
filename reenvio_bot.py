# -*- coding: utf-8 -*-
"""
reenvio_bot.py - Reenvía al chatbot (proyecto aparte) los mensajes de clientes que llegan al número.

Meta manda todo lo del número a una sola dirección de webhook, y esa dirección es la de este sistema.
El envío masivo procesa lo suyo (entregas, lecturas, bajas, alertas) y le pasa al chatbot solo los
mensajes de clientes que NO son bajas. Este módulo no interpreta esos mensajes: solo los entrega.

- Cada reenvío se guarda primero en la tabla `reenvios_bot` y se borra cuando el bot contesta 200.
- Si el bot no responde, el cron (trabajador.py) reintenta cada minuto durante REENVIO_MAX_HORAS;
  después se descarta, porque la ventana de 24 h para contestar ya se habría cerrado.
- El cuerpo va firmado con HMAC-SHA256 y BOT_REENVIO_SECRETO en la cabecera X-Firma-Reenvio.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
from datetime import timedelta
from typing import Optional

import requests

import config
from database import Database

log = logging.getLogger("reenvio_bot")

CABECERA_FIRMA = "X-Firma-Reenvio"
TIMEOUT = (2, 4)              # el webhook espera esto como mucho antes de contestar a Meta
REENVIO_MAX_HORAS = 20


def activo() -> bool:
    return bool(config.BOT_REENVIO_URL and config.BOT_REENVIO_SECRETO)


def firmar(cuerpo: bytes, secreto: str) -> str:
    return "sha256=" + hmac.new(secreto.encode("utf-8"), cuerpo, hashlib.sha256).hexdigest()


def _entregar(cuerpo: str, session=None) -> Optional[str]:
    """Envía un cuerpo al bot. Devuelve None si salió bien, o el motivo del fallo."""
    datos = cuerpo.encode("utf-8")
    try:
        resp = (session or requests).post(
            config.BOT_REENVIO_URL, data=datos, timeout=TIMEOUT,
            headers={"Content-Type": "application/json",
                     CABECERA_FIRMA: firmar(datos, config.BOT_REENVIO_SECRETO)},
        )
    except requests.exceptions.RequestException as exc:
        return f"sin conexión ({exc.__class__.__name__})"
    if resp.status_code != 200:
        return f"HTTP {resp.status_code}"
    return None


def reenviar(db: Database, mensajes: list[dict], session=None) -> int:
    """Guarda y entrega los mensajes. Devuelve cuántos quedaron entregados ahora. Nunca lanza excepciones."""
    if not mensajes or not activo():
        return 0
    entregados = 0
    # Si ya hay mensajes esperando, estos van detrás (el cron los entrega en orden). Y si el bot no
    # responde, no se insiste con los siguientes: el webhook tiene que contestarle a Meta enseguida.
    try:
        en_cola = bool(db.reenvios_bot_pendientes(limite=1))
    except Exception:
        en_cola = False
    for m in mensajes:
        try:
            cuerpo = json.dumps({"mensajes": [m]}, ensure_ascii=False)
            rid = db.guardar_reenvio_bot(cuerpo)
            if en_cola:
                continue
            error = _entregar(cuerpo, session)
            if error is None:
                db.borrar_reenvio_bot(rid)
                entregados += 1
            else:
                db.anotar_fallo_reenvio_bot(rid, error)
                en_cola = True
                log.warning("No pude reenviar un mensaje al chatbot (%s); lo reintenta el cron.", error)
        except Exception:
            log.exception("Error reenviando un mensaje al chatbot")
    return entregados


def reintentar_pendientes(db: Database, session=None, ahora=None) -> dict:
    """Lo llama el cron cada minuto: entrega lo que quedó pendiente y descarta lo muy antiguo."""
    resultado = {"entregados": 0, "descartados": 0, "pendientes": 0}
    if not activo():
        return resultado
    limite = (ahora or config.ahora_utc()) - timedelta(hours=REENVIO_MAX_HORAS)
    for fila in db.reenvios_bot_pendientes():
        if config.desde_iso(fila["fecha"]) < limite:
            db.borrar_reenvio_bot(fila["id"])
            resultado["descartados"] += 1
            log.error("Mensaje para el chatbot descartado tras %d intentos: %s",
                      fila["intentos"], fila["ultimo_error"])
            continue
        error = _entregar(fila["cuerpo"], session)
        if error is None:
            db.borrar_reenvio_bot(fila["id"])
            resultado["entregados"] += 1
        else:
            db.anotar_fallo_reenvio_bot(fila["id"], error)
            resultado["pendientes"] += 1
            break                     # si el bot no responde, no tiene sentido seguir probando ahora
    return resultado
