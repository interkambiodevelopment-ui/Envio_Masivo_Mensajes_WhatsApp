# -*- coding: utf-8 -*-
"""
whatsapp_client.py - Cliente de la WhatsApp Cloud API OFICIAL de Meta.

Solo usa HTTPS contra graph.facebook.com con Bearer Token. Nada de WhatsApp Web ni automatizadores.
Solo envía plantillas MARKETING aprobadas, siempre con el flyer como header de imagen.
"""
from __future__ import annotations

import logging
import mimetypes
import re
from pathlib import Path
from typing import Optional

import requests

import config

log = logging.getLogger("whatsapp_client")

# Mapeo de plantilla -> número de variables esperadas en el BODY
_VARIABLES_POR_PLANTILLA = {
    "plantilla_oferta_gusanito": 3,
    "plantilla_nuevo_ingreso": 3,
    "plantilla_recordatorio_oferta": 3,
    "plantilla_oferta_gusanito_v2": 3,
    "oferta_gusanito_cuentos": 3,
}


# ============================================================================
# Clasificación de errores de Meta
# ============================================================================


def _regla(nombre: str, descripcion: str, reintentar: bool = False, freno: bool = False,
           detener: bool = False, baja: bool = False) -> dict:
    return {
        "nombre": nombre,
        "descripcion": descripcion,
        "reintentar": reintentar,            # ¿vale la pena reintentar con backoff?
        "cuenta_para_freno": freno,          # suma al freno de emergencia (3 => detener campaña)
        "detener_campana": detener,          # error de configuración: seguir enviando es inútil/peligroso
        "marcar_baja": baja,                 # el cliente pidió no recibir marketing
    }


