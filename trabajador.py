# -*- coding: utf-8 -*-
"""
trabajador.py - Enviador que corre en el servidor. Lo lanza la página al confirmar y, como respaldo,
una tarea cron cada minuto:

    * * * * *  cd /home/USUARIO/envios && /home/USUARIO/virtualenv/envios/3.9/bin/python trabajador.py >> cron.log 2>&1

Solo trabaja si alguien confirmó un envío HOY en la página (los envíos siguen siendo manuales).
  - Un solo trabajador a la vez (archivo de bloqueo); si ya hay uno, el nuevo sale sin hacer nada.
  - Si el hosting corta el proceso, el siguiente retoma el mismo día, respetando la espera mínima
    desde el último mensaje.
  - Un mensaje que se estaba enviando cuando se cortó queda como FALLIDO incierto: nunca se repite.
  - "Detener por hoy" se lee de la base, así que funciona desde cualquier PC.
"""
from __future__ import annotations

import logging
import os
import sys
import time
from typing import Optional

import config
from database import Database

log = logging.getLogger("trabajador")

LATIDO_SEG = 5
CLAVE_CAMPANA, CLAVE_FECHA = "envio_autorizado_campana", "envio_autorizado_fecha"
CLAVE_DETENER, CLAVE_LATIDO, CLAVE_EN_VUELO = "envio_detener", "trabajador_latido", "envio_en_vuelo"
CLAVE_RESPALDO, CLAVE_PASADA = "respaldo_diario_fecha", "trabajador_ultima_pasada"


def hoy_num() -> int:
    return int(config.fecha_local_str(config.ahora_utc()).replace("-", ""))


# ----------------------------------------------------------------------------
# Lo que usa la página
# ----------------------------------------------------------------------------


def autorizar(db: Database, campana_id: int) -> None:
    """La página llama a esto después de que alguien escribió ENVIAR."""
    db.guardar_ajuste(CLAVE_DETENER, 0)
    db.guardar_ajuste(CLAVE_FECHA, hoy_num())
    db.guardar_ajuste(CLAVE_CAMPANA, campana_id)


def campana_autorizada(db: Database) -> Optional[int]:
    if db.leer_ajuste(CLAVE_FECHA) != hoy_num():
        return None
    return db.leer_ajuste(CLAVE_CAMPANA) or None


def pedir_detener(db: Database) -> None:
    db.guardar_ajuste(CLAVE_DETENER, 1)


def segundos_desde_latido(db: Database) -> Optional[float]:
    ultimo = db.leer_ajuste(CLAVE_LATIDO)
    return time.time() - ultimo if ultimo else None


# ----------------------------------------------------------------------------
# Bloqueo: un solo trabajador
# ----------------------------------------------------------------------------


