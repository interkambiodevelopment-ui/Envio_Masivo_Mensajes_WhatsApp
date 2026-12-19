# -*- coding: utf-8 -*-
"""
interfaz.py - Interfaz web LOCAL de Gusanito Lector. Usa el mismo motor que main.py.

    py interfaz.py        ->  http://127.0.0.1:5001   (puerto: INTERFAZ_PORT en .env)

  - "Revisar envío" es un dry-run con los chequeos de Meta: no envía ni guarda nada.
  - Para enviar hay que ver a quiénes les llega y escribir ENVIAR. Las pantallas están en web/.
  - Hay que entrar con usuario y contraseña (py main.py usuario NOMBRE).
  - Solo un envío a la vez y lo hace trabajador.py, no la página: aunque se cierre el navegador, sigue.
    "Detener por hoy" pasa lo pendiente a mañana.
  - Los formularios llevan un token de la sesión, para que otra página abierta no pueda enviar.
  - En una PC solo acepta peticiones de esa misma PC; en el hosting (MODO_SERVIDOR=1), desde internet.
"""
from __future__ import annotations

import contextlib
import hmac
import io
import json
import logging
import os
import secrets
import socket
import tempfile
import threading
from argparse import Namespace
from pathlib import Path

from flask import (Flask, Response, abort, jsonify, redirect, render_template, request,
                   send_from_directory, session, url_for)
from flask.sessions import SecureCookieSessionInterface
from werkzeug.utils import secure_filename

import config
import dashboard
import database
import importer
import main as motor
import scheduler_agent as scheduler
import trabajador
import usuarios
import templates
from database import Database
from whatsapp_client import ErrorMeta, PlantillaNoAprobada, WhatsAppClient, clasificar_error

log = logging.getLogger("interfaz")

app = Flask(__name__, template_folder="web", static_folder="web/static")
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024
TODOS = "todos"                       # opción explícita: sin filtro de segmento
CAMPOS = ("campana", "segmento", "plantilla", "flyer", "oferta", "vigencia")
ERRORES_USO = (motor.UsoError, config.ConfigError, scheduler.PlanError, templates.PlantillaError)

# ----------------------------------------------------------------------------

# Nombres para mostrar; los valores internos no cambian (los de las listas están en la base)
NOMBRE_PLANTILLA = {"plantilla_oferta_gusanito": "Una oferta", "plantilla_nuevo_ingreso": "Llegaron libros nuevos",
                    "plantilla_recordatorio_oferta": "La oferta está por terminar",
                    "plantilla_oferta_gusanito_v2": "Una oferta (con botón para darse de baja)"}
NOMBRE_ESTADO = {"BORRADOR": "Sin empezar", "PROGRAMADA": "Programado", "EN_CURSO": "Sin terminar",
                 "DETENIDA": "Detenido", "COMPLETADA": "Terminado"}


def _clave_sesion() -> bytes:
    """Se crea una vez y se guarda en datos/: la comparten todos los procesos del hosting."""
    ruta = config.CARPETA_DATOS / ".clave_sesion"
    if not ruta.is_file():
        config.CARPETA_DATOS.mkdir(parents=True, exist_ok=True)
        ruta.write_bytes(secrets.token_bytes(32))
    return ruta.read_bytes()


class _Sesiones(SecureCookieSessionInterface):
    def get_signing_serializer(self, aplicacion):
        if not aplicacion.secret_key:          # se lee recién al primer uso (antes de abrir la sesión)
            aplicacion.secret_key = _clave_sesion()
        return super().get_signing_serializer(aplicacion)


app.session_interface = _Sesiones()
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  PERMANENT_SESSION_LIFETIME=12 * 3600)


def _token() -> str:
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def _tipo_cambio(db: Database) -> float:
    """Soles por dólar: el que se guardó en la página, o TIPO_CAMBIO del .env."""
    return db.leer_ajuste("tipo_cambio_milesimas") / 1000 or config.TIPO_CAMBIO


def _dolares(mensajes: int, db: Database) -> str:
    usd = mensajes * config.COSTO_MENSAJE_USD
    return f"S/ {usd * _tipo_cambio(db):,.2f} (US$ {usd:,.2f})"


def _gasto(db: Database) -> dict:
    """Resumen de lo que Meta cobra (aproximado): hoy, este mes y el presupuesto del mes."""
    ahora = config.ahora_utc().astimezone(config.TZ)
    inicio_dia = ahora.replace(hour=0, minute=0, second=0, microsecond=0)
    inicio_mes = inicio_dia.replace(day=1)
    hoy = db.mensajes_cobrados(config.iso_utc(inicio_dia))
    mes = db.mensajes_cobrados(config.iso_utc(inicio_mes))
    cambio = _tipo_cambio(db)
    presupuesto = db.leer_ajuste("presupuesto_mensual_centimos") / 100          # en soles
    gastado = mes * config.COSTO_MENSAJE_USD * cambio
    soles = lambda n: f"S/ {n * config.COSTO_MENSAJE_USD * cambio:,.2f}"     # noqa: E731
    dolares = lambda n: f"US$ {n * config.COSTO_MENSAJE_USD:,.2f}"           # noqa: E731
    total = db.mensajes_cobrados()
    return {"hoy": soles(hoy), "hoy_usd": dolares(hoy), "hoy_n": hoy, "mes": soles(mes), "mes_usd": dolares(mes),
            "mes_n": mes, "total": soles(total), "total_usd": dolares(total),
            "tarifa": f"US$ {config.COSTO_MENSAJE_USD:g}", "cambio": f"{cambio:.3f}".rstrip("0").rstrip("."),
            "presupuesto": presupuesto, "pct": min(100, round(gastado * 100 / presupuesto)) if presupuesto else 0,
            "queda": f"S/ {max(0.0, presupuesto - gastado):,.2f}", "pasado": presupuesto and gastado > presupuesto,
            "mes_nombre": ("enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre "
                           "diciembre").split()[ahora.month - 1]}


def _pagina(plantilla: str, seccion: str, **datos):
    return render_template(
        plantilla, seccion=seccion, token=_token(), usuario=session.get("usuario"),
        hora=config.ahora_lima().strftime("%H:%M"),
        horario=f"{config.HORARIO_INICIO:%H:%M} a {config.HORARIO_FIN:%H:%M}", **datos)


def _ip() -> str:
    """IP de quien usa la página (en cPanel llega detrás de un proxy, en X-Forwarded-For)."""
    return (request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or request.remote_addr or "")[:45]


def _anotar(db: Database, texto: str, progreso: bool = True, usuario: str | None = None) -> None:
    """Guarda la acción en el historial de actividad (y, si `progreso`, también en el registro de envíos)."""
    if progreso:
        db.anotar_registro(texto)
    try:
        db.anotar_actividad(usuario if usuario is not None else session.get("usuario", ""), texto, _ip())
    except Exception:                                          # el historial nunca debe frenar una acción
        log.exception("No se pudo guardar la actividad")


@app.errorhandler(413)
def _muy_grande(_):
    return jsonify(error="El archivo es demasiado grande."), 413


@app.errorhandler(403)
def _prohibido(_):
    if request.path.startswith(("/api/", "/subir-flyer")):
        return jsonify(error="La página caducó. Recárgala e inténtalo de nuevo."), 403
    return ("<meta charset='utf-8'><p style='font:18px sans-serif;margin:40px'>La página caducó o no tienes "
            "permiso. <a href='/'>Vuelve a empezar</a>.</p>"), 403


LIBRES = {"entrar", "static", "primera_cuenta", "tarea"}


@app.before_request
def _proteger():
    app.config["SESSION_COOKIE_SECURE"] = config.MODO_SERVIDOR
    if not config.MODO_SERVIDOR and request.host.rsplit(":", 1)[0] not in ("127.0.0.1", "localhost"):
        abort(403)                       # en una PC, solo desde esa misma PC
    if request.method == "POST" and not hmac.compare_digest(
            request.form.get("token", "").encode("utf-8"), session.get("csrf", "-").encode("utf-8")):
        abort(403)
    if request.endpoint not in LIBRES and not session.get("usuario"):
        if request.path.startswith("/api/"):
            return jsonify(error="Tu sesión terminó. Vuelve a entrar."), 401
        return redirect(url_for("entrar", siguiente=request.full_path.rstrip("?") if request.method == "GET" else "/"))


