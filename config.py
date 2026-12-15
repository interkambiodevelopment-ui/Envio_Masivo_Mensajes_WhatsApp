# -*- coding: utf-8 -*-
"""
config.py - Configuración central de Gusanito Lector (WhatsApp Cloud API oficial).

Lee el archivo .env y aplica los TOPES DE SEGURIDAD anti-spam. Si el .env intenta
saltarse una regla de oro (ej. delay menor a 45 s), el programa se niega a arrancar.
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime, time, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


class ConfigError(Exception):
    """Variable faltante o valor que viola una regla de oro."""


ADVERTENCIAS_CONFIG: list[str] = []

# ----------------------------------------------------------------------------
# Helpers de lectura del .env
# ----------------------------------------------------------------------------


def _env_str(nombre: str, default: str = "") -> str:
    return os.getenv(nombre, default).strip()


def _env_int(nombre: str, default: int, minimo: Optional[int] = None,
             maximo: Optional[int] = None) -> int:
    bruto = _env_str(nombre, str(default))
    try:
        valor = int(bruto)
    except ValueError:
        raise ConfigError(f"{nombre} debe ser un número entero (valor actual: {bruto!r}).")
    if minimo is not None and valor < minimo:
        raise ConfigError(f"{nombre}={valor} es menor que el mínimo permitido ({minimo}).")
    if maximo is not None and valor > maximo:
        raise ConfigError(f"{nombre}={valor} supera el máximo permitido ({maximo}).")
    return valor


def _env_hora(nombre: str, default: str) -> time:
    bruto = _env_str(nombre, default)
    try:
        hh, mm = bruto.split(":")
        return time(int(hh), int(mm))
    except (ValueError, TypeError):
        raise ConfigError(f"{nombre} debe tener formato HH:MM (valor actual: {bruto!r}).")


# ----------------------------------------------------------------------------
# Credenciales Meta
# ----------------------------------------------------------------------------
WHATSAPP_TOKEN = _env_str("WHATSAPP_TOKEN")
PHONE_NUMBER_ID = _env_str("PHONE_NUMBER_ID")
WABA_ID = _env_str("WABA_ID")
# Código secreto para crear la PRIMERA cuenta desde la página (solo sirve mientras no haya usuarios)
CODIGO_INSTALACION = _env_str("CODIGO_INSTALACION")
APP_ID = _env_str("APP_ID")                      # Necesario solo para crear plantillas con imagen
APP_SECRET = _env_str("APP_SECRET")              # Necesario para verificar HMAC del webhook
WEBHOOK_VERIFY_TOKEN = _env_str("WEBHOOK_VERIFY_TOKEN")
WEBHOOK_PORT = _env_int("WEBHOOK_PORT", 5000, minimo=1, maximo=65535)
INTERFAZ_PORT = _env_int("INTERFAZ_PORT", 5001, minimo=1, maximo=65535)   # distinto al del webhook
# 1 en el hosting: la página se abre desde internet (cookies solo por HTTPS, sin restricción a esta PC)
MODO_SERVIDOR = _env_str("MODO_SERVIDOR") == "1"

WHATSAPP_VERSION = _env_str("WHATSAPP_VERSION", "v26.0")
if not re.fullmatch(r"v\d+\.\d+", WHATSAPP_VERSION):
    raise ConfigError(f"WHATSAPP_VERSION inválida: {WHATSAPP_VERSION!r} (ejemplo: v26.0).")

GRAPH_BASE_URL = f"https://graph.facebook.com/{WHATSAPP_VERSION}"

# ----------------------------------------------------------------------------
# Topes de seguridad (NO se pueden saltar desde el .env)
# ----------------------------------------------------------------------------
TOPE_ABSOLUTO_DIA = 180          # Jamás más de 180 personas únicas por día calendario (Lima)
LIMITE_ROLLING_24H = 199         # Jamás 200 o más personas únicas en cualquier ventana móvil de 24 h
DELAY_MIN_PISO = 45              # Delay mínimo entre mensajes: nunca menos de 45 s
PAUSA_MINUTOS_PISO = 15          # Pausa mínima entre lotes
LOTE_MAXIMO = 45                 # Máximo de mensajes por lote
REINTENTOS_TECHO = 2             # Máximo de reintentos por mensaje
HORARIO_MIN_PERMITIDO = time(9, 0)
HORARIO_MAX_PERMITIDO = time(19, 0)
DIAS_SIN_REPETIR_PISO = 7

# ----------------------------------------------------------------------------
# Parámetros operativos (del .env, pero acotados por los topes de arriba)
# ----------------------------------------------------------------------------
_max_por_dia_env = _env_int("MAX_POR_DIA", 180, minimo=1)
if _max_por_dia_env > TOPE_ABSOLUTO_DIA:
    ADVERTENCIAS_CONFIG.append(
        f"MAX_POR_DIA={_max_por_dia_env} supera el tope operativo; se usará {TOPE_ABSOLUTO_DIA}."
    )
MAX_POR_DIA = min(_max_por_dia_env, TOPE_ABSOLUTO_DIA)

# Precio aproximado de un mensaje de marketing entregado a Perú (US$). Meta lo cobra al entregarse.
# El monto exacto está en WhatsApp Manager > Facturación; si cambia la tarifa, ajústalo en .env.
try:
    COSTO_MENSAJE_USD = max(0.0, float(_env_str("COSTO_MENSAJE_USD", "0.07").replace(",", ".")))
except ValueError:
    COSTO_MENSAJE_USD = 0.07
# Soles por dólar para mostrar los gastos en soles (también se cambia desde la página, en Historial)
try:
    TIPO_CAMBIO = min(10.0, max(1.0, float(_env_str("TIPO_CAMBIO", "3.40").replace(",", "."))))
except ValueError:
    TIPO_CAMBIO = 3.40

DELAY_MIN_SEG = _env_int("DELAY_MIN_SEG", 45, minimo=DELAY_MIN_PISO)
DELAY_MAX_SEG = _env_int("DELAY_MAX_SEG", 120, minimo=DELAY_MIN_SEG)
PAUSA_CADA_N = _env_int("PAUSA_CADA_N", 45, minimo=1, maximo=LOTE_MAXIMO)
PAUSA_MINUTOS = _env_int("PAUSA_MINUTOS", 15, minimo=PAUSA_MINUTOS_PISO)
MAX_REINTENTOS = _env_int("MAX_REINTENTOS", 2, minimo=0, maximo=REINTENTOS_TECHO)
BACKOFF_BASE_SEG = _env_int("BACKOFF_BASE_SEG", 30, minimo=5)   # 30 s, 60 s, ...
DIAS_SIN_REPETIR_OFERTA = _env_int("DIAS_SIN_REPETIR_OFERTA", 7, minimo=DIAS_SIN_REPETIR_PISO)
TAMANO_LOTE = PAUSA_CADA_N

HORARIO_INICIO = _env_hora("HORARIO_INICIO", "09:00")
HORARIO_FIN = _env_hora("HORARIO_FIN", "19:00")
if HORARIO_INICIO < HORARIO_MIN_PERMITIDO or HORARIO_FIN > HORARIO_MAX_PERMITIDO:
    raise ConfigError("El horario permitido no puede salirse de 09:00 - 19:00.")
if HORARIO_INICIO >= HORARIO_FIN:
    raise ConfigError("HORARIO_INICIO debe ser menor que HORARIO_FIN.")

TIMEZONE = _env_str("TIMEZONE", "America/Lima")
try:
    TZ = ZoneInfo(TIMEZONE)
except (ZoneInfoNotFoundError, ValueError):
    raise ConfigError(
        f"Zona horaria desconocida: {TIMEZONE!r}. En Windows ejecuta: pip install tzdata"
    )
UTC = timezone.utc

# ----------------------------------------------------------------------------
# Freno de emergencia
# ----------------------------------------------------------------------------
UMBRAL_FALLOS = 0.10                  # 10 % de fallos en la campaña
MIN_ENVIOS_PARA_TASA = 10             # No evaluar la tasa con muestras diminutas (1 de 1 = 100 %)
MAX_ERRORES_FRENO = 3                 # 3 errores de la lista => detener TODA la campaña
# 131047 (fuera de ventana 24 h), 132000 (variables no coinciden), 130429 (límite de ritmo)
# + 131048 (límite por spam), 368 (bloqueo por políticas), 80007 (límite de la cuenta WABA)
CODIGOS_FRENO_EMERGENCIA = (131047, 132000, 130429, 131048, 368, 80007)

# ----------------------------------------------------------------------------
# Plantillas, flyers y archivos
# ----------------------------------------------------------------------------
IDIOMA_PLANTILLA = _env_str("IDIOMA_PLANTILLA", "es")
PLANTILLAS_PERMITIDAS = {
    "plantilla_oferta_gusanito",
    "plantilla_nuevo_ingreso",
    "plantilla_recordatorio_oferta",
    "plantilla_oferta_gusanito_v2",
}
PAYLOAD_VER_OFERTA = "BTN_VER_OFERTA"
PAYLOAD_NO_RECIBIR = "BTN_NO_RECIBIR"

CARPETA_FLYERS = (BASE_DIR / _env_str("CARPETA_FLYERS", "flyers/")).resolve()
FLYER_EXTENSIONES = (".jpg", ".jpeg", ".png")
FLYER_MAX_BYTES = 5 * 1024 * 1024     # WhatsApp: imágenes de plantilla hasta 5 MB

DB_PATH = (BASE_DIR / _env_str("DB_PATH", "gusanito.db")).resolve()
CARPETA_LOGS = BASE_DIR / "logs"
CARPETA_DATOS = BASE_DIR / "datos"

# Detección amplia de bajas ("No", "No gracias", "Cancelar"...) solo para quien recibió una campaña en
# estas últimas horas. Fuera de ese plazo, quien escribe al número suele conversar con el chatbot, y
# solo cuentan las bajas explícitas (STOP, "no quiero recibir mensajes", el botón "No recibir más").
VENTANA_BAJA_AMPLIA_HORAS = _env_int("VENTANA_BAJA_AMPLIA_HORAS", 72, minimo=0, maximo=24 * 30)

# Chatbot (proyecto aparte, mismo número): el webhook le reenvía los mensajes de clientes que no son
# bajas. Vacío = no se reenvía nada. El secreto firma cada reenvío (HMAC-SHA256); el bot usa el mismo.
BOT_REENVIO_URL = _env_str("BOT_REENVIO_URL").rstrip("/")
BOT_REENVIO_SECRETO = _env_str("BOT_REENVIO_SECRETO")

# Mensajes entrantes que se tratan como baja (se comparan en MAYÚSCULAS y sin tildes)
PALABRAS_OPT_OUT = frozenset({
    "STOP", "NO", "BAJA", "NO QUIERO", "NO QUIERO MAS", "NO RECIBIR MAS", "CANCELAR",
    "DAR DE BAJA", "DETENER", "PARAR", "UNSUBSCRIBE", "NO GRACIAS",
})

# ----------------------------------------------------------------------------
# Utilidades de tiempo (todo se guarda en UTC; los límites diarios usan hora de Lima)
# ----------------------------------------------------------------------------


def ahora_utc() -> datetime:
    return datetime.now(UTC)


def ahora_lima() -> datetime:
    return datetime.now(TZ)


def iso_utc(dt: datetime) -> str:
    """datetime con zona -> 'YYYY-MM-DDTHH:MM:SS+00:00' (comparable como texto)."""
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def desde_iso(texto: str) -> datetime:
    return datetime.fromisoformat(texto)


def fecha_local_str(dt: Optional[datetime] = None) -> str:
    return (dt or ahora_utc()).astimezone(TZ).strftime("%Y-%m-%d")


def en_horario_permitido(dt: Optional[datetime] = None) -> bool:
    hora = (dt or ahora_utc()).astimezone(TZ).time()
    return HORARIO_INICIO <= hora < HORARIO_FIN


def limites_dia_local(dt: Optional[datetime] = None) -> tuple[str, str]:
    """(inicio, fin) del día calendario de Lima, expresados en UTC ISO."""
    local = (dt or ahora_utc()).astimezone(TZ)
    inicio = datetime.combine(local.date(), time(0, 0), tzinfo=TZ)
    fin = inicio + timedelta(days=1)
    return iso_utc(inicio), iso_utc(fin)


def proximo_inicio_horario(dt: Optional[datetime] = None) -> datetime:
    """Próximo momento (hora de Lima) en que se abre la ventana de envío."""
    local = (dt or ahora_utc()).astimezone(TZ)
    inicio_hoy = datetime.combine(local.date(), HORARIO_INICIO, tzinfo=TZ)
    return inicio_hoy if local < inicio_hoy else inicio_hoy + timedelta(days=1)


# ----------------------------------------------------------------------------
# Validación, carpetas y logging
# ----------------------------------------------------------------------------


def validar(requiere_api: bool = True, requiere_webhook: bool = False,
            requiere_app_id: bool = False) -> None:
    """Falla con un mensaje claro si falta algo. El dry-run NO necesita credenciales."""
    faltan: list[str] = []
    if requiere_api:
        for nombre, valor in (("WHATSAPP_TOKEN", WHATSAPP_TOKEN),
                              ("PHONE_NUMBER_ID", PHONE_NUMBER_ID),
                              ("WABA_ID", WABA_ID)):
            if not valor:
                faltan.append(nombre)
    if requiere_webhook:
        for nombre, valor in (("APP_SECRET", APP_SECRET),
                              ("WEBHOOK_VERIFY_TOKEN", WEBHOOK_VERIFY_TOKEN)):
            if not valor:
                faltan.append(nombre)
    if requiere_app_id and not APP_ID:
        faltan.append("APP_ID")
    if faltan:
        raise ConfigError(
            "Faltan variables en .env: " + ", ".join(faltan)
            + ". Copia .env.example a .env y complétalo."
        )
    if requiere_api and not PHONE_NUMBER_ID.isdigit():
        raise ConfigError("PHONE_NUMBER_ID debe contener solo dígitos.")


def asegurar_carpetas() -> None:
    for carpeta in (CARPETA_FLYERS, CARPETA_LOGS, CARPETA_DATOS):
        carpeta.mkdir(parents=True, exist_ok=True)


def configurar_logging(nivel: str = "INFO") -> None:
    """Log a consola y a logs/gusanito.log (rotativo). Nunca registra el token."""
    asegurar_carpetas()
    raiz = logging.getLogger()
    if getattr(raiz, "_gusanito_configurado", False):
        return
    raiz.setLevel(getattr(logging, nivel.upper(), logging.INFO))
    formato = logging.Formatter("%(asctime)s | %(levelname)-7s | %(name)s | %(message)s")
    consola = logging.StreamHandler()
    consola.setFormatter(formato)
    archivo = RotatingFileHandler(CARPETA_LOGS / "gusanito.log", maxBytes=2_000_000,
                                  backupCount=5, encoding="utf-8")
    archivo.setFormatter(formato)
    raiz.addHandler(consola)
    raiz.addHandler(archivo)
    raiz._gusanito_configurado = True  # type: ignore[attr-defined]
    for aviso in ADVERTENCIAS_CONFIG:
        logging.getLogger("config").warning(aviso)


def ocultar_secreto(valor: str) -> str:
    if not valor:
        return "(vacío)"
    return valor[:4] + "…" + valor[-3:] if len(valor) > 10 else "***"


def resumen_config() -> dict:
    return {
        "version_api": WHATSAPP_VERSION,
        "phone_number_id": PHONE_NUMBER_ID or "(vacío)",
        "waba_id": WABA_ID or "(vacío)",
        "token": ocultar_secreto(WHATSAPP_TOKEN),
        "max_por_dia": MAX_POR_DIA,
        "limite_rolling_24h": LIMITE_ROLLING_24H,
        "delay_seg": f"{DELAY_MIN_SEG}-{DELAY_MAX_SEG}",
        "pausa": f"{PAUSA_MINUTOS} min cada {PAUSA_CADA_N} mensajes",
        "horario": f"{HORARIO_INICIO:%H:%M}-{HORARIO_FIN:%H:%M} {TIMEZONE}",
        "max_reintentos": MAX_REINTENTOS,
        "idioma_plantilla": IDIOMA_PLANTILLA,
        "carpeta_flyers": str(CARPETA_FLYERS),
        "base_de_datos": str(DB_PATH),
    }


if __name__ == "__main__":
    for clave, valor in resumen_config().items():
        print(f"{clave:20}: {valor}")
    for aviso in ADVERTENCIAS_CONFIG:
        print("AVISO:", aviso)