class Bloqueo:
    def __init__(self, ruta):
        self.ruta = ruta
        self.archivo = None

    def tomar(self) -> bool:
        os.makedirs(os.path.dirname(self.ruta), exist_ok=True)
        self.archivo = open(self.ruta, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                self.archivo.seek(0)
                msvcrt.locking(self.archivo.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.archivo.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            self.archivo.close()
            self.archivo = None
            return False

    def soltar(self) -> None:
        if self.archivo:
            self.archivo.close()       # el sistema libera el bloqueo al cerrar
            self.archivo = None


def ruta_bloqueo():
    return os.path.join(str(config.CARPETA_DATOS), "trabajador.lock")


# ----------------------------------------------------------------------------
# Piezas del trabajo
# ----------------------------------------------------------------------------


class ClienteVigilado:
    """Marca en la base el envío que está en vuelo, para no repetirlo si el proceso muere."""

    def __init__(self, client, db: Database):
        self._client, self._db = client, db

    def __getattr__(self, nombre):
        return getattr(self._client, nombre)

    def enviar_plantilla_marketing(self, telefono, *args, **kwargs):
        envio = self._db.consultar(
            """SELECT e.id FROM envios e JOIN clientes c ON c.id = e.cliente_id
               WHERE c.telefono_e164 = ? AND e."campaña_id" = ? AND e.estado = 'PENDIENTE' LIMIT 1""",
            (telefono, self._db.leer_ajuste(CLAVE_CAMPANA)))
        self._db.guardar_ajuste(CLAVE_EN_VUELO, envio[0]["id"] if envio else 0)
        try:
            return self._client.enviar_plantilla_marketing(telefono, *args, **kwargs)
        finally:
            self._db.guardar_ajuste(CLAVE_EN_VUELO, 0)


def resolver_envio_cortado(db: Database) -> None:
    envio_id = db.leer_ajuste(CLAVE_EN_VUELO)
    if not envio_id:
        return
    envio = db.obtener_envio(envio_id)
    if envio and envio["estado"] == "PENDIENTE":
        db.marcar_fallido(envio_id, "INTERRUMPIDO_INCIERTO",
                          "El proceso se cortó mientras enviaba; pudo salir. No se repite.")
        db.anotar_registro("Un envío se cortó a mitad y pudo haber salido; no se repetirá.")
    db.guardar_ajuste(CLAVE_EN_VUELO, 0)


def respaldo_diario(db: Database) -> None:
    """Una copia de la base por día, la primera vez que corre el cron (se guardan las últimas 60)."""
    if db.leer_ajuste(CLAVE_RESPALDO) == hoy_num():
        return
    import contextlib
    import io
    import main
    db.guardar_ajuste(CLAVE_RESPALDO, hoy_num())
    with contextlib.redirect_stdout(io.StringIO()):
        main._respaldar_db()


def esperar_distancia_minima(db: Database, dormir) -> None:
    """Tras un corte, no envía antes de DELAY_MIN_SEG desde el último mensaje."""
    fila = db.consultar("SELECT MAX(fecha_envio) AS f FROM envios")[0]["f"]
    if fila:
        falta = config.DELAY_MIN_SEG - (config.ahora_utc() - config.desde_iso(fila)).total_seconds()
        if falta > 0:
            dormir(falta)


def hacer_dormir(db: Database):
    def dormir(segundos: float) -> None:
        fin = time.monotonic() + max(0.0, float(segundos))
        while True:
            db.guardar_ajuste(CLAVE_LATIDO, int(time.time()))
            if db.leer_ajuste(CLAVE_DETENER):
                raise KeyboardInterrupt          # el motor pasa lo pendiente a mañana
            resto = fin - time.monotonic()
            if resto <= 0:
                return
            time.sleep(min(LATIDO_SEG, resto))
    return dormir


def trabajar(db: Optional[Database] = None, client=None, sender_cls=None) -> str:
    """Una pasada. Devuelve qué hizo (para el registro y las pruebas)."""
    from sender_agent import SenderAgent, imprimir_resultado
    from whatsapp_client import WhatsAppClient

    bloqueo = Bloqueo(ruta_bloqueo())
    if not bloqueo.tomar():
        return "OCUPADO"
    try:
        db = db or Database()
        db.guardar_ajuste(CLAVE_PASADA, int(time.time()))       # la página muestra si el cron funciona
        respaldo_diario(db)
        resolver_envio_cortado(db)
        campana_id = campana_autorizada(db)
        if not campana_id:
            return "SIN_TRABAJO"
        campana = db.obtener_campana(campana_id)
        if campana is None or campana["estado"] in ("COMPLETADA", "DETENIDA"):
            db.guardar_ajuste(CLAVE_FECHA, 0)
            return "SIN_TRABAJO"
        dormir = hacer_dormir(db)
        try:
            dormir(0)                            # primer latido y lectura de "detener"
            esperar_distancia_minima(db, dormir)
            config.validar(requiere_api=True)
            agente = (sender_cls or SenderAgent)(db, ClienteVigilado(client or WhatsAppClient(), db),
                                                 sleep_fn=dormir, salida=db.anotar_registro, continuar_corte=True)
            resultado = agente.ejecutar(campana_id)
        except KeyboardInterrupt:              # "Detener" antes de empezar a enviar
            db.anotar_registro("Detenido antes de empezar. Lo pendiente queda para otro día.")
            resultado = None
        if resultado:
            imprimir_resultado(resultado, salida=db.anotar_registro)
        db.guardar_ajuste(CLAVE_FECHA, 0)        # el día terminó: mañana hay que confirmar otra vez
        return resultado.motivo_fin if resultado else "DETENIDO"
    except Exception as error:
        log.exception("El trabajador falló")
        if db:
            db.anotar_registro(f"ERROR: el envío se cortó: {error}. Se reintentará en un minuto.")
        return "ERROR"
    finally:
        if db:
            db.guardar_ajuste(CLAVE_LATIDO, 0)
        bloqueo.soltar()


def lanzar_en_segundo_plano() -> None:
    """Arranca un trabajador aparte para no esperar al cron. Si falla, el cron lo hará."""
    import subprocess
    opciones = {"cwd": str(config.BASE_DIR), "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if os.name == "nt":
        opciones["creationflags"] = 0x08000000 | 0x00000200      # sin ventana, grupo aparte
    else:
        opciones["start_new_session"] = True
    try:
        # En el hosting, sys.executable puede ser el lanzador de Passenger: se prefiere el Python del entorno
        python = os.path.join(sys.prefix, "bin", "python")
        python = python if os.name != "nt" and os.path.isfile(python) else sys.executable
        subprocess.Popen([python, os.path.join(str(config.BASE_DIR), "trabajador.py")], **opciones)
    except OSError:
        log.exception("No pude lanzar el trabajador; lo hará la tarea cron")


if __name__ == "__main__":
    config.configurar_logging()
    resultado = trabajar()
    if resultado not in ("SIN_TRABAJO", "OCUPADO"):       # el registro del cron no crece cada minuto
        print(time.strftime("%Y-%m-%d %H:%M"), resultado)
    # Mensajes de clientes que el webhook no pudo pasarle al chatbot (proyecto aparte)
    try:
        import reenvio_bot
        r = reenvio_bot.reintentar_pendientes(Database())
        if r["entregados"] or r["descartados"]:
            print(time.strftime("%Y-%m-%d %H:%M"), "REENVIO_BOT", r)
    except Exception:
        log.exception("Falló el reintento de reenvíos al chatbot")