@app.route("/entrar", methods=["GET", "POST"])
def entrar():
    error = None
    if request.method == "POST":
        db = Database()
        nombre, error = usuarios.comprobar(db, request.form.get("usuario", ""), request.form.get("clave", ""))
        if nombre:
            session.clear()
            session.permanent = True
            session["usuario"] = nombre
            session["csrf"] = secrets.token_urlsafe(32)        # token nuevo al entrar
            log.info("Entró a la página: %s", nombre)
            _anotar(db, f"{nombre} entró a la página.", progreso=False, usuario=nombre)
            siguiente = request.args.get("siguiente", "/")
            return redirect(siguiente if siguiente.startswith("/") and not siguiente.startswith("//") else "/", 303)
        escrito = request.form.get("usuario", "").strip()[:40]
        _anotar(db, f"Intento fallido de entrar como «{escrito}»: {error}", progreso=False, usuario=escrito)
    sin_usuarios = not usuarios.hay_usuarios(Database())
    return _pagina("entrar.html", "", error=error, sin_usuarios=sin_usuarios,
                   con_codigo=len(config.CODIGO_INSTALACION) >= 12), 401 if error else 200


def _clave_tarea() -> str:
    """Parte secreta de la dirección que visita el servicio externo de tareas (cron-job.org)."""
    ruta = config.CARPETA_DATOS / ".clave_tarea"
    if not ruta.is_file():
        config.CARPETA_DATOS.mkdir(parents=True, exist_ok=True)
        ruta.write_text(secrets.token_urlsafe(24), encoding="utf-8")
    return ruta.read_text(encoding="utf-8").strip()


@app.route("/tarea/<clave>", methods=["GET", "POST"])
def tarea(clave: str):
    """Reemplaza al cron de cPanel: cada visita pone en marcha al enviador (si hay algo que enviar)."""
    if not hmac.compare_digest(clave.encode(), _clave_tarea().encode()):
        abort(404)
    import time
    db = Database()
    if time.time() - db.leer_ajuste("ultima_tarea_externa") >= 30:      # como mucho dos veces por minuto
        db.guardar_ajuste("ultima_tarea_externa", int(time.time()))
        lanzar_trabajador()
    return "ok", 200, {"Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store"}


@app.post("/primera-cuenta")
def primera_cuenta():
    """Solo mientras no exista ningún usuario, y con el CODIGO_INSTALACION del .env."""
    db = Database()
    if usuarios.hay_usuarios(db) or len(config.CODIGO_INSTALACION) < 12:
        abort(403)
    error = None
    if not hmac.compare_digest(request.form.get("codigo", "").strip().encode(), config.CODIGO_INSTALACION.encode()):
        log.warning("Código de instalación incorrecto desde %s", request.remote_addr)
        error = "El código de instalación no es correcto."
    elif request.form.get("clave", "") != request.form.get("repetir", ""):
        error = "Las contraseñas no coinciden."
    else:
        try:
            usuarios.guardar(db, request.form.get("usuario", ""), request.form.get("clave", ""))
        except usuarios.ClaveInvalida as e:
            error = str(e)
    if error:
        return _pagina("entrar.html", "", error=error, sin_usuarios=True, con_codigo=True), 400
    nombre = request.form["usuario"].strip()
    session.clear()
    session.update(usuario=nombre, csrf=secrets.token_urlsafe(32))
    session.permanent = True
    _anotar(db, f"Se creó la primera cuenta: {nombre}.")
    return redirect(url_for("inicio"), 303)


@app.post("/usuarios/agregar")
def agregar_usuario():
    db = Database()
    nombre = request.form.get("usuario", "").strip()
    if any(u["usuario"].lower() == nombre.lower() for u in usuarios.listar(db)):
        return redirect(url_for("cuenta", error="Ya existe alguien con ese usuario.") + "#personas", 303)
    if request.form.get("clave", "") != request.form.get("repetir", ""):
        return redirect(url_for("cuenta", error="Las contraseñas no coinciden.") + "#personas", 303)
    try:
        usuarios.guardar(db, nombre, request.form.get("clave", ""))
    except usuarios.ClaveInvalida as e:
        return redirect(url_for("cuenta", error=str(e)) + "#personas", 303)
    _anotar(db, f"{session['usuario']} agregó a {nombre} para que pueda entrar.")
    return redirect(url_for("cuenta", aviso=f"Listo: {nombre} ya puede entrar.") + "#personas", 303)


@app.post("/usuarios/borrar")
def borrar_usuario():
    db = Database()
    nombre = request.form.get("usuario", "")
    if nombre.lower() == session["usuario"].lower():
        return redirect(url_for("cuenta", error="No puedes quitarte a ti mismo.") + "#personas", 303)
    if usuarios.borrar(db, nombre):
        _anotar(db, f"{session['usuario']} quitó el acceso a {nombre}.")
    return redirect(url_for("cuenta", aviso=f"{nombre} ya no puede entrar.") + "#personas", 303)


@app.post("/salir")
def salir():
    _anotar(Database(), f"{session.get('usuario', '')} salió.", progreso=False)
    session.clear()
    return redirect(url_for("entrar"), 303)


@app.route("/cuenta", methods=["GET", "POST"])
def cuenta():
    error = aviso = None
    if request.method == "POST":
        db = Database()
        nueva = request.form.get("nueva", "")
        if not usuarios.comprobar(db, session["usuario"], request.form.get("actual", ""))[0]:
            error = "La contraseña actual no es correcta."
        elif nueva != request.form.get("repetir", ""):
            error = "Las contraseñas nuevas no coinciden."
        else:
            try:
                usuarios.guardar(db, session["usuario"], nueva)
                aviso = "Listo, tu contraseña cambió."
                _anotar(db, f"{session['usuario']} cambió su contraseña.", progreso=False)
            except usuarios.ClaveInvalida as e:
                error = str(e)
    import time
    pasada = Database().leer_ajuste(trabajador.CLAVE_PASADA)
    minutos = int((time.time() - pasada) // 60) if pasada else None
    return _pagina("cuenta.html", "/cuenta", error=error or request.args.get("error"),
                   aviso=aviso or request.args.get("aviso"), cron_minutos=minutos,
                   personas=usuarios.listar(Database()),
                   url_tarea=request.host_url.rstrip("/") + url_for("tarea", clave=_clave_tarea()))

_DIAS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
_MESES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
          "noviembre", "diciembre")


def _dia_legible(d, hoy) -> str:
    if d == hoy:
        return "Hoy"
    if (hoy - d).days == 1:
        return "Ayer"
    return f"{_DIAS[d.weekday()].capitalize()} {d.day} de {_MESES[d.month - 1]}" + (
        f" de {d.year}" if d.year != hoy.year else "")


POR_PAGINA_ACTIVIDAD = 200


@app.get("/actividad")
def actividad():
    """Quién hizo qué y cuándo: entradas, envíos, listas, flyers, bajas, importaciones..."""
    db = Database()
    persona = request.args.get("persona", "").strip()
    antes = request.args.get("antes", 0, type=int)
    filas = db.leer_actividad(persona, POR_PAGINA_ACTIVIDAD + 1, antes)
    hoy = config.ahora_utc().astimezone(config.TZ).date()
    dias: list[dict] = []
    for f in filas[:POR_PAGINA_ACTIVIDAD]:
        local = config.desde_iso(f["fecha"]).astimezone(config.TZ)
        dia = _dia_legible(local.date(), hoy)
        if not dias or dias[-1]["dia"] != dia:
            dias.append({"dia": dia, "filas": []})
        texto, quien = f["texto"], f["usuario"] + " "
        if quien.strip() and texto.lower().startswith(quien.lower()):     # «jose jose borró…» -> «jose borró…»
            texto = texto[len(quien):]
        dias[-1]["filas"].append({**f, "texto": texto, "hora": local.strftime("%H:%M"),
                                  "alerta": f["texto"].startswith("Intento fallido")})
    unicos = {p.lower(): p for p in db.usuarios_con_actividad() if p}
    unicos.update({u["usuario"].lower(): u["usuario"] for u in usuarios.listar(db)})    # como está escrito en la cuenta
    personas = sorted(unicos.values(), key=str.lower)
    return _pagina("actividad.html", "/cuenta", dias=dias, persona=persona, personas=personas,
                   siguiente=filas[POR_PAGINA_ACTIVIDAD - 1]["id"] if len(filas) > POR_PAGINA_ACTIVIDAD else 0)


# ----------------------------------------------------------------------------
# Envío: lo hace trabajador.py (fuera de la página) y todo su estado está en la base
# ----------------------------------------------------------------------------


def lanzar_trabajador() -> None:
    trabajador.lanzar_en_segundo_plano()


def _respaldar_y_preparar(db, campana, existe) -> int:
    return motor.preparar_envio(db, campana, existe)

_CAPTURA = threading.Lock()


def _capturar(funcion, *args):
    """(resultado, texto impreso). Reutiliza las funciones de consola de main.py."""
    with _CAPTURA:
        texto = io.StringIO()
        with contextlib.redirect_stdout(texto):
            resultado = funcion(*args)
    return resultado, texto.getvalue().strip()