_TABLA_ERRORES: dict = {
    # --- transitorios: reintentar con backoff ---
    1: _regla("API_NO_DISPONIBLE", "Error desconocido o API no disponible.", reintentar=True),
    2: _regla("SERVICIO_NO_DISPONIBLE", "Servicio de Meta temporalmente caído.", reintentar=True),
    4: _regla("LIMITE_APP", "Demasiadas llamadas de la app a la API.", reintentar=True, freno=True),
    17: _regla("LIMITE_USUARIO_API", "Límite de llamadas del usuario de API.", reintentar=True, freno=True),
    131000: _regla("ERROR_GENERICO", "Algo salió mal en Meta.", reintentar=True),
    131016: _regla("SERVICIO_SATURADO", "Servicio de WhatsApp saturado.", reintentar=True),
    130429: _regla("LIMITE_RITMO", "Se superó el ritmo de envío (throughput) de la cuenta.",
                   reintentar=True, freno=True),
    # --- freno de emergencia (protegen tu número) ---
    131047: _regla("FUERA_DE_VENTANA_24H",
                   "Intento de enviar fuera de la ventana de 24 h sin plantilla válida. Revisa el código."
                   , freno=True),
    132000: _regla("VARIABLES_NO_COINCIDEN",
                   "La cantidad de variables no coincide con la plantilla aprobada.", freno=True),
    131048: _regla("LIMITE_POR_SPAM",
                   "Meta limitó tus envíos por reportes o baja calidad. DETENTE y revisa tu calidad.",
                   freno=True),
    368: _regla("BLOQUEO_POLITICAS", "Cuenta bloqueada temporalmente por infringir políticas.",
                freno=True, detener=True),
    80007: _regla("LIMITE_WABA", "Se alcanzó el límite de ritmo de la cuenta de WhatsApp Business.",
                  freno=True, detener=True),
    131031: _regla("CUENTA_BLOQUEADA", "Cuenta de WhatsApp Business bloqueada.", freno=True, detener=True),
    # --- configuración: no tiene sentido seguir ---
    10: _regla("PERMISO_DENEGADO", "El token no tiene permisos suficientes.", detener=True),
    190: _regla("TOKEN_INVALIDO", "Token vencido o inválido. Genera un token permanente.", detener=True),
    131005: _regla("ACCESO_DENEGADO", "Acceso denegado para este recurso.", detener=True),
    131030: _regla("DESTINATARIO_NO_PERMITIDO",
                   "Número fuera de la lista de prueba (la app sigue en modo desarrollo).", detener=True),
    131042: _regla("PROBLEMA_DE_PAGO", "Problema con el método de pago de la cuenta.", detener=True),
    131045: _regla("NUMERO_NO_REGISTRADO", "El número de WhatsApp Business no está registrado.", detener=True),
    132001: _regla("PLANTILLA_NO_EXISTE", "La plantilla no existe o no está aprobada en este idioma.", detener=True),
    132005: _regla("TEXTO_DEMASIADO_LARGO", "El texto traducido de la plantilla es demasiado largo.", detener=True),
    132007: _regla("POLITICA_DE_FORMATO", "La plantilla infringe la política de formato.", detener=True),
    132012: _regla("FORMATO_DE_PARAMETROS", "El formato de un parámetro no coincide con la plantilla.", detener=True),
    132018: _regla("PARAMETROS_DE_PLANTILLA",
                   "Los parámetros no son válidos para la plantilla aprobada. Compárala con la campaña.", detener=True),
    132015: _regla("PLANTILLA_PAUSADA", "Plantilla pausada por baja calidad.", detener=True),
    132016: _regla("PLANTILLA_DESACTIVADA", "Plantilla desactivada por baja calidad.", detener=True),
    133010: _regla("NUMERO_SIN_REGISTRO", "El número no está registrado en la Cloud API.", detener=True),
    133016: _regla("DEMASIADOS_REGISTROS", "Demasiados intentos de registro/desregistro.", detener=True),
    # --- por cliente: no reintentar ---
    131050: _regla("OPT_OUT_MARKETING", "El cliente dejó de aceptar mensajes de marketing.", baja=True),
    131049: _regla("LIMITE_ECOSISTEMA",
                   "Meta no entregó el mensaje para cuidar la experiencia del usuario. No reenviar."),
    131056: _regla("LIMITE_PAR", "Demasiados mensajes a este mismo cliente en poco tiempo."),
    131026: _regla("NO_ENTREGABLE", "Mensaje no entregable (no usa WhatsApp o app desactualizada)."),
    131021: _regla("DESTINATARIO_ES_REMITENTE", "El destinatario es tu mismo número."),
    130472: _regla("EXPERIMENTO_META", "El usuario está en un experimento de Meta; no se entrega marketing."),
    131008: _regla("PARAMETRO_FALTANTE", "Falta un parámetro requerido."),
    131009: _regla("PARAMETRO_INVALIDO", "Valor de parámetro inválido."),
    131053: _regla("ERROR_DE_MEDIA", "No se pudo subir/descargar el archivo multimedia."),
    100: _regla("PARAMETRO_INVALIDO_GENERAL", "Parámetro inválido (¿teléfono mal formado?)."),
    135000: _regla("ERROR_PARAMETROS", "Error genérico en los parámetros del mensaje."),
    # --- internos de red / archivos ---
    "RED": _regla("ERROR_DE_RED", "No hubo conexión con Meta; el mensaje NO salió.", reintentar=True),
    "TIMEOUT_INCIERTO": _regla(
        "TIMEOUT_INCIERTO",
        "Meta no respondió a tiempo: el mensaje PUDO haber salido. No se reintenta para evitar duplicados; "
        "verifícalo en WhatsApp Manager."),
    "RESPUESTA_INVALIDA": _regla("RESPUESTA_INVALIDA", "Meta respondió sin message_id."),
    "ARCHIVO": _regla("ERROR_DE_ARCHIVO", "Problema con el archivo del flyer.", detener=True),
}


