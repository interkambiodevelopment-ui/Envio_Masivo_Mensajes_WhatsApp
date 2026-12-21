# -*- coding: utf-8 -*-
"""
webhook_server.py - Receptor de webhooks de la WhatsApp Cloud API (Flask).

  GET  /webhook : verificación inicial de Meta (hub.challenge).
  POST /webhook : verifica la firma HMAC-SHA256 (X-Hub-Signature-256) con APP_SECRET y procesa:
      * statuses -> delivered / read / failed (actualiza la tabla envios)
      * messages -> STOP / NO / BAJA / NO QUIERO o el botón "No recibir más": opt_in = FALSE al
                    instante y bloqueo de todos sus envíos PENDIENTES. Todo mensaje entrante
                    queda registrado (abre la ventana de 24 h). Si Meta no manda el teléfono,
                    se busca por el ID de usuario aprendido de mensajes y statuses anteriores.
      * alertas  -> calidad del número, estado de plantillas, avisos de cuenta. Si hay riesgo,
                    DETIENE las campañas activas (solo se reanudan a mano).
  GET  /salud   : comprobación rápida de que el servidor está vivo.

Una firma inválida se rechaza con 403 y no se procesa nada.
Los eventos repetidos (Meta reintenta) se ignoran para no inflar el freno de emergencia.

Uso:
    python webhook_server.py                  # http://127.0.0.1:5000/webhook
    python main.py webhook --puerto 5000
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import re
import sqlite3
import sys
import unicodedata
from typing import Optional

from flask import Flask, Response, request

import config
import reenvio_bot
from database import Database
from guardian_agent import Guardian
from scheduler_agent import enmascarar_telefono

log = logging.getLogger("webhook")

MAX_BODY_BYTES = 1_000_000
ESTADOS_STATUS = ("sent", "delivered", "read", "failed")
CODIGO_OPT_OUT_MARKETING = "131050"

PLANTILLA_EVENTOS_CRITICOS = {"REJECTED", "PAUSED", "DISABLED", "FLAGGED", "PENDING_DELETION", "DELETED"}
CALIDAD_NUMERO_CRITICA = {"DOWNGRADE", "FLAGGED"}
CUENTA_PALABRAS_CRITICAS = ("VIOLATION", "DISABLED", "RESTRICT", "BAN", "SUSPEND")


# ----------------------------------------------------------------------------
# Seguridad: firma HMAC-SHA256
# ----------------------------------------------------------------------------


def verificar_firma(cuerpo: bytes, cabecera: Optional[str], secreto: str) -> bool:
    """Meta firma los bytes CRUDOS del cuerpo: 'sha256=<hex>' con HMAC-SHA256 y el App Secret."""
    if not secreto or not cabecera or not cabecera.startswith("sha256="):
        return False
    esperado = hmac.new(secreto.encode("utf-8"), cuerpo, hashlib.sha256).hexdigest()
    recibido = cabecera[len("sha256="):].strip().lower()
    return hmac.compare_digest(esperado.encode("utf-8"), recibido.encode("utf-8"))


# ----------------------------------------------------------------------------
# Detección de bajas (STOP / NO / BAJA / NO QUIERO ...)
# ----------------------------------------------------------------------------

_PREFIJOS_BAJA = (
    "STOP", "BAJA", "NO QUIERO", "YA NO QUIERO", "NO RECIBIR", "NO ME ESCRIBAN", "NO ME ENVIEN",
    "NO ME MANDEN", "NO MAS", "DEJEN DE", "DEJAR DE", "DAR DE BAJA", "QUITENME", "SAQUENME",
    "ELIMINENME", "BORRENME", "CANCELAR", "UNSUBSCRIBE",
)
_TOKENS_BAJA = {"STOP", "BAJA", "UNSUBSCRIBE"}


def _normalizar_texto(texto) -> str:
    """'No quiero más!!' -> 'NO QUIERO MAS' (mayúsculas, sin tildes, sin signos ni emojis)."""
    t = unicodedata.normalize("NFD", str(texto or ""))
    t = "".join(c for c in t if unicodedata.category(c) != "Mn").upper()
    t = re.sub(r"[^A-Z0-9\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def es_baja(texto) -> bool:
    """
    True si el mensaje pide no recibir más marketing. Se prefiere equivocarse hacia la baja:
    perder una venta cuesta menos que un reporte de spam.
    """
    t = _normalizar_texto(texto)
    if not t:
        return False
    if t in config.PALABRAS_OPT_OUT:
        return True
    if any(t == p or t.startswith(p + " ") for p in _PREFIJOS_BAJA):
        return True
    palabras = t.split()
    return len(palabras) <= 6 and any(p in _TOKENS_BAJA for p in palabras)


# Detección acotada: solo bajas explícitas. Se usa con quien no recibió una campaña hace poco, porque
# esa persona suele estar conversando con el chatbot: "no quiero recibir el pedido en casa", "no me
# envíen el libro a Surco" o "no gracias" no son bajas. (Misma regla que es_baja_bot del chatbot.)
_BAJA_RELLENO = frozenset({
    "POR", "FAVOR", "PORFA", "PORFAVOR", "PLS", "PLEASE", "GRACIAS", "YA", "OK", "AHORA", "MISMO",
    "MAS", "YO", "QUIERO", "DESEO", "SOLICITO", "PIDO",
})
_BAJA_EXACTA = frozenset({
    "STOP", "BAJA", "UNSUBSCRIBE", "DESUSCRIBIR", "DESUSCRIBIRME", "CANCELAR SUSCRIPCION",
    "LA BAJA", "DAR DE BAJA", "DARME DE BAJA", "DENME DE BAJA",
    "NO RECIBIR", "NO ME ESCRIBAN", "NO ME ESCRIBAS", "NO ME MOLESTEN", "NO MOLESTEN",
    "NO ME ENVIEN", "NO ME MANDEN", "NO ME ENVIES", "NO ME MANDES",
    "DEJEN DE ESCRIBIRME", "DEJEN DE MOLESTARME", "DEJEN DE MOLESTAR", "DEJEN DE ESCRIBIR",
    "DEJEN DE ENVIARME", "DEJEN DE MANDARME",
})
_OBJETO_MENSAJES = (
    r"(MENSAJES?|PROMOCIONES|PROMOS?|OFERTAS|PUBLICIDAD|NOTIFICACIONES|SPAM|CAMPANAS|"
    r"WHATSAPPS?|WSPS?|NOVEDADES|ANUNCIOS|CADENAS)\b"
)
_DETERMINANTE = r"((SUS|TUS|SU|TU|ESTOS|ESOS|ESTAS|ESAS|LOS|LAS)\s+)?"
_BAJA_FRASES = tuple(re.compile(p) for p in (
    r"\b(DAR|DARME|DARNOS|DENME|DEME|DEN)\s+DE\s+BAJA\b",
    r"\bNO\s+(QUIERO|DESEO|QUISIERA)\s+(SEGUIR\s+)?(RECIBIR|RECIBIENDO)\s+(MAS\s+)?"
    + _DETERMINANTE + _OBJETO_MENSAJES,
    r"\bNO\s+(QUIERO|DESEO|QUISIERA)\s+MAS\s+" + _DETERMINANTE + _OBJETO_MENSAJES,
    r"\bNO\s+ME\s+(ENVIEN|MANDEN|ENVIES|MANDES|ESCRIBAN)\s+(MAS\s+)?" + _DETERMINANTE + _OBJETO_MENSAJES,
    r"\b(DEJEN|DEJA|DEJAR)\s+DE\s+(ESCRIBIRME|MOLESTARME|ESCRIBIRNOS)\b",
    r"\b(DEJEN|DEJA|DEJAR)\s+DE\s+(ENVIARME|MANDARME)\s+(MAS\s+)?" + _DETERMINANTE + _OBJETO_MENSAJES,
    r"\b(QUITENME|SAQUENME|ELIMINENME|BORRENME|QUITAME|SACAME|ELIMINAME|BORRAME)\s+DE\s+"
    r"(LA|SU|TU|SUS|ESTA|ESA)\s+(LISTA|LISTAS|BASE|DIFUSION)\b",
))


def es_baja_explicita(texto) -> bool:
    """True solo si el mensaje es entero una orden de baja o nombra los mensajes, promociones o la lista."""
    t = _normalizar_texto(texto)
    if not t:
        return False
    if " ".join(p for p in t.split() if p not in _BAJA_RELLENO) in _BAJA_EXACTA:
        return True
    return any(r.search(t) for r in _BAJA_FRASES)


def _pide_baja(db: Database, telefono: str, texto: str, payload: str) -> bool:
    """
    El botón «No recibir más» siempre es baja. Con texto, la detección amplia (es_baja) solo se usa si
    esa persona recibió una campaña en las últimas VENTANA_BAJA_AMPLIA_HORAS, o si no se sabe su
    teléfono; si no, solo cuentan las bajas explícitas.
    """
    if payload == config.PAYLOAD_NO_RECIBIR:
        return True
    if not telefono or db.recibio_campana_reciente(telefono, config.VENTANA_BAJA_AMPLIA_HORAS):
        return es_baja(texto)
    return es_baja_explicita(texto)


# ID de usuario de Meta ("PE.13491208655302741918"; el de empresa, "PE.ENT.…").
_ES_ID_DE_USUARIO = re.compile(r"[A-Z]{2}\.[A-Za-z0-9.]{4,100}")


def _a_e164(wa_id) -> str:
    if re.match(r"\s*[A-Za-z]{2}\.", str(wa_id or "")):   # ID de usuario de Meta (PE.123...), no un teléfono
        return ""
    digitos = re.sub(r"\D", "", str(wa_id or ""))
    return "+" + digitos if digitos else ""


def _texto_y_payload(msg: dict) -> tuple[str, str]:
    """(texto visible, payload) de un mensaje entrante; el botón de plantilla llega como type 'button'."""
    tipo = msg.get("type")
    if tipo == "text":
        return (msg.get("text") or {}).get("body", ""), ""
    if tipo == "button":
        boton = msg.get("button") or {}
        return boton.get("text", ""), boton.get("payload", "")
    if tipo == "interactive":
        interactivo = msg.get("interactive") or {}
        respuesta = interactivo.get("button_reply") or interactivo.get("list_reply") or {}
        return respuesta.get("title", ""), respuesta.get("id", "")
    return "", ""


def _archivo_del_mensaje(msg: dict) -> dict:
    """media_id, tipo MIME y pie de una foto o documento entrante; {} si el mensaje no trae archivo."""
    tipo = msg.get("type")
    if tipo not in ("image", "document"):
        return {}
    datos = msg.get(tipo) or {}
    media_id = str(datos.get("id") or "").strip()
    if not media_id:
        return {}
    return {"media_id": media_id, "mime_type": str(datos.get("mime_type") or ""),
            "pie": str(datos.get("caption") or "").strip()}


def _anuncio_del_mensaje(msg: dict) -> dict:
    """
    Anuncio de Facebook o Instagram desde el que escribió el cliente (Meta lo manda en "referral", solo en su primer
    mensaje desde el anuncio); {} si no viene de uno.
    """
    ref = msg.get("referral")
    if not isinstance(ref, dict) or not str(ref.get("source_id") or "").strip():
        return {}
    return {"id": str(ref["source_id"]).strip()[:64], "titulo": str(ref.get("headline") or "")[:300],
            "texto": str(ref.get("body") or "")[:1500], "enlace": str(ref.get("source_url") or "")[:500]}


# ----------------------------------------------------------------------------
# Procesamiento de eventos
# ----------------------------------------------------------------------------


def _vincular(db: Database, user_id: str, telefono: str) -> None:
    """Aprende ID de Meta -> teléfono; si ese ID tenía una baja esperando, se aplica aquí."""
    if not user_id or not telefono:
        return
    baja = db.vincular_usuario(user_id, telefono)
    if baja:
        log.warning("BAJA registrada: %s (la pidió antes sin teléfono) | envíos pendientes bloqueados: %d",
                    enmascarar_telefono(telefono), baja["envios_bloqueados"])


def procesar_mensaje_entrante(db: Database, msg: dict, nombre_contacto: str = "") -> dict:
    telefono = _a_e164(msg.get("from"))
    viene_telefono = bool(telefono)
    user_id = str(msg.get("from_user_id") or "").strip()
    texto, payload = _texto_y_payload(msg)
    if telefono:
        _vincular(db, user_id, telefono)
    elif user_id:
        telefono = db.telefono_de_usuario(user_id) or ""
    pide_baja = _pide_baja(db, telefono, texto, payload)
    # Diagnóstico sin datos personales: ni el texto ni el número completo.
    log.info("Mensaje entrante: tipo=%s | teléfono=%s | id de usuario=%s | con texto=%s | pide baja=%s",
             msg.get("type"), enmascarar_telefono(telefono) if viene_telefono else "NO VIENE",
             "sí" if user_id else "no", "sí" if texto else "no",
             "sí" if pide_baja else "no")
    if telefono and not viene_telefono:
        log.info("Teléfono reconocido por su ID de usuario: %s", enmascarar_telefono(telefono))
    if not telefono:
        # Meta omite el teléfono de quien usa nombre de usuario y no ha hablado antes con el negocio.
        if pide_baja:
            if user_id:
                db.guardar_baja_pendiente(
                    user_id, "BOTON_NO_RECIBIR" if payload == config.PAYLOAD_NO_RECIBIR
                    else "TEXTO:" + _normalizar_texto(texto)[:30])
            log.error("BAJA SIN TELÉFONO: alguien pidió la baja pero Meta no envió su número. Míralo en el "
                      "WhatsApp del negocio y dale de baja con: main.py baja NUMERO")
            db.registrar_error(None, None, "BAJA_SIN_TELEFONO",
                               f"Usuario {user_id or 'desconocido'}", "WEBHOOK")
            return {"accion": "BAJA_SIN_TELEFONO"}
        if not _ES_ID_DE_USUARIO.fullmatch(user_id):
            return {"accion": "IGNORADO"}
        # Sin número pero con su ID de usuario: el chatbot le responde con ese ID (Meta lo acepta en "recipient").
        # No abre la ventana de las campañas: estas solo se envían a números.
        log.info("Mensaje sin número: se pasa al chatbot con el ID de usuario.")
    if telefono:
        db.registrar_mensaje_entrante(telefono)      # abre la ventana de 24 h

    if pide_baja:
        por_boton = payload == config.PAYLOAD_NO_RECIBIR
        motivo = "BOTON_NO_RECIBIR" if por_boton else "TEXTO:" + _normalizar_texto(texto)[:30]
        resultado = db.marcar_opt_out(telefono, motivo)
        log.warning("BAJA registrada: %s (%s) | envíos pendientes bloqueados: %d",
                    enmascarar_telefono(telefono), motivo, resultado["envios_bloqueados"])
        return {"accion": "BAJA", "telefono": telefono, **resultado}

    # Todo lo que no es baja le corresponde al chatbot: este sistema solo se lo pasa.
    reenvio = {
        "id": str(msg.get("id") or ""),
        "telefono": telefono,
        "usuario": user_id,
        "nombre": nombre_contacto,
        "tipo": str(msg.get("type") or ""),
        "texto": texto,
        "payload": payload,
        "fecha": str(msg.get("timestamp") or ""),
    }
    archivo = _archivo_del_mensaje(msg)
    if archivo:
        # Foto o documento: el chatbot lo descarga con este id para que la IA lo lea. El pie de foto va como
        # texto (no cuenta para la baja: la baja ya se decidió arriba con el texto del mensaje).
        reenvio.update(archivo)
        if not reenvio["texto"] and archivo.get("pie"):
            reenvio["texto"] = archivo["pie"]
    anuncio = _anuncio_del_mensaje(msg)
    if anuncio:
        reenvio["anuncio"] = anuncio                 # el chatbot muestra el libro de ese anuncio
    accion = "INTERES" if payload == config.PAYLOAD_VER_OFERTA else "MENSAJE"
    if accion == "INTERES":
        # El chatbot muestra la oferta en la que se pulsó el botón: solo le pasamos cuál era.
        oferta = db.oferta_de_envio(str((msg.get("context") or {}).get("id") or ""), telefono)
        if oferta:
            reenvio["oferta"] = oferta
    return {"accion": accion, "telefono": telefono, "reenvio": reenvio}


def procesar_status(db: Database, st: dict) -> dict:
    estado = str(st.get("status", "")).lower()
    message_id = st.get("id")
    if not message_id or estado not in ESTADOS_STATUS:
        return {"accion": "IGNORADO"}
    # El envío guardado manda; recipient_id sirve si el aviso llega antes de guardar el message_id.
    telefono = db.telefono_por_message_id(message_id) or _a_e164(st.get("recipient_id"))
    _vincular(db, str(st.get("recipient_user_id") or "").strip(), telefono)
    if estado == "sent":
        return {"accion": "ENVIADO_CONFIRMADO"}     # el envío ya quedó ENVIADO al llamar a la API

    marca = st.get("timestamp")
    try:
        marca = int(marca) if marca is not None else None
    except (TypeError, ValueError):
        marca = None

    if estado in ("delivered", "read"):
        r = db.actualizar_estado_webhook(message_id, estado, marca)
        return {"accion": estado.upper() if r else "DESCONOCIDO"}

    # --- failed
    err = (st.get("errors") or [{}])[0] or {}
    codigo = err.get("code")
    detalle = " | ".join(str(x) for x in (
        err.get("title"), err.get("message"), (err.get("error_data") or {}).get("details")) if x)

    previo = db.consultar("SELECT estado, error_code FROM envios WHERE message_id_meta = ?", (message_id,))
    if previo and previo[0]["estado"] == "NO_ENTREGADO" and str(previo[0]["error_code"]) == str(codigo):
        return {"accion": "DUPLICADO"}           # reintento de Meta: no se cuenta dos veces

    r = db.actualizar_estado_webhook(message_id, "failed", marca, codigo, detalle)
    if r is None:
        return {"accion": "DESCONOCIDO"}
    log.warning("Mensaje no entregado (envío %s): código %s %s", r["envio_id"], codigo, detalle[:120])

    if str(codigo) == CODIGO_OPT_OUT_MARKETING:  # el cliente ya no acepta marketing
        if telefono:
            db.marcar_opt_out(telefono, "META_" + CODIGO_OPT_OUT_MARKETING)

    motivo = Guardian(db).evaluar_freno(r["campana_id"])
    if motivo:
        campana = db.obtener_campana(r["campana_id"])
        if campana and campana["estado"] in ("PROGRAMADA", "EN_CURSO"):
            db.actualizar_estado_campana(r["campana_id"], "DETENIDA", motivo)
            log.error("CAMPAÑA %s DETENIDA por el webhook: %s", r["campana_id"], motivo)
    return {"accion": "FALLIDO", "codigo": codigo}


def _detener_campanas(db: Database, motivo: str, plantilla: Optional[str] = None) -> int:
    sql = 'SELECT id FROM "campañas" WHERE estado IN (\'PROGRAMADA\', \'EN_CURSO\')'
    params: list = []
    if plantilla:
        sql += " AND plantilla = ?"
        params.append(plantilla)
    ids = [f["id"] for f in db.consultar(sql, params)]
    for campana_id in ids:
        db.actualizar_estado_campana(campana_id, "DETENIDA", motivo[:300])
        log.error("CAMPAÑA %s DETENIDA por alerta de Meta: %s", campana_id, motivo)
    return len(ids)


def procesar_eco(db: Database, eco: dict) -> dict:
    """
    Mensaje que alguien del negocio mandó desde la app WhatsApp Business (coexistencia: Meta lo avisa
    en el campo smb_message_echoes). No es de un cliente: no abre ventana ni cuenta como baja. Solo se
    le pasa al chatbot, para que sepa que una persona ya está atendiendo ese chat y no responda encima.
    """
    telefono = _a_e164(eco.get("to"))
    usuario = str(eco.get("to_user_id") or "").strip()
    if not telefono and not _ES_ID_DE_USUARIO.fullmatch(usuario):
        return {"accion": "IGNORADO"}
    texto, _payload = _texto_y_payload(eco)
    tipo = str(eco.get("type") or "")
    log.info("Respuesta desde la app WhatsApp Business a %s (tipo %s).",
             enmascarar_telefono(telefono) if telefono else "un cliente sin número", tipo)
    return {"accion": "ECO", "telefono": telefono, "reenvio": {
        "id": str(eco.get("id") or ""),
        "telefono": telefono,
        "usuario": usuario,
        "nombre": "",
        "tipo": tipo,
        "texto": texto or (f"[{tipo}]" if tipo else ""),
        "payload": "",
        "fecha": str(eco.get("timestamp") or ""),
        "eco": True,
    }}


def procesar_alerta(db: Database, campo: str, valor: dict) -> dict:
    """Calidad del número, estado/calidad de plantillas y avisos de cuenta."""
    critico = False
    alcance: Optional[str] = None            # nombre de plantilla, o None = todas las campañas activas
    codigo = campo.upper()
    detalle = ""

    if campo == "message_template_status_update":
        evento = str(valor.get("event", "")).upper()
        nombre = str(valor.get("message_template_name", ""))
        codigo = f"PLANTILLA_{evento or 'ACTUALIZACION'}"
        detalle = f"{nombre}: {valor.get('reason') or 'sin motivo'}"
        critico = evento in PLANTILLA_EVENTOS_CRITICOS and nombre in config.PLANTILLAS_PERMITIDAS
        alcance = nombre
    elif campo == "message_template_quality_update":
        nueva = str(valor.get("new_quality_score", "")).upper()
        nombre = str(valor.get("message_template_name", ""))
        codigo = f"PLANTILLA_CALIDAD_{nueva or 'DESCONOCIDA'}"
        detalle = f"{nombre}: de {valor.get('previous_quality_score', '?')} a {nueva or '?'}"
        critico = nueva == "RED" and nombre in config.PLANTILLAS_PERMITIDAS
        alcance = nombre
    elif campo == "phone_number_quality_update":
        evento = str(valor.get("event", "")).upper()
        codigo = f"NUMERO_{evento or 'ACTUALIZACION'}"
        detalle = f"nivel actual: {valor.get('current_limit', '?')}"
        critico = evento in CALIDAD_NUMERO_CRITICA
    elif campo == "account_update":
        evento = str(valor.get("event", "")).upper()
        codigo = f"CUENTA_{evento or 'ACTUALIZACION'}"
        critico = any(p in evento for p in CUENTA_PALABRAS_CRITICAS)
    elif campo == "account_review_update":
        decision = str(valor.get("decision", "")).upper()
        codigo = f"REVISION_{decision or 'ACTUALIZACION'}"
        critico = decision == "REJECTED"
    else:
        log.debug("Campo de webhook ignorado: %s", campo)
        return {"accion": "IGNORADO"}

    db.registrar_error(None, None, codigo, detalle, "WEBHOOK_ALERTA")
    log.warning("ALERTA de Meta: %s %s", codigo, detalle)
    detenidas = 0
    if critico:
        detenidas = _detener_campanas(db, f"Alerta de Meta: {codigo} {detalle}".strip(), alcance)
    return {"accion": "ALERTA", "codigo": codigo, "campanas_detenidas": detenidas}


def _seguro(resumen: dict, funcion, *args) -> dict:
    """Un evento defectuoso no debe tumbar a los demás. Un bloqueo de SQLite sí se propaga (Meta reintenta)."""
    try:
        return funcion(*args)
    except sqlite3.OperationalError:
        raise
    except Exception:
        log.exception("Error procesando un evento del webhook")
        resumen["errores"] += 1
        return {"accion": "ERROR"}


def procesar_payload(db: Database, datos) -> dict:
    resumen = {"statuses": 0, "mensajes": 0, "bajas": 0, "alertas": 0, "errores": 0, "al_bot": 0}
    if not isinstance(datos, dict) or datos.get("object") != "whatsapp_business_account":
        return resumen
    para_bot: list[dict] = []
    for entrada in datos.get("entry") or []:
        for cambio in entrada.get("changes") or []:
            campo = cambio.get("field")
            valor = cambio.get("value") or {}
            if campo == "messages":
                pid = (valor.get("metadata") or {}).get("phone_number_id")
                if config.PHONE_NUMBER_ID and pid and str(pid) != config.PHONE_NUMBER_ID:
                    log.debug("Evento de otro número de la WABA ignorado.")
                    continue
                for st in valor.get("statuses") or []:
                    _seguro(resumen, procesar_status, db, st)
                    resumen["statuses"] += 1
                nombres: dict[str, str] = {}
                for c in valor.get("contacts") or []:
                    if isinstance(c, dict):
                        perfil = c.get("profile") or {}
                        nombre = str(perfil.get("name") or perfil.get("username") or "")
                        for clave in (c.get("wa_id"), c.get("user_id")):
                            if clave:
                                nombres[str(clave)] = nombre
                for msg in valor.get("messages") or []:
                    nombre = nombres.get(str(msg.get("from") or ""), "") or nombres.get(str(msg.get("from_user_id") or ""), "")
                    r = _seguro(resumen, procesar_mensaje_entrante, db, msg, nombre)
                    resumen["mensajes"] += 1
                    resumen["bajas"] += 1 if r.get("accion") == "BAJA" else 0
                    if r.get("reenvio"):
                        para_bot.append(r["reenvio"])
            elif campo == "smb_message_echoes":
                pid = (valor.get("metadata") or {}).get("phone_number_id")
                if config.PHONE_NUMBER_ID and pid and str(pid) != config.PHONE_NUMBER_ID:
                    continue
                for eco in valor.get("message_echoes") or []:
                    r = _seguro(resumen, procesar_eco, db, eco)
                    if r.get("reenvio"):
                        para_bot.append(r["reenvio"])
                        resumen["ecos"] = resumen.get("ecos", 0) + 1
            else:
                r = _seguro(resumen, procesar_alerta, db, str(campo), valor)
                resumen["alertas"] += 1 if r.get("accion") == "ALERTA" else 0
    if para_bot:
        resumen["al_bot"] = reenvio_bot.reenviar(db, para_bot)
    return resumen


# ----------------------------------------------------------------------------
# Aplicación Flask
# ----------------------------------------------------------------------------


def crear_app(db: Optional[Database] = None, app_secret: Optional[str] = None,
              verify_token: Optional[str] = None) -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_BODY_BYTES
    if db is None:
        db = Database()
    secreto = config.APP_SECRET if app_secret is None else app_secret
    token = config.WEBHOOK_VERIFY_TOKEN if verify_token is None else verify_token

    @app.get("/salud")
    def salud():
        return Response("ok", status=200, mimetype="text/plain")

    @app.get("/webhook")
    def verificar():
        modo = request.args.get("hub.mode", "")
        recibido = request.args.get("hub.verify_token", "")
        reto = request.args.get("hub.challenge", "")
        if modo == "subscribe" and token and hmac.compare_digest(
                recibido.encode("utf-8"), token.encode("utf-8")):
            log.info("Webhook verificado por Meta.")
            return Response(reto, status=200, mimetype="text/plain")
        log.warning("Verificación de webhook rechazada (token incorrecto).")
        return Response("Token inválido", status=403, mimetype="text/plain")

    @app.post("/webhook")
    def recibir():
        cuerpo = request.get_data(cache=False)      # la firma se calcula sobre estos bytes exactos
        if not verificar_firma(cuerpo, request.headers.get("X-Hub-Signature-256"), secreto):
            log.warning("Webhook RECHAZADO: firma HMAC inválida (origen %s).", request.remote_addr)
            return Response("Firma inválida", status=403, mimetype="text/plain")
        try:
            datos = json.loads(cuerpo.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return Response("JSON inválido", status=400, mimetype="text/plain")
        try:
            resumen = procesar_payload(db, datos)
        except sqlite3.OperationalError as error:
            log.error("Base de datos ocupada; pido a Meta que reintente: %s", error)
            return Response("Reintentar", status=500, mimetype="text/plain")
        log.info("Webhook procesado: %s", resumen)
        return Response("EVENT_RECEIVED", status=200, mimetype="text/plain")

    return app


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Servidor de webhooks de Gusanito Lector")
    parser.add_argument("--host", default="127.0.0.1",
                        help="127.0.0.1 es lo más seguro cuando usas un túnel (ngrok, cloudflared)")
    parser.add_argument("--puerto", type=int, default=config.WEBHOOK_PORT)
    args = parser.parse_args(argv)

    config.configurar_logging()
    try:
        config.validar(requiere_api=False, requiere_webhook=True)
    except config.ConfigError as error:
        print(f"ERROR: {error}")
        return 1

    app = crear_app()
    print(f"Webhook escuchando en http://{args.host}:{args.puerto}/webhook  (comprobación: /salud)")
    print("Meta necesita una URL pública HTTPS que apunte aquí (túnel). Ctrl+C para detener.")
    try:
        from waitress import serve
    except ImportError:
        log.warning("waitress no está instalado; uso el servidor de desarrollo de Flask "
                    "(recomendado: pip install waitress).")
        app.run(host=args.host, port=args.puerto)
    else:
        serve(app, host=args.host, port=args.puerto, threads=4)
    return 0


if __name__ == "__main__":
    sys.exit(main())