def _formulario() -> dict:
    f = {k: request.form.get(k, "").strip() for k in CAMPOS}
    f["campana"] = "_".join(f["campana"].split())
    faltan = [k for k, v in f.items() if not v]
    if faltan:                         # sin esto, main.py los pediría por la consola
        raise motor.UsoError("Faltan datos: " + ", ".join(faltan))
    return f

def _revisar(db: Database, f: dict):
    """Dry-run y los mismos chequeos que `main.py enviar`. No escribe nada."""
    args = Namespace(**{**f, "segmento": None if f["segmento"] == TODOS else f["segmento"]})
    ahora = config.ahora_utc()
    campana, existe = motor.definir_campana(db, args)
    if existe and f["segmento"] == TODOS and campana.get("segmento"):
        raise motor.UsoError(f"La campaña ya existe para el segmento {campana['segmento']}; no se cambia a TODOS.")
    # El trabajador del servidor continúa el mismo día (continuar_corte=True): la revisión usa la misma regla.
    hoy_n, listo = motor.vista_previa(db, campana, existe, ahora, continuar_corte=True)
    client = None
    if listo:
        print()
        if not config.en_horario_permitido(ahora):
            print(f"NO SE PUEDE ENVIAR: estás fuera del horario de envío "
                  f"({config.HORARIO_INICIO:%H:%M} a {config.HORARIO_FIN:%H:%M}).")
            listo = False
        elif existe and campana["estado"] == "DETENIDA" and not motor.pausada_a_mano(campana) \
                and session.get("reanudar") != campana["id"]:
            print(f"NO SE PUEDE ENVIAR: el envío se detuvo por seguridad ({campana.get('motivo_detencion')}). "
                  f"Cuando esté resuelto, ve a Historial y pulsa «Reanudar».")
            listo = False
        else:
            config.validar(requiere_api=True)
            client = WhatsAppClient()
            listo = motor.chequear_numero(client) and motor.chequear_plantilla(client, campana["plantilla"])
    return campana, existe, hoy_n, listo, client


def _persona(nombre: str, telefono: str) -> dict:
    return {"nombre": nombre or "(sin nombre)", "telefono": scheduler.enmascarar_telefono(telefono)}


def _mostrar_plan(f: dict, error: str | None = None):
    """Pantalla 2: a quién le llega, qué dice y qué falta resolver."""
    db = Database()
    (campana, existe, hoy_n, listo, _), salida = _capturar(_revisar, db, f)
    lineas = [x.strip() for x in salida.splitlines()]
    problemas = [x.split(":", 1)[1].strip() for x in lineas if x.startswith("NO SE PUEDE ENVIAR:")]
    avisos = [x.split(":", 1)[1].strip() for x in lineas
              if x.startswith("AVISO:") and "no se bloquea el día" not in x and "personas únicas;" not in x]
    if ya_hoy := db.contar_unicos_dia(config.ahora_utc()):
        avisos.append(f"Hoy ya escribiste a {ya_hoy} {'persona' if ya_hoy == 1 else 'personas'}. "
                      f"El máximo es {config.MAX_POR_DIA} por día.")
    avisos += [x for x in lineas if x.startswith("El Guardián dejaría fuera")]
    pendientes = db.listar_envios_pendientes(campana["id"]) if existe else []
    excluidos: list = []
    if pendientes or (existe and db.estadisticas_campana(campana["id"])["total"]):
        personas = [_persona(e["cliente_nombre"], e["telefono_e164"]) for e in pendientes]
        dias = [f"Hoy: {hoy_n}", f"Otros días: {len(personas) - hoy_n}"] if hoy_n != len(personas) else []
    else:
        plan_ = scheduler.construir_plan(db, campana, campana.get("segmento"), config.ahora_utc())
        clientes = {c["id"]: c for c in db.listar_clientes_elegibles()}
        personas = [_persona(clientes[i]["nombre"], clientes[i]["telefono_e164"]) for i, _, _ in plan_.asignaciones]
        dias = [f"{d.dia_semana} {d.fecha[8:]}/{d.fecha[5:7]}: {d.cantidad} mensajes, "
                f"unas {scheduler.formatear_duracion(d.duracion_seg)}" for d in plan_.dias]
        excluidos = plan_.excluidos
        problemas = [x.replace("No hay clientes elegibles (activos con opt_in = TRUE) para esta campaña.",
                               "No hay nadie a quien enviarle en ese grupo. Puede que estén de baja, no hayan "
                               "aceptado mensajes o ya hayan recibido esta oferta.")
                     for x in plan_.errores] + problemas
    if not listo and not problemas:
        problemas = ["Abre el detalle técnico, al final de la página, para ver el motivo."]
    try:
        variables = templates.armar_variables("María", campana["oferta"], campana["vigencia"])
        mensaje = templates.renderizar_body(campana["plantilla"], variables)
    except templates.PlantillaError:
        mensaje = ""
    foto = Path(campana["flyer_path"]).name if campana.get("flyer_path") and _usa_flyer(campana["plantilla"]) else ""
    return _pagina("plan.html", "/", f=f, salida=salida, listo=listo, hoy_n=hoy_n, problemas=problemas,
                   avisos=avisos, personas=personas, dias=dias, excluidos=excluidos, mensaje=mensaje,
                   foto=foto, existe=existe, error=error)


# ----------------------------------------------------------------------------
# Rutas
# ----------------------------------------------------------------------------


def _usa_flyer(plantilla: str) -> bool:
    """El recordatorio se aprobó en Meta sin imagen."""
    d = templates.PLANTILLAS.get(plantilla)
    return bool(d) and d.imagen


def _titulo(nombre: str) -> str:
    d = templates.PLANTILLAS.get(nombre)
    return NOMBRE_PLANTILLA.get(nombre) or (d.titulo if d and d.titulo else nombre)


def _nombre_sugerido(db: Database, prefijo: str = "envio") -> str:
    base = nombre = f"{prefijo}_{config.ahora_utc().astimezone(config.TZ):%Y-%m-%d}"
    n = 1
    while db.obtener_ultima_campana_por_nombre(nombre):
        n += 1
        nombre = f"{base}_{n}"
    return nombre


_CACHE_PLANTILLAS: dict = {"hasta": 0.0, "datos": None}


def _plantillas_meta():
    """Cómo están aprobadas las plantillas en Meta: {nombre: {texto, pie, botones, imagen} o None si no está
    aprobada}. None si no se pudo consultar. Se guarda 10 minutos para no consultar en cada visita."""
    import time
    from concurrent.futures import ThreadPoolExecutor
    if time.time() < _CACHE_PLANTILLAS["hasta"]:
        return _CACHE_PLANTILLAS["datos"]
    try:
        config.validar(requiere_api=True)
        client = WhatsAppClient()
    except Exception:
        return None

    def una(nombre):
        try:
            t = client.verificar_plantilla_aprobada(nombre)
        except PlantillaNoAprobada:
            return nombre, None
        info = {"texto": templates.PLANTILLAS[nombre].body, "pie": "", "botones": [],
                "imagen": WhatsAppClient.tiene_header_imagen(t)}
        for c in t.get("components") or []:
            if c.get("type") == "BODY" and c.get("text"):
                info["texto"] = c["text"]
            elif c.get("type") == "FOOTER":
                info["pie"] = c.get("text", "")
            elif c.get("type") == "BUTTONS":
                info["botones"] = [("🔗 " if b.get("type") == "URL" else "↩ ") + b.get("text", "")
                                   for b in c.get("buttons") or []]
        return nombre, info

    try:
        with ThreadPoolExecutor(4) as hilos:
            datos = dict(hilos.map(una, templates.PLANTILLAS))
        _CACHE_PLANTILLAS.update(hasta=time.time() + 600, datos=datos)
    except Exception:
        log.warning("No pude consultar las plantillas en Meta", exc_info=True)
        datos = None
        _CACHE_PLANTILLAS.update(hasta=time.time() + 60, datos=None)
    return datos


# ----------------------------------------------------------------------------
# Mensajes: crear plantillas en Meta desde la página
# ----------------------------------------------------------------------------

ESTADO_META = {"APPROVED": ("Aprobada: ya se puede usar", "bien"), "PENDING": ("En revisión de Meta", ""),
               "IN_APPEAL": ("En apelación", ""), "REJECTED": ("Rechazada", "mal"), "PAUSED": ("Pausada por Meta", "mal"),
               "DISABLED": ("Desactivada por Meta", "mal"), "NO_EXISTE": ("No está en Meta", "mal")}
MOTIVO_RECHAZO = {"INVALID_FORMAT": "el formato no es válido (revisa los datos y el texto)",
                  "TAG_CONTENT_MISMATCH": "el texto no corresponde a un mensaje de marketing",
                  "PROMOTIONAL": "Meta lo consideró inadecuado como promoción",
                  "ABUSIVE_CONTENT": "Meta consideró el contenido inapropiado",
                  "SCAM": "Meta sospechó de engaño o estafa"}