def clasificar_error(codigo, subcodigo=None, http_status: Optional[int] = None) -> dict:
    """Devuelve la regla de manejo + 'accion': BAJA_CLIENTE | DETENER_CAMPANA | REINTENTAR | FALLIDO."""
    clave = None
    try:
        clave = int(codigo)
    except (TypeError, ValueError):
        clave = str(codigo) if codigo is not None else None

    regla = _TABLA_ERRORES.get(clave)
    if regla is None and isinstance(clave, int) and 200 <= clave <= 299:
        regla = _regla("PERMISOS", "Error de permisos de la API.", detener=True)
    if regla is None and http_status is not None and http_status >= 500:
        regla = _regla("ERROR_SERVIDOR", "Error 5xx de los servidores de Meta.", reintentar=True)
    # Mapear códigos HTTP comunes cuando Meta no devuelve 'code'
    if regla is None and http_status is not None:
        if http_status == 400:
            regla = _regla("BAD_REQUEST", "Petición mal formada (posible variable inválida).", freno=True)
        elif http_status == 401:
            regla = _regla("TOKEN_INVALIDO", "Token vencido o inválido.", detener=True)
        elif http_status == 403:
            regla = _regla("PERMISO_DENEGADO", "El token no tiene permisos suficientes.", detener=True)
        elif http_status == 404:
            regla = _regla("NO_ENCONTRADO", "Recurso no encontrado (plantilla, media_id, etc.).", detener=True)
        elif http_status == 429:
            regla = _regla("LIMITE_RITMO", "Rate limit excedido.", reintentar=True, freno=True)
    if regla is None:
        regla = _regla("DESCONOCIDO", "Código de error no catalogado; revisa el log.")

    info = dict(regla)
    info["codigo"] = codigo
    info["subcodigo"] = subcodigo
    if info["marcar_baja"]:
        info["accion"] = "BAJA_CLIENTE"
    elif info["detener_campana"]:
        info["accion"] = "DETENER_CAMPANA"
    elif info["reintentar"]:
        info["accion"] = "REINTENTAR"
    else:
        info["accion"] = "FALLIDO"
    return info


class ErrorMeta(Exception):
    """Error devuelto por Meta o por la red, ya clasificado en `self.info`."""

    def __init__(self, codigo, mensaje: str, subcodigo=None, detalle: str = "",
                 http_status: Optional[int] = None, fbtrace_id: Optional[str] = None):
        self.codigo = codigo
        self.mensaje = mensaje
        self.subcodigo = subcodigo
        self.detalle = detalle
        self.http_status = http_status
        self.fbtrace_id = fbtrace_id
        self.info = clasificar_error(codigo, subcodigo, http_status)
        super().__init__(f"[{codigo}] {mensaje}" + (f" | {detalle}" if detalle else ""))


class PlantillaNoAprobada(Exception):
    """La plantilla no existe, no está APPROVED o no es de categoría MARKETING."""


# ============================================================================
# Cliente
# ============================================================================