def _mensajes(error: str | None = None, f: dict | None = None, codigo: int = 200):
    filas, error_meta = [], None
    try:
        config.validar(requiere_api=True)
        estados = {e["plantilla"]: e for e in templates.estado_plantillas(WhatsAppClient())}
    except Exception as e:                        # sin conexión: se muestra igual lo que hay
        estados, error_meta = {}, f"No pude consultar Meta ({e}). Los estados no están actualizados."
    ocultas = Database().plantillas_ocultas()
    for n, d in templates.PLANTILLAS.items():
        e = estados.get(n, {})
        texto, tono = ESTADO_META.get(e.get("estado"), (e.get("estado") or "Sin consultar", ""))
        motivo = e.get("motivo_rechazo") if e.get("motivo_rechazo") not in (None, "", "NONE") else ""
        if motivo:
            texto += ": " + MOTIVO_RECHAZO.get(motivo, motivo)
        filas.append({"titulo": _titulo(n), "nombre": n, "estado": texto, "tono": tono, "imagen": d.imagen,
                      "botones": list(d.botones) if d.titulo or n.endswith("_v2") else [],
                      "enlace": d.enlace,
                      "texto": templates.renderizar_body(n, list(templates.EJEMPLO_PROPIAS)),
                      "propia": bool(d.titulo), "oculta": n in ocultas,
                      "editable": bool(d.titulo) and e.get("estado") in EDITABLES})
    filas.sort(key=lambda x: (not x["propia"], x["titulo"].lower()))
    flyers = [p.name for p in sorted(config.CARPETA_FLYERS.glob("*"), key=lambda p: -p.stat().st_mtime)
              if p.suffix.lower() in config.FLYER_EXTENSIONES]
    editando = None
    nombre_ed = (f or {}).get("nombre") or request.args.get("editar", "")
    if nombre_ed and templates.PLANTILLAS.get(nombre_ed) and templates.PLANTILLAS[nombre_ed].titulo:
        d = templates.PLANTILLAS[nombre_ed]
        editando = {"nombre": nombre_ed, "titulo": d.titulo, "imagen": d.imagen}
        if not f:                                          # primera vez: el formulario con lo que tiene hoy
            f = {"texto": templates.body_a_texto(d.body), "imagen": "si" if d.imagen else "no",
                 "enlace_texto": d.enlace[0] if d.enlace else "", "enlace_url": d.enlace[1] if d.enlace else "",
                 "baja": "si" if d.botones else "no"}
    return _pagina("mensajes.html", "/mensajes", filas=filas, error=error or error_meta, f=f or {}, flyers=flyers,
                   pie=templates.FOOTER_TEXTO, sin_app_id=not config.APP_ID, editando=editando,
                   hecho=request.args.get("hecho")), codigo


EDITABLES = ("APPROVED", "REJECTED", "PAUSED")          # Meta no deja editar las que están en revisión


def _leer_mensaje(f: dict, con_imagen: bool) -> tuple:
    """Valida el texto y los botones del formulario de Mensajes. Lanza PlantillaError."""
    body = templates.texto_a_body(f["texto"])
    enlace = templates.validar_enlace(f["enlace_texto"], f["enlace_url"])
    flyer = config.CARPETA_FLYERS / Path(f["flyer"]).name if f["flyer"] else None
    if con_imagen and (not flyer or not flyer.is_file()):
        raise templates.PlantillaError("Elige un flyer de ejemplo: Meta lo pide para revisar el mensaje.")
    if con_imagen and not config.APP_ID:
        raise templates.PlantillaError(
            "Para mensajes con flyer falta el número de tu app de Meta: agrega APP_ID en el archivo .env "
            "(developers.facebook.com → tu app → Configuración → Básica → Identificador de la app).")
    return body, enlace, flyer


def _formulario_mensaje() -> dict:
    f = {k: request.form.get(k, "").strip()
         for k in ("titulo", "texto", "imagen", "flyer", "enlace_texto", "enlace_url", "nombre")}
    f["baja"] = "si" if request.form.get("baja") else "no"         # casilla: sin marcar no llega
    return f


def _en_uso(db: Database, nombre: str) -> str:
    abiertas = db.campanas_abiertas_con_plantilla(nombre)
    if not abiertas:
        return ""
    return (f"Lo usa el envío «{abiertas[0]['nombre']}», que no ha terminado. Termínalo o cancela sus pendientes "
            "en Historial y vuelve a intentarlo.")


def _botones_texto(enlace: tuple, con_baja: bool) -> str:
    return ((f", con el botón «{enlace[0]}» que abre {enlace[1]}" if enlace else "")
            + ("" if con_baja else ", SIN el botón «No recibir más»"))


@app.post("/mensajes/ocultar")
def ocultar_mensaje():
    nombre = request.form.get("nombre", "")
    if nombre not in templates.PLANTILLAS:
        abort(404)
    ocultar = request.form.get("ocultar") == "si"
    db = Database()
    db.ocultar_plantilla(nombre, ocultar)
    _anotar(db, f"{session['usuario']} {'ocultó' if ocultar else 'volvió a mostrar'} el mensaje «{_titulo(nombre)}» "
                "en Nuevo envío.", progreso=False)
    return redirect(url_for("mensajes", hecho="oculta" if ocultar else "visible") + "#tus-mensajes", 303)


@app.post("/mensajes/borrar")
def borrar_mensaje():
    """Solo los creados desde la página. Se borra en Meta; el nombre no se vuelve a usar."""
    nombre = request.form.get("nombre", "")
    db = Database()
    propia = db.plantilla_propia(nombre) or abort(404)
    if (motivo := _en_uso(db, nombre)):
        return _mensajes(f"No se puede eliminar «{propia['titulo']}». {motivo}", None, 409)
    try:
        config.validar(requiere_api=True)
        cliente = WhatsAppClient()
        try:
            cliente.borrar_plantilla(nombre)
        except ErrorMeta:
            if cliente.obtener_plantilla(nombre) is not None:     # sigue en Meta: el error es real
                raise
    except (ErrorMeta, config.ConfigError) as e:
        return _mensajes(f"Meta no dejó eliminar «{propia['titulo']}»: {e}", None, 400)
    db.marcar_plantilla_eliminada(nombre)
    templates.PLANTILLAS.pop(nombre, None)
    config.PLANTILLAS_PERMITIDAS.discard(nombre)
    _CACHE_PLANTILLAS.update(hasta=0.0)
    _anotar(db, f"{session['usuario']} eliminó el mensaje «{propia['titulo']}» (también en Meta).", progreso=False)
    return redirect(url_for("mensajes", hecho="eliminada") + "#tus-mensajes", 303)


@app.post("/mensajes/editar")
def editar_mensaje():
    """Cambia el texto y los botones de un mensaje creado desde la página. Meta lo vuelve a revisar."""
    f = _formulario_mensaje()
    nombre = f["nombre"]
    db = Database()
    propia = db.plantilla_propia(nombre) or abort(404)
    anterior = templates.PLANTILLAS[nombre]
    con_baja = f["baja"] == "si"
    try:
        body, enlace, flyer = _leer_mensaje(f, anterior.imagen)
        if (motivo := _en_uso(db, nombre)):
            raise templates.PlantillaError(motivo)
        config.validar(requiere_api=True, requiere_app_id=anterior.imagen)
    except (templates.PlantillaError, config.ConfigError) as e:
        return _mensajes(str(e), f, 400)
    nueva = templates.registrar_propia(nombre, propia["titulo"], body, anterior.imagen, enlace, con_baja=con_baja)
    problemas = templates.validar_definicion(nueva)
    if not problemas:
        try:
            cliente = WhatsAppClient()
            actual = cliente.obtener_plantilla(nombre)
            if not actual:
                raise templates.PlantillaError("Ese mensaje ya no está en Meta.")
            if actual.get("status") not in EDITABLES:
                raise templates.PlantillaError(
                    "Meta todavía lo está revisando: espera a que diga «Aprobada» o «Rechazada» para editarlo.")
            handle = cliente.obtener_handle_ejemplo(flyer) if anterior.imagen else ""
            cliente.editar_plantilla(actual["id"], templates.construir_componentes(nombre, handle))
        except (ErrorMeta, OSError, templates.PlantillaError) as e:
            problemas = [f"Meta no aceptó el cambio: {e}" if isinstance(e, ErrorMeta) else str(e)]
    if problemas:
        templates.PLANTILLAS[nombre] = anterior                 # queda como estaba
        return _mensajes("; ".join(problemas), f, 400)
    db.actualizar_plantilla_propia(nombre, body, enlace, con_baja)
    _CACHE_PLANTILLAS.update(hasta=0.0)
    _anotar(db, f"{session['usuario']} editó el mensaje «{propia['titulo']}»{_botones_texto(enlace, con_baja)}. "
                "Meta lo vuelve a revisar.", progreso=False)
    return redirect(url_for("mensajes", hecho="editada") + "#tus-mensajes", 303)


@app.get("/mensajes")
def mensajes():
    return _mensajes()


@app.post("/mensajes/crear")
def crear_mensaje():
    f = _formulario_mensaje()
    f["nombre"] = ""
    con_imagen, con_baja = f["imagen"] != "no", f["baja"] == "si"
    try:
        titulo = " ".join(f["titulo"].split())[:50]
        if not titulo:
            raise templates.PlantillaError("Ponle un nombre al mensaje (solo lo ves tú).")
        if any(_titulo(n).lower() == titulo.lower() for n in templates.PLANTILLAS):
            raise templates.PlantillaError(f"Ya tienes un mensaje llamado «{titulo}». Usa otro nombre.")
        body, enlace, flyer = _leer_mensaje(f, con_imagen)
        config.validar(requiere_api=True, requiere_app_id=con_imagen)
    except (templates.PlantillaError, config.ConfigError) as e:
        return _mensajes(str(e), f, 400)
    db = Database()
    usados = set(templates.PLANTILLAS) | {p["nombre"] for p in db.plantillas_propias(incluir_eliminadas=True)}
    nombre = templates.nombre_para_meta(titulo, usados)          # un nombre borrado en Meta queda bloqueado 30 días
    d = templates.registrar_propia(nombre, titulo, body, con_imagen, enlace, con_baja=con_baja)
    problemas = templates.validar_definicion(d)
    resultado = None
    if not problemas:
        try:
            resultado = templates.crear_plantillas(WhatsAppClient(), flyer, [nombre])[0]
        except (ErrorMeta, OSError, templates.PlantillaError) as e:
            problemas = [str(e)]
    if problemas or resultado["accion"] != "CREADA":
        templates.PLANTILLAS.pop(nombre, None)                  # no quedó creada: no se ofrece
        config.PLANTILLAS_PERMITIDAS.discard(nombre)
        detalle = "; ".join(problemas) if problemas else (
            "Ya existe en Meta una plantilla con ese nombre; usa otro nombre." if resultado["accion"] == "YA_EXISTE"
            else f"Meta no la aceptó: {resultado.get('detalle', '')}")
        return _mensajes(detalle, f, 400)
    db.guardar_plantilla_propia(nombre, titulo, body, con_imagen, session["usuario"], enlace, con_baja=con_baja)
    _anotar(db, f"{session['usuario']} envió a Meta el mensaje «{titulo}» para aprobación"
                + _botones_texto(enlace, con_baja) + ".")
    log.warning("Plantilla %s creada en Meta por %s", nombre, session["usuario"])
    _CACHE_PLANTILLAS.update(hasta=0.0)
    return redirect(url_for("mensajes", hecho="creada"), 303)


def _nombre_de_lista(db: Database, clave: str) -> str:
    return "Todos" if clave == TODOS else db.nombre_lista(clave)


def _inicio(f: dict, error: str | None = None):
    db = Database()
    nombres = {l["clave"]: _nombre_sugerido(db, l["clave"]) for l in db.listas()}
    nombres[TODOS] = _nombre_sugerido(db, "todos")
    automatico = not f.get("campana")
    f = {**f, "campana": f.get("campana") or nombres.get(f.get("segmento"), _nombre_sugerido(db))}
    flyers = [f"flyers/{p.name}" for p in sorted(config.CARPETA_FLYERS.glob("*"), key=lambda p: -p.stat().st_mtime)
              if p.suffix.lower() in config.FLYER_EXTENSIONES]
    segmentos = [{"valor": s["clave"], "texto": s["nombre"], "cantidad": len(db.listar_clientes_elegibles(s["clave"]))}
                 for s in db.listas()]
    segmentos.append({"valor": TODOS, "texto": "Todos", "cantidad": len(db.listar_clientes_elegibles(None))})
    vacias = [s["texto"] for s in segmentos if not s["cantidad"]]
    segmentos = [s for s in segmentos if s["cantidad"] or s["valor"] == f.get("segmento")]
    abiertas = []
    en_curso = trabajador.campana_autorizada(db)
    for c in db.consultar("""SELECT * FROM "campañas" WHERE estado != 'COMPLETADA' ORDER BY id DESC"""):
        if c["id"] == en_curso:
            continue
        abiertas.append({"pendientes": db.contar_pendientes(c["id"]), "estado_texto": NOMBRE_ESTADO[c["estado"]],
                         "datos": {"campana": c["nombre"], "segmento": c["segmento"] or TODOS,
                                   "plantilla": c["plantilla"], "flyer": c["flyer_path"] or "",
                                   "oferta": c["oferta"], "vigencia": c["vigencia"]}})
    meta = _plantillas_meta()
    textos, sin_aprobar = {}, []
    ocultas = db.plantillas_ocultas()
    for n, d in templates.PLANTILLAS.items():
        if n in ocultas and n != f.get("plantilla"):       # oculto en Mensajes (salvo si ya estaba elegido)
            continue
        if meta is None:              # sin conexión con Meta: se muestran todas; el plan lo revisará
            textos[n] = {"texto": d.body, "pie": "", "botones": [], "imagen": _usa_flyer(n)}
        elif meta.get(n):
            textos[n] = meta[n]
        else:
            sin_aprobar.append(_titulo(n))
    return _pagina(
        "inicio.html", "/", f=f, error=error, segmentos=segmentos, flyers=flyers, abiertas=abiertas,
        vacias=vacias, nombres=nombres, automatico=automatico, gasto=_gasto(db),
        hoy=config.fecha_local_str(config.ahora_utc()),
        textos=textos, sin_aprobar=sin_aprobar, meta_ok=meta is not None,
        plantillas=[{"nombre": n, "texto": _titulo(n),
                     "ayuda": ("Con flyer" if i["imagen"] else "Solo texto, sin flyer")
                              + (" y botón con enlace" if any(b.startswith("🔗") for b in i["botones"]) else "")
                              + (" y botón para darse de baja" if any(not b.startswith("🔗") for b in i["botones"])
                                 else "")}
                    for n, i in textos.items()])


@app.get("/")
def inicio():
    return _inicio({k: request.args.get(k, "").strip() for k in CAMPOS})


@app.post("/plan")
def plan():
    try:
        return _mostrar_plan(_formulario())
    except (*ERRORES_USO, ErrorMeta) as error:
        return _inicio({k: request.form.get(k, "") for k in CAMPOS}, str(error)), 400


@app.post("/enviar")
def enviar():
    try:
        f = _formulario()
        if request.form.get("confirmacion", "").strip().upper() != "ENVIAR":
            return _mostrar_plan(f, "No se envió nada: para confirmar hay que escribir ENVIAR."), 400
        candado = trabajador.Bloqueo(str(config.CARPETA_DATOS / "confirmar.lock"))
        if not candado.tomar():
            raise motor.UsoError("Otra persona está confirmando un envío en este momento. Inténtalo de nuevo.")
        try:
            db = Database()
            if trabajador.campana_autorizada(db):
                raise motor.UsoError("Ya hay un envío en curso. Míralo en Progreso.")
            (campana, existe, hoy_n, listo, _), _ = _capturar(_revisar, db, f)
            if not listo or hoy_n > request.form.get("hoy_n", 0, type=int):
                return _mostrar_plan(f, "El plan cambió desde que lo viste. No se envió nada; "
                                        "revísalo de nuevo."), 409
            campana_id, _ = _capturar(_respaldar_y_preparar, db, campana, existe)
            session.pop("reanudar", None)
            _anotar(db, f"Envío de «{campana['nombre']}» confirmado por {session['usuario']}.")
            log.warning("Envío de %s confirmado por %s", campana["nombre"], session["usuario"])
            if hoy_n:
                trabajador.autorizar(db, campana_id)
                lanzar_trabajador()
        finally:
            candado.soltar()
    except (*ERRORES_USO, ErrorMeta) as error:
        return _inicio({k: request.form.get(k, "") for k in CAMPOS}, str(error)), 400
    return redirect(url_for("ver_progreso"), 303)


@app.post("/detener")
def detener():
    db = Database()
    trabajador.pedir_detener(db)
    _anotar(db, f"{session['usuario']} pidió detener el envío por hoy.")
    return redirect(url_for("ver_progreso"), 303)


@app.get("/flyer/<nombre>")
def flyer(nombre: str):
    if Path(nombre).suffix.lower() not in config.FLYER_EXTENSIONES:
        abort(404)
    return send_from_directory(config.CARPETA_FLYERS, nombre)