class WhatsAppClient:
    def __init__(self, token: Optional[str] = None, phone_number_id: Optional[str] = None,
                 waba_id: Optional[str] = None, app_id: Optional[str] = None,
                 version: Optional[str] = None, timeout: tuple = (10, 30),
                 session: Optional[requests.Session] = None):
        self.token = token or config.WHATSAPP_TOKEN
        self.phone_number_id = phone_number_id or config.PHONE_NUMBER_ID
        self.waba_id = waba_id or config.WABA_ID
        self.app_id = app_id or config.APP_ID
        self.version = version or config.WHATSAPP_VERSION
        self.base_url = config.GRAPH_BASE_URL
        self.timeout = timeout
        self.session = session or requests.Session()
        self.session.headers.update({"Authorization": f"Bearer {self.token}"})
        self._plantillas_ok: dict[str, dict] = {}

    def __repr__(self) -> str:   # nunca imprime el token
        return (f"WhatsAppClient(phone_number_id={self.phone_number_id!r}, "
                f"version={self.version!r}, token={config.ocultar_secreto(self.token)})")

    # ------------------------------------------------------------ HTTP base
    def _request(self, metodo: str, url: str, *, json: Optional[dict] = None, data=None,
                 files=None, params: Optional[dict] = None, headers: Optional[dict] = None) -> dict:
        try:
            resp = self.session.request(metodo, url, json=json, data=data, files=files,
                                        params=params, headers=headers, timeout=self.timeout)
        except requests.exceptions.ConnectionError as exc:       # incluye ConnectTimeout
            raise ErrorMeta("RED", f"Sin conexión con Meta ({exc.__class__.__name__}).") from exc
        except requests.exceptions.Timeout as exc:               # ReadTimeout: pudo haber salido
            raise ErrorMeta("TIMEOUT_INCIERTO", "Meta no respondió a tiempo.") from exc
        except requests.exceptions.RequestException as exc:
            raise ErrorMeta("RED", f"Error de red: {exc.__class__.__name__}.") from exc

        try:
            cuerpo = resp.json()
        except ValueError:
            cuerpo = {}
        if not isinstance(cuerpo, dict):
            cuerpo = {}

        if resp.status_code >= 400 or "error" in cuerpo:
            err = cuerpo.get("error", {}) if isinstance(cuerpo.get("error"), dict) else {}
            codigo = err.get("code", f"HTTP_{resp.status_code}")
            detalle = ""
            if isinstance(err.get("error_data"), dict):
                detalle = str(err["error_data"].get("details", ""))
            raise ErrorMeta(codigo, err.get("message", f"HTTP {resp.status_code}"),
                            subcodigo=err.get("error_subcode"), detalle=detalle,
                            http_status=resp.status_code, fbtrace_id=err.get("fbtrace_id"))
        return cuerpo

    # ------------------------------------------------------------ utilidades
    @staticmethod
    def manejar_errores_meta(codigo, subcodigo=None, http_status: Optional[int] = None) -> dict:
        """Qué hacer ante un código: reintentar, marcar fallido, dar de baja, frenar o detener."""
        return clasificar_error(codigo, subcodigo, http_status)

    @staticmethod
    def _normalizar_destino(telefono: str) -> str:
        limpio = re.sub(r"[\s\-().]", "", str(telefono))
        if not re.fullmatch(r"\+?\d{8,15}", limpio):
            raise ValueError(f"Teléfono inválido para WhatsApp: {telefono!r}")
        return limpio.lstrip("+")      # la API espera el número sin '+'

    @staticmethod
    def _limpiar_variable(valor) -> str:
        """Meta rechaza variables con saltos de línea, tabs, 4+ espacios seguidos o vacías."""
        texto = re.sub(r"[\r\n\t]+", " ", str(valor))
        texto = re.sub(r" {2,}", " ", texto).strip()
        if not texto:
            raise ValueError("Una variable de la plantilla quedó vacía (Meta la rechazaría).")
        return texto

    @staticmethod
    def _validar_imagen(ruta_imagen) -> tuple[Path, str]:
        ruta = Path(ruta_imagen)
        if not ruta.is_file():
            raise ErrorMeta("ARCHIVO", f"No existe el flyer: {ruta}")
        if ruta.suffix.lower() not in config.FLYER_EXTENSIONES:
            raise ErrorMeta("ARCHIVO", f"El flyer debe ser JPG o PNG (recibido: {ruta.suffix}).")
        if ruta.stat().st_size > config.FLYER_MAX_BYTES:
            raise ErrorMeta("ARCHIVO", "El flyer pesa más de 5 MB; comprímelo.")
        mime = mimetypes.guess_type(ruta.name)[0] or (
            "image/png" if ruta.suffix.lower() == ".png" else "image/jpeg")
        return ruta, mime

    # ------------------------------------------------------------ media
    def subir_media(self, ruta_imagen) -> str:
        """Sube el flyer a Meta y devuelve el media_id (caduca a los 30 días)."""
        ruta, mime = self._validar_imagen(ruta_imagen)
        url = f"{self.base_url}/{self.phone_number_id}/media"
        with open(ruta, "rb") as archivo:
            resp = self._request(
                "POST", url,
                data={"messaging_product": "whatsapp", "type": "image"},
                files={"file": (ruta.name, archivo, mime)},
            )
        media_id = resp.get("id")
        if not media_id:
            raise ErrorMeta("RESPUESTA_INVALIDA", "Meta no devolvió media_id al subir el flyer.")
        log.info("Flyer subido: %s -> media_id=%s", ruta.name, media_id)
        return str(media_id)

    def obtener_handle_ejemplo(self, ruta_imagen) -> str:
        """
        Resumable Upload API: devuelve el 'header_handle' que exige Meta como EJEMPLO
        al CREAR la plantilla con header de imagen (no es el media_id de envío). Requiere APP_ID.
        """
        if not self.app_id:
            raise ErrorMeta("ARCHIVO", "Falta APP_ID en .env para crear plantillas con imagen.")
        ruta, mime = self._validar_imagen(ruta_imagen)
        tamano = ruta.stat().st_size
        paso1 = self._request("POST", f"{self.base_url}/{self.app_id}/uploads",
                              params={"file_name": ruta.name, "file_length": tamano, "file_type": mime})
        sesion = paso1.get("id")
        if not sesion:
            raise ErrorMeta("RESPUESTA_INVALIDA", "Meta no devolvió sesión de carga.")
        with open(ruta, "rb") as archivo:
            contenido = archivo.read()
        paso2 = self._request("POST", f"{self.base_url}/{sesion}", data=contenido,
                              headers={"Authorization": f"OAuth {self.token}", "file_offset": "0"})
        handle = paso2.get("h")
        if not handle:
            raise ErrorMeta("RESPUESTA_INVALIDA", "Meta no devolvió el handle de ejemplo.")
        return str(handle)

    # ------------------------------------------------------------ plantillas
    def crear_plantilla(self, payload: dict) -> dict:
        """POST /{WABA_ID}/message_templates. La aprobación puede tardar hasta 24 h."""
        return self._request("POST", f"{self.base_url}/{self.waba_id}/message_templates", json=payload)

    def editar_plantilla(self, plantilla_id: str, componentes: list) -> dict:
        """Reemplaza TODOS los componentes. Meta solo lo permite con APPROVED, REJECTED o PAUSED, y la vuelve a
        revisar. Una aprobada se puede editar pocas veces (según Meta, 1 vez al día y 10 en 30 días)."""
        return self._request("POST", f"{self.base_url}/{plantilla_id}", json={"components": componentes})

    def borrar_plantilla(self, nombre: str) -> dict:
        """Borra la plantilla (todos sus idiomas). Ese nombre no se puede volver a usar durante 30 días."""
        return self._request("DELETE", f"{self.base_url}/{self.waba_id}/message_templates", params={"name": nombre})

    def obtener_plantilla(self, nombre: str, idioma: Optional[str] = None) -> Optional[dict]:
        idioma = idioma or config.IDIOMA_PLANTILLA
        resp = self._request(
            "GET", f"{self.base_url}/{self.waba_id}/message_templates",
            params={"name": nombre, "fields": "id,name,status,category,language,rejected_reason,components"})
        candidatas = [t for t in resp.get("data", []) if t.get("name") == nombre]
        for t in candidatas:
            if t.get("language") == idioma:
                return t
        return candidatas[0] if candidatas else None

    def verificar_plantilla_aprobada(self, nombre: str) -> dict:
        """Regla de oro 3: solo plantillas APPROVED de categoría MARKETING."""
        if nombre in self._plantillas_ok:
            return self._plantillas_ok[nombre]
        plantilla = self.obtener_plantilla(nombre)
        if plantilla is None:
            raise PlantillaNoAprobada(
                f"La plantilla '{nombre}' no existe en tu WABA (idioma {config.IDIOMA_PLANTILLA}).")
        if plantilla.get("status") != "APPROVED":
            raise PlantillaNoAprobada(
                f"La plantilla '{nombre}' está en estado {plantilla.get('status')}; debe ser APPROVED. "
                f"Motivo de rechazo: {plantilla.get('rejected_reason', 'n/a')}")
        if plantilla.get("category") != "MARKETING":
            raise PlantillaNoAprobada(
                f"La plantilla '{nombre}' es categoría {plantilla.get('category')}, no MARKETING.")
        self._plantillas_ok[nombre] = plantilla
        return plantilla

    @staticmethod
    def tiene_header_imagen(plantilla: dict) -> bool:
        return any(c.get("type") == "HEADER" and c.get("format") == "IMAGE"
                   for c in plantilla.get("components") or [])

    @staticmethod
    def indices_botones_respuesta(plantilla: dict) -> list[int]:
        """Posición de cada botón de respuesta dentro de TODOS los botones (un botón con enlace también
        ocupa una posición, pero al enviar no lleva parámetros)."""
        return [i for c in plantilla.get("components") or [] if c.get("type") == "BUTTONS"
                for i, b in enumerate(c.get("buttons") or []) if b.get("type") == "QUICK_REPLY"]

    @classmethod
    def cantidad_botones_respuesta(cls, plantilla: dict) -> int:
        return len(cls.indices_botones_respuesta(plantilla))

    # ------------------------------------------------------------ envío
    def enviar_plantilla_marketing(self, telefono: str, plantilla: str, variables: list,
        media_id: str, idioma: Optional[str] = None,
        payloads_botones: Optional[list] = None) -> dict:

        if plantilla not in config.PLANTILLAS_PERMITIDAS:
            raise ValueError(f"Plantilla no permitida: {plantilla!r}. Solo {config.PLANTILLAS_PERMITIDAS}.")
        if not media_id:
            raise ValueError("Falta media_id: el flyer siempre va como header de la plantilla.")

        # Validar cantidad de variables localmente (evita error 132000 de Meta)
        esperadas = _VARIABLES_POR_PLANTILLA.get(plantilla)
        if esperadas is not None and len(variables) != esperadas:
            raise ValueError(f"Plantilla '{plantilla}' espera {esperadas} variables, recibió {len(variables)}.")

        destino = self._normalizar_destino(telefono)
        parametros_body = [{"type": "text", "text": self._limpiar_variable(v)} for v in variables]

        componentes: list[dict] = []
        # El mensaje debe tener los mismos componentes que la plantilla aprobada (si ya se consultó)
        aprobada = self._plantillas_ok.get(plantilla) or {}
        if not aprobada.get("components") or self.tiene_header_imagen(aprobada):
            componentes.append({"type": "header", "parameters": [{"type": "image", "image": {"id": str(media_id)}}]})
        componentes.append({"type": "body", "parameters": parametros_body})

        payloads = list(payloads_botones or [])
        if len(payloads) != self.cantidad_botones_respuesta(aprobada):
            payloads = []
        for indice, payload in zip(self.indices_botones_respuesta(aprobada), payloads):
            componentes.append({"type": "button", "sub_type": "quick_reply", "index": str(indice),
                "parameters": [{"type": "payload", "payload": str(payload)}]})

        cuerpo = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": destino,
            "type": "template",
            "template": {
                "name": plantilla,
                "language": {"code": idioma or config.IDIOMA_PLANTILLA},
                "components": componentes,
            },
        }
        resp = self._request("POST", f"{self.base_url}/{self.phone_number_id}/messages", json=cuerpo)

        mensajes = resp.get("messages") or []
        if not mensajes or not mensajes[0].get("id"):
            raise ErrorMeta("RESPUESTA_INVALIDA", "Meta aceptó la petición pero no devolvió message_id.")
        contactos = resp.get("contacts") or [{}]
        return {
            "message_id": mensajes[0]["id"],
            "wa_id": contactos[0].get("wa_id", destino),
            "estado": mensajes[0].get("message_status", "accepted"),
        }

    # ------------------------------------------------------------ diagnóstico
    def consultar_numero(self) -> dict:
        """Calidad del número y nivel de mensajería (TIER_250, TIER_2K, ...)."""
        return self._request(
            "GET", f"{self.base_url}/{self.phone_number_id}",
            params={"fields": "verified_name,display_phone_number,quality_rating,messaging_limit_tier,status"})


if __name__ == "__main__":
    config.configurar_logging()
    config.validar(requiere_api=True)
    cliente = WhatsAppClient()
    print(cliente)
    try:
        print(cliente.consultar_numero())
    except ErrorMeta as error:
        print("Error:", error, "->", error.info["accion"])