@app.post("/subir-flyer")
def subir_flyer():
    archivo = request.files.get("archivo")
    datos = archivo.read() if archivo else b""
    if datos.startswith(b"\xff\xd8\xff"):
        extension = ".jpg"
    elif datos.startswith(b"\x89PNG\r\n\x1a\n"):
        extension = ".png"
    else:
        return jsonify(error="Elige una imagen JPG o PNG."), 400
    if len(datos) > config.FLYER_MAX_BYTES:
        return jsonify(error="El flyer pesa más de 5 MB. Comprímelo y súbelo otra vez."), 400
    base = Path(secure_filename(archivo.filename or "")).stem or "flyer"
    destino, n = config.CARPETA_FLYERS / (base + extension), 1
    while destino.exists():                                # nunca reemplaza un flyer ya usado
        n += 1
        destino = config.CARPETA_FLYERS / f"{base}_{n}{extension}"
    config.CARPETA_FLYERS.mkdir(exist_ok=True)
    destino.write_bytes(datos)
    _anotar(Database(), f"{session['usuario']} subió el flyer {destino.name}.", progreso=False)
    return jsonify(nombre=destino.name)


@app.post("/flyers/borrar")
def borrar_flyer():
    """No borra un flyer que use un envío sin terminar (el servidor puede necesitar volver a subirlo)."""
    nombre = Path(request.form.get("nombre", "")).name
    ruta = config.CARPETA_FLYERS / nombre
    if not nombre or ruta.suffix.lower() not in config.FLYER_EXTENSIONES or not ruta.is_file():
        return jsonify(error="Ese flyer ya no existe."), 404
    db = Database()
    usado = [c["nombre"] for c in db.consultar("""SELECT nombre, flyer_path FROM "campañas"
                                                 WHERE estado != 'COMPLETADA' AND flyer_path IS NOT NULL""")
             if Path(c["flyer_path"]).name == nombre]
    if usado:
        return jsonify(error=f"No se puede borrar: lo usa el envío sin terminar «{usado[0]}». "
                             f"Termínalo o cancélalo en Historial primero."), 409
    ruta.unlink()
    _anotar(db, f"{session['usuario']} borró el flyer {nombre}.")
    return jsonify(ok=True)


@app.get("/progreso")
def ver_progreso():
    return _pagina("progreso.html", "/historial" if request.args.get("id") else "/progreso")


# Motivos de «No entregado» en palabras simples: (qué pasó, qué hacer, ¿es un problema de la lista?)
MOTIVOS_NO_ENTREGADO = {
    "131049": ("Meta limita cuántas ofertas recibe cada persona de todas las empresas, y esa persona ya recibió "
               "suficientes.", "No es un problema de tu lista ni de tu número. Intenta otro día.", False),
    "130472": ("Meta tiene ese número en una prueba suya en la que no entrega publicidad.",
               "No es un problema de tu lista. No depende de ti.", False),
    "131026": ("El número no tiene WhatsApp o usa una versión muy antigua.",
               "Revisa que el número esté bien escrito. Si lo está, ese cliente no puede recibir mensajes.", True),
    "131050": ("La persona eligió en WhatsApp no recibir más ofertas de tu negocio.",
               "Quedó dada de baja sola. No le volverá a llegar nada.", False),
    "131056": ("Se enviaron demasiados mensajes seguidos a ese mismo número.",
               "Espera unas horas antes de escribirle otra vez.", False),
    "131021": ("Ese número es el mismo WhatsApp del negocio.", "Quítalo de la lista.", True),
    "131053": ("WhatsApp no pudo cargar el flyer.", "Revisa que el flyer sea JPG o PNG de menos de 5 MB.", False),
    "131048": ("Meta limitó tus envíos por reportes o baja calidad del número.",
               "Detén los envíos y revisa la calidad del número en WhatsApp Manager.", False),
}


def _motivo_no_entregado(codigo) -> tuple[str, str, bool]:
    codigo = str(codigo or "").strip()
    if codigo in MOTIVOS_NO_ENTREGADO:
        return MOTIVOS_NO_ENTREGADO[codigo]
    regla = clasificar_error(codigo or None)
    return (regla.get("descripcion") or "Meta no dio el motivo.",
            "Si se repite con muchas personas, avísale a quien mantiene el sistema.", False)


def _estado_persona(e: dict) -> tuple[str, str]:
    if e["estado"] == "PENDIENTE":
        return "Por enviar", ""
    if e["estado"] == "ENVIADO":
        return ("Leído", "bien") if e["fecha_leido"] else ("Entregado", "bien") if e["fecha_entregado"] \
            else ("Enviado", "")
    return ("Omitido", "mal") if e["estado"] == "BLOQUEADO" else ("No entregado", "mal")


def _relanzar_si_toca(db: Database) -> None:
    """Como mucho un intento por minuto; el bloqueo de trabajador.py impide que haya dos."""
    import time
    if time.time() - db.leer_ajuste("ultimo_relanzamiento") >= 60:
        db.guardar_ajuste("ultimo_relanzamiento", int(time.time()))
        lanzar_trabajador()


@app.get("/api/estado")
def api_estado():
    db = Database()
    pedida = request.args.get("id", type=int)
    en_curso = trabajador.campana_autorizada(db)
    # Sin un envío pedido ni uno en curso, Progreso no muestra envíos viejos
    campana = dashboard.seleccionar_campana(db, pedida or en_curso) if (pedida or en_curso) else None
    activo = bool(en_curso) and campana is not None and campana["id"] == en_curso
    datos = {"campana": campana["nombre"] if campana else "-", "estado": "-", "enviados": 0,
             "entregados": 0, "leidos": 0, "pendientes": 0, "fallidos": 0, "bloqueados": 0, "pct": 0,
             "personas": [], "no_entregados": [], "motivo": "", "titular": "No hay ningún envío en curso", "aviso": "",
             "costo": "US$ 0.00", "lista": "", "vacio": campana is None}
    if campana:
        st = db.estadisticas_campana(campana["id"])
        faltan = st["PENDIENTE"]
        datos["costo"] = _dolares(db.mensajes_cobrados(campana_id=campana["id"]), db)
        seg = campana.get("segmento") or ""
        datos["lista"] = ("Lista: " + ", ".join(db.nombre_lista(s) if s in database.SEGMENTOS_VALIDOS
                                               else "una lista ya borrada" for s in seg.split("|") if s)
                          if seg else "Lista: Todos")
        datos.update(estado=campana["estado"], enviados=st["ENVIADO"], entregados=st["entregados"],
                     leidos=st["leidos"], pendientes=faltan, fallidos=st["FALLIDO"] + st["NO_ENTREGADO"],
                     bloqueados=st["BLOQUEADO"],
                     pct=round((st["total"] - faltan) * 100 / st["total"]) if st["total"] else 0)
        if activo:
            datos["titular"] = f"Enviando, faltan {faltan}" if faltan else "Terminando el envío..."
            latido = trabajador.segundos_desde_latido(db)
            if latido is None or latido > 60:
                _relanzar_si_toca(db)            # sin depender del cron mientras alguien mira Progreso
            if latido is None or latido > 150:
                datos["aviso"] = ("El enviador todavía no arranca. Si en 2 minutos sigue así, revisa la tarea "
                                  "cron del hosting (ver INSTALAR_CPANEL.md).")
        elif campana["estado"] == "DETENIDA":
            datos.update(titular="Envío detenido", motivo=campana.get("motivo_detencion") or "")
        elif campana["estado"] == "COMPLETADA":
            datos["titular"] = "Envío terminado"
        else:
            datos["titular"] = f"En espera, faltan {faltan} por enviar"
        grupos: dict = {}
        for e in db.consultar("""SELECT c.nombre, c.telefono_e164, e.estado, e.fecha_entregado, e.fecha_leido,
                                        e.error_code
                                 FROM envios e JOIN clientes c ON c.id = e.cliente_id
                                 WHERE e."campaña_id" = ? ORDER BY e.fecha_envio IS NULL, e.fecha_envio DESC, e.id
                                 LIMIT 500""", (campana["id"],)):
            texto, tono = _estado_persona(e)
            persona = {**_persona(e["nombre"], e["telefono_e164"]), "estado": texto, "tono": tono, "motivo": ""}
            if e["estado"] in ("FALLIDO", "NO_ENTREGADO"):
                que, hacer, de_lista = _motivo_no_entregado(e["error_code"])
                persona["motivo"] = que
                g = grupos.setdefault(str(e["error_code"] or "-"), {"codigo": str(e["error_code"] or "-"),
                                      "que": que, "hacer": hacer, "de_lista": de_lista, "personas": []})
                g["personas"].append(persona["nombre"])
            datos["personas"].append(persona)
        datos["no_entregados"] = sorted(grupos.values(), key=lambda g: -len(g["personas"]))
    lineas = [f["texto"] for f in db.leer_registro(limite=200)]
    return jsonify(activo=activo, lineas=lineas, **datos)


HECHOS = {"baja": ("Listo: no recibirá más mensajes.", "bien"),
          "ya_baja": ("Ese número ya estaba de baja.", ""),
          "reactivado": ("Listo: vuelve a recibir mensajes.", "bien"),
          "sin_permiso": ("No se reactivó: marca la casilla solo si el cliente te pidió volver.", "mal"),
          "numero_malo": ("Ese número no es válido. Escríbelo con 9 dígitos, por ejemplo 987654321.", "mal"),
          "lista_creada": ("Lista creada. Ahora sube el Excel con sus clientes.", "bien"),
          "lista_borrada": ("Lista borrada. Sus clientes siguen en tu lista general.", "bien"),
          "lista_renombrada": ("Nombre de la lista cambiado.", "bien"),
          "quitado": ("Listo: lo saqué de esa lista. Sigue en tus clientes.", "bien")}


@app.post("/clientes/baja")
def clientes_baja():
    db = Database()
    if request.form.get("cliente"):                       # desde la fila de la lista
        cliente = db.obtener_cliente(request.form.get("cliente", 0, type=int)) or abort(404)
        telefono = cliente["telefono_e164"]
    else:                                                 # número escrito a mano
        try:
            telefono = importer.normalizar_telefono(request.form.get("telefono", ""))
        except importer.TelefonoInvalido:
            return redirect(url_for("importar", hecho="numero_malo"), 303)
        cliente = db.obtener_cliente_por_telefono(telefono)
    if cliente and cliente["estado"] == "BAJA":
        return redirect(url_for("importar", hecho="ya_baja"), 303)
    resultado = db.marcar_opt_out(telefono, "MANUAL:" + session["usuario"])
    _anotar(db, f"{session['usuario']} dio de baja a {scheduler.enmascarar_telefono(telefono)}.")
    log.warning("Baja manual de %s por %s (%s envíos bloqueados)", scheduler.enmascarar_telefono(telefono),
                session["usuario"], resultado["envios_bloqueados"])
    return redirect(url_for("importar", hecho="baja"), 303)


@app.post("/clientes/reactivar")
def clientes_reactivar():
    if request.form.get("pidio") != "si":
        return redirect(url_for("importar", hecho="sin_permiso"), 303)
    db = Database()
    cliente = db.obtener_cliente(request.form.get("cliente", 0, type=int))
    if not cliente or not db.reactivar_cliente(cliente["id"], f"Reactivado desde la página por {session['usuario']}"
                                                             f"; el cliente lo pidió."):
        abort(404)
    _anotar(db, f"{session['usuario']} reactivó a {scheduler.enmascarar_telefono(cliente['telefono_e164'])}.")
    return redirect(url_for("importar", hecho="reactivado"), 303)


def _archivo_revision(rid: str, extension: str = "bin") -> Path:
    return config.CARPETA_DATOS / "revisiones" / f"{rid}.{extension}"


def _correcciones(rid: str) -> dict:
    """Lo corregido en la página hasta ahora + lo que llega en este formulario (campos c-FILA-CAMPO)."""
    ruta = _archivo_revision(rid, "json")
    try:
        guardadas = json.loads(ruta.read_text(encoding="utf-8")) if ruta.is_file() else {}
    except ValueError:
        guardadas = {}
    for clave, valor in request.form.items():
        partes = clave.split("-")
        if len(partes) == 3 and partes[0] == "c" and partes[1].isdigit() and partes[2] in ("nombre", "telefono", "opt_in"):
            guardadas.setdefault(partes[1], {})[partes[2]] = valor.strip()[:80]
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ruta.write_text(json.dumps(guardadas, ensure_ascii=False), encoding="utf-8")
    return guardadas


def _borrar_revision(rid: str) -> None:
    for extension in ("bin", "json"):
        _archivo_revision(rid, extension).unlink(missing_ok=True)


@app.route("/importar", methods=["GET", "POST"])
def importar():
    resultado = error = None
    lista = ""
    if request.method == "POST":
        guardar = request.form.get("accion") == "importar"
        archivo = request.files.get("archivo")
        revision = request.form.get("revision", "")
        lista = request.form.get("lista", "")
        correcciones: dict = {}
        if archivo:
            nombre, datos = archivo.filename or "", archivo.read()
        elif revision and revision == session.get("revision") and _archivo_revision(revision).is_file():
            nombre, datos = session.get("revision_nombre", ""), _archivo_revision(revision).read_bytes()
            correcciones = _correcciones(revision)
        else:
            nombre, datos = "", b""
        sufijo = Path(nombre).suffix.lower()
        if not lista:
            error = "Elige a qué lista van estos clientes."
        elif sufijo not in (".csv", ".xlsx"):
            error = "Esa revisión ya no está disponible. Sube el archivo otra vez." if revision \
                else "Elige un archivo .csv o .xlsx."
        else:
            with tempfile.TemporaryDirectory() as carpeta:     # la lista no queda copiada en el proyecto
                ruta = Path(carpeta) / ("clientes" + sufijo)
                ruta.write_bytes(datos)
                try:
                    resultado = importer.importar(ruta, aplicar=guardar, lista=lista or None,
                                                  correcciones=correcciones)
                    resultado.lista = Database().nombre_lista(lista) if lista else ""
                    resultado.archivo = nombre
                    if guardar:
                        _anotar(Database(), f"{session['usuario']} importó {nombre} a la lista «{resultado.lista}»: "
                                f"{resultado.nuevos} nuevos, {resultado.actualizados} actualizados, "
                                f"{resultado.rechazados} con errores"
                                + (f" ({resultado.corregidas} filas corregidas en la página)" if resultado.corregidas
                                   else "") + ".", progreso=False)
                    if correcciones and not guardar:
                        pass                                    # sigue la misma revisión, con sus correcciones
                    elif (anterior := session.pop("revision", None)):
                        _borrar_revision(anterior)
                    if not guardar and not correcciones:
                        rid = secrets.token_urlsafe(12)
                        _archivo_revision(rid).parent.mkdir(parents=True, exist_ok=True)
                        _archivo_revision(rid).write_bytes(datos)
                        session.update(revision=rid, revision_nombre=nombre)
                except importer.ArchivoInvalido as e:
                    error = str(e)
                except Exception:
                    log.exception("No se pudo importar el archivo")
                    error = "No pude leer el archivo. Comprueba que sea un CSV o Excel válido."
    db = Database()
    listas = [{**l, "cantidad": db.clientes_en_lista(l["clave"])} for l in db.listas()]
    nombres_listas = {l["clave"]: l["nombre"] for l in listas}
    ver = request.args.get("ver", "")
    if ver not in nombres_listas:
        ver = ""
    clientes = db.consultar("SELECT * FROM clientes WHERE ? = '' OR '|' || segmento || '|' LIKE ? "
                            "ORDER BY nombre COLLATE NOCASE", (ver, f"%|{ver}|%"))
    for c in clientes:
        c["grupo"] = ", ".join(nombres_listas.get(s, s) for s in c["segmento"].split("|") if s) or "Sin lista"
        c["estado_texto"], c["tono"] = {
            "BAJA": ("De baja", "mal"), "INVALIDO": ("Número inválido", "mal")}.get(
            c["estado"], ("Recibe mensajes", "bien") if c["opt_in"] else ("No aceptó mensajes", ""))
    hecho = HECHOS.get(request.args.get("hecho", ""))
    error = error or request.args.get("error_lista")
    sin_telefono = [config.desde_iso(b["fecha_baja"]).astimezone(config.TZ).strftime("%d/%m/%Y %H:%M")
                    for b in Database().bajas_sin_telefono()]
    return _pagina("importar.html", "/importar", r=resultado, error=error, clientes=clientes,
                   hecho=hecho, sin_telefono=sin_telefono, listas=listas, ver=ver,
                   ver_nombre=nombres_listas.get(ver, ""), total_clientes=db.consultar(
                       "SELECT COUNT(*) AS n FROM clientes")[0]["n"],
                   lista=lista or request.args.get("lista", ""),
                   revision=session.get("revision", ""), no_son_nombres=sorted(templates.NO_SON_NOMBRES), relleno=sorted(templates.PALABRAS_DE_RELLENO), aceptan=sum(c["tono"] == "bien" for c in clientes))


@app.get("/plantilla-clientes")
def plantilla_clientes():
    Database()                                           # carga las listas creadas en la página
    archivo = io.BytesIO()
    importer.crear_plantilla(archivo)
    # Se responde con los bytes y no con send_file: en cPanel (Passenger) send_file con un archivo en
    # memoria falla con «io.UnsupportedOperation: fileno».
    return Response(archivo.getvalue(),
                    mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="clientes_plantilla.xlsx"'})


@app.get("/historial")
def historial():
    db = Database()
    filas = []
    en_curso = trabajador.campana_autorizada(db)
    for c in db.consultar('SELECT id, nombre, oferta, estado, motivo_detencion FROM "campañas" ORDER BY id DESC'):
        st = db.estadisticas_campana(c["id"])
        c["frenada"] = c["estado"] == "DETENIDA" and not motor.pausada_a_mano(c)
        c["costo"] = _dolares(db.mensajes_cobrados(campana_id=c["id"]), db)
        c["en_curso"] = c["id"] == en_curso
        filas.append({**c, "total": st["total"], "enviados": st["ENVIADO"], "entregados": st["entregados"],
                      "leidos": st["leidos"], "pendientes": st["PENDIENTE"],
                      "fallidos": st["FALLIDO"] + st["NO_ENTREGADO"], "estado_texto": NOMBRE_ESTADO[c["estado"]]})
    return _pagina("historial.html", "/historial", filas=filas, error=request.args.get("error"),
                   gasto=_gasto(db), aviso=request.args.get("aviso"))


@app.post("/cancelar-pendientes")
def cancelar_pendientes():
    db = Database()
    campana = db.obtener_campana(request.form.get("campana", 0, type=int)) or abort(404)
    if trabajador.campana_autorizada(db) == campana["id"]:
        return redirect(url_for("historial", error="Ese envío está en curso. Primero pulsa «Detener por hoy»."), 303)
    n = db.cancelar_pendientes(campana["id"], session["usuario"])
    _anotar(db, f"{session['usuario']} canceló {n} mensajes pendientes de «{campana['nombre']}».")
    return redirect(url_for("historial", aviso=f"Listo: se quitaron {n} mensajes que faltaban de «{campana['nombre']}»."), 303)


@app.post("/presupuesto")
def presupuesto():
    def numero(campo):
        texto = request.form.get(campo, "").replace(",", ".").replace("S/", "").replace("$", "").strip()
        return max(0.0, float(texto)) if texto else None
    try:
        monto, cambio = numero("monto"), numero("cambio")
    except ValueError:
        return redirect(url_for("historial", error="Escribe solo números, por ejemplo 70 o 3.45.") + "#gastos", 303)
    db = Database()
    if monto is not None:
        db.guardar_ajuste("presupuesto_mensual_centimos", round(monto * 100))
    if cambio is not None:
        if not 1 <= cambio <= 10:
            return redirect(url_for("historial", error="El tipo de cambio debe estar entre 1 y 10 soles por dólar.") + "#gastos", 303)
        db.guardar_ajuste("tipo_cambio_milesimas", round(cambio * 1000))
    cambios = ([f"presupuesto mensual S/ {monto:,.2f}"] if monto is not None else []) + \
              ([f"tipo de cambio {cambio:.3f}"] if cambio is not None else [])
    if cambios:
        _anotar(db, f"{session['usuario']} cambió " + " y ".join(cambios) + ".", progreso=False)
    return redirect(url_for("historial", aviso="Guardado.") + "#gastos", 303)


@app.post("/listas/crear")
def crear_lista():
    db = Database()
    try:
        clave = db.crear_lista(request.form.get("nombre", ""))
    except ValueError as e:
        return redirect(url_for("importar", error_lista=str(e)), 303)
    _anotar(db, f"{session['usuario']} creó la lista «{db.nombre_lista(clave)}».")
    return redirect(url_for("importar", lista=clave, hecho="lista_creada") + "#subir", 303)


@app.post("/listas/borrar")
def borrar_lista():
    db = Database()
    clave = request.form.get("lista", "")
    nombre = db.nombre_lista(clave)
    n = db.borrar_lista(clave)
    _anotar(db, f"{session['usuario']} borró la lista «{nombre}» ({n} clientes la tenían; siguen en Clientes).")
    return redirect(url_for("importar", hecho="lista_borrada"), 303)


@app.post("/listas/renombrar")
def renombrar_lista():
    db = Database()
    clave = request.form.get("lista", "")
    antes = db.nombre_lista(clave)
    try:
        db.renombrar_lista(clave, request.form.get("nombre", ""))
    except ValueError as e:
        return redirect(url_for("importar", error_lista=str(e)) + "#listas", 303)
    _anotar(db, f"{session['usuario']} cambió el nombre de la lista «{antes}» a «{db.nombre_lista(clave)}».",
            progreso=False)
    return redirect(url_for("importar", hecho="lista_renombrada") + "#listas", 303)


@app.post("/listas/quitar")
def quitar_de_lista():
    """Saca a un cliente de una lista (sigue en Clientes y en sus otras listas)."""
    db = Database()
    cliente = db.obtener_cliente(request.form.get("cliente", 0, type=int)) or abort(404)
    clave = request.form.get("lista", "")
    resto = "|".join(s for s in cliente["segmento"].split("|") if s and s != clave)
    with db._conexion() as c:
        c.execute("UPDATE clientes SET segmento = ? WHERE id = ?", (resto, cliente["id"]))
    _anotar(db, f"{session['usuario']} quitó a {scheduler.enmascarar_telefono(cliente['telefono_e164'])} "
                f"de la lista «{db.nombre_lista(clave)}».", progreso=False)
    return redirect(url_for("importar", hecho="quitado", ver=clave) + "#tu-lista", 303)


@app.post("/reanudar")
def reanudar():
    """Un envío frenado por seguridad: quien lo reanuda escribe REANUDAR y luego pasa por el plan y ENVIAR."""
    db = Database()
    campana = db.obtener_campana(request.form.get("campana", 0, type=int))
    if not campana or campana["estado"] != "DETENIDA":
        abort(404)
    if request.form.get("confirmacion", "").strip().upper() != "REANUDAR":
        return redirect(url_for("historial", error="Para reanudar hay que escribir REANUDAR."), 303)
    session["reanudar"] = campana["id"]
    _anotar(db, f"{session['usuario']} va a reanudar «{campana['nombre']}», detenido por: "
                       f"{campana.get('motivo_detencion') or '-'}")
    datos = {"campana": campana["nombre"], "segmento": campana["segmento"] or TODOS, "plantilla": campana["plantilla"],
             "flyer": campana["flyer_path"] or "", "oferta": campana["oferta"], "vigencia": campana["vigencia"]}
    return redirect(url_for("inicio", **datos), 303)


def _ya_abierta() -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", config.INTERFAZ_PORT)) == 0


def aplicacion_completa():
    """La página más el webhook de Meta en /meta/webhook. Es lo que usa passenger_wsgi.py en el hosting."""
    from werkzeug.middleware.dispatcher import DispatcherMiddleware
    import webhook_server
    return DispatcherMiddleware(app, {"/meta": webhook_server.crear_app()})


def _cron_local(parar: threading.Event) -> None:
    """En una PC no hay cron: este hilo hace de respaldo del enviador mientras la página esté abierta."""
    while not parar.wait(60):
        try:
            trabajador.trabajar()
        except Exception:
            log.exception("El enviador local falló")


def _abrir_en_esta_pc() -> None:
    import webbrowser
    from werkzeug.serving import run_simple
    direccion = f"http://127.0.0.1:{config.INTERFAZ_PORT}"
    if _ya_abierta():                            # segundo doble clic: solo abre el navegador
        webbrowser.open(direccion)
        return
    config.configurar_logging()
    logging.getLogger("werkzeug").setLevel(logging.WARNING)     # la página consulta cada 2 s
    threading.Thread(target=_cron_local, args=(threading.Event(),), daemon=True).start()
    print(f"Abre: {direccion}   (Ctrl+C para cerrar)")
    if not usuarios.hay_usuarios(Database()):
        print("Primero crea un usuario: py main.py usuario TU_NOMBRE")
    threading.Timer(1.5, webbrowser.open, args=(direccion,)).start()
    run_simple("127.0.0.1", config.INTERFAZ_PORT, aplicacion_completa(), threaded=True)


def _avisar_error(texto: str) -> None:
    """Con el acceso directo (pythonw) no hay consola: el error se muestra en una ventana."""
    print(texto)
    if os.name == "nt":
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, texto, "Gusanito Lector no pudo abrir", 0x10)


if __name__ == "__main__":
    import sys
    for nombre in ("stdout", "stderr"):          # con pythonw (acceso directo) no hay consola
        if getattr(sys, nombre) is None:
            setattr(sys, nombre, open(os.devnull, "w", encoding="utf-8"))
    try:
        _abrir_en_esta_pc()
    except KeyboardInterrupt:
        pass
    except Exception as error:
        log.exception("La página no pudo abrir")
        _avisar_error(f"No se pudo abrir la página: {error}\n\nMás detalle en logs/gusanito.log")
        raise SystemExit(1)
