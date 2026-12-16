# -*- coding: utf-8 -*-
"""
main.py - Línea de comandos de Gusanito Lector (WhatsApp Cloud API oficial).

    python main.py importar [clientes.csv] [--validar-solo]
    python main.py plantillas --estado | --mostrar | --json | --crear --flyer flyers/x.jpg
    python main.py simular --dry-run --campaña=oferta_gusanito --segmento=padres_compraron \
           --flyer=flyers/oferta_2x1_cuentos.jpg --oferta="2x1 en cuentos infantiles" \
           --vigencia="el domingo 29 de noviembre"
    python main.py enviar  --campaña=oferta_gusanito --segmento=padres_compraron \
           --flyer=flyers/oferta_2x1_cuentos.jpg --oferta="2x1 en cuentos infantiles" \
           --vigencia="el domingo 29 de noviembre"                   # día 1 (crea y programa)
    python main.py enviar  --campaña=oferta_gusanito                  # días 2, 3, 4: continúa lo pendiente
    python main.py enviar  --campaña=oferta_gusanito --reanudar       # tras un freno de emergencia
    python main.py estado  [--campaña=oferta_gusanito] [--calidad]
    python main.py webhook [--puerto 5000]
    python main.py baja 987654321                                     # da de baja a mano (sin número: lista)
    python main.py usuario maria                                      # crea el usuario o cambia su contraseña
    python main.py mañana --campaña=oferta_gusanito                  # días 2 al 13: atajo amistoso

REGLAS QUE ESTE ARCHIVO HACE CUMPLIR
    - `enviar` SIEMPRE muestra primero el dry-run completo y SIEMPRE pide confirmación manual S/N.
    No existe un --yes. Sin terminal interactiva, se niega a enviar.
    - Solo envía dentro de 09:00-19:00 America/Lima.
    - La plantilla debe estar APPROVED y ser MARKETING en Meta antes de pedir la confirmación.
    - La plantilla se deduce del nombre de la campaña (oferta_gusanito -> plantilla_oferta_gusanito,
    nuevo_ingreso -> plantilla_nuevo_ingreso, recordatorio_oferta -> plantilla_recordatorio_oferta).
    También sirven sufijos: oferta_gusanito_diciembre. Si no, indica --plantilla.
"""
from __future__ import annotations

import argparse
import logging
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

import config
import dashboard
import importer
import progreso
import scheduler_agent as scheduler
import templates
from database import Database, normalizar_segmentos
from guardian_agent import ENVIAR, Guardian
from sender_agent import SenderAgent, imprimir_resultado
from whatsapp_client import ErrorMeta, PlantillaNoAprobada, WhatsAppClient

class UsoError(Exception):
    """Argumentos incompletos o contradictorios."""

# ----------------------------------------------------------------------------
# Utilidades de consola
# ----------------------------------------------------------------------------

def _preparar_consola() -> None:
    for flujo in (sys.stdout, sys.stderr):
        try:
            flujo.reconfigure(errors="replace")      # emojis sin romper consolas antiguas
        except (AttributeError, ValueError):
            pass

def _silenciar_consola() -> None:
    """El enviador ya imprime sus mensajes; en consola solo errores del log. Todo va a logs/gusanito.log."""
    for manejador in logging.getLogger().handlers:
        if type(manejador) is logging.StreamHandler:
            manejador.setLevel(logging.ERROR)

def _interactivo() -> bool:
    return bool(sys.stdin) and sys.stdin.isatty()

def _pedir(valor: Optional[str], etiqueta: str) -> str:
    if valor and str(valor).strip():
        return str(valor).strip()
    if _interactivo():
        try:
            ingresado = input(f"{etiqueta}: ").strip()
        except EOFError:
            ingresado = ""
        if ingresado:
            return ingresado
    raise UsoError(f"Falta: {etiqueta}.")

def confirmar(pregunta: str) -> bool:
    """Confirmación manual S/N. Solo 'S' o 'SI' continúan; cualquier otra cosa cancela."""
    if not _interactivo():
        print("Este comando exige confirmación manual y no hay una terminal interactiva.")
        return False
    try:
        respuesta = input(f"{pregunta} [S/N]: ")
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return respuesta.strip().upper() in ("S", "SI", "SÍ")

def confirmar_palabra(palabra: str, pregunta: str) -> bool:
    if not _interactivo():
        print("Este comando exige confirmación manual y no hay una terminal interactiva.")
        return False
    try:
        return input(f"{pregunta}: ").strip().upper() == palabra
    except (EOFError, KeyboardInterrupt):
        print()
        return False

RESPALDOS_A_CONSERVAR = 60


def _respaldar_db() -> None:
    """Bloque 7 - Copia gusanito.db a backups/ antes de enviar. Si algo se corta, no pierdes el avance."""
    origen = config.DB_PATH
    if not origen.is_file():
        return
    carpeta = config.BASE_DIR / "backups"
    carpeta.mkdir(exist_ok=True)
    ahora = config.ahora_lima()
    destino = carpeta / f"gusanito_{ahora:%Y-%m-%d_%H-%M-%S}.db"
    try:
        # API de respaldo de SQLite: incluye lo que aún esté en el archivo -wal
        con_origen, con_destino = sqlite3.connect(origen), sqlite3.connect(destino)
        try:
            con_origen.backup(con_destino)
        finally:
            con_destino.close()
            con_origen.close()
        print(f"Respaldo guardado: {destino.name}")
        for viejo in sorted(carpeta.glob("gusanito_*.db"))[:-RESPALDOS_A_CONSERVAR]:
            viejo.unlink(missing_ok=True)                     # el espacio del hosting no es infinito
    except (OSError, sqlite3.Error) as error:
        print(f"AVISO: no pude hacer el respaldo ({error}). Sigo sin respaldo.")

# ----------------------------------------------------------------------------
# Definición de la campaña
# ----------------------------------------------------------------------------

def _norm(texto) -> str:
    return " ".join(str(texto or "").split()).lower()

def inferir_plantilla(nombre_campana: str, plantilla_arg: Optional[str]) -> str:
    if plantilla_arg:
        plantilla = plantilla_arg.strip()
        if plantilla not in templates.PLANTILLAS:
            raise UsoError(f"Plantilla desconocida: {plantilla!r}. Disponibles: {', '.join(templates.PLANTILLAS)}")
        return plantilla
    n = _norm(nombre_campana).replace(" ", "_")
    for candidata in (n, f"plantilla_{n}"):
        if candidata in templates.PLANTILLAS:
            return candidata
    for plantilla in templates.PLANTILLAS:
        sufijo = plantilla.removeprefix("plantilla_")
        if n == sufijo or n.startswith(sufijo + "_"):
            return plantilla
    raise UsoError(
        f"No sé qué plantilla usar para la campaña {nombre_campana!r}. Agrega --plantilla=... "
        f"(una de: {', '.join(templates.PLANTILLAS)}) o llama a la campaña como 'oferta_gusanito', "
        f"'nuevo_ingreso' o 'recordatorio_oferta' (se aceptan sufijos: oferta_gusanito_diciembre).")

def resolver_flyer(ruta: str) -> tuple[Path, str]:
    """(ruta absoluta, texto a guardar en la base). Si no la encuentra, prueba dentro de flyers/."""
    absoluta = scheduler.resolver_ruta_flyer(ruta)
    if not absoluta.is_file():
        alterna = config.CARPETA_FLYERS / Path(ruta).name
        if alterna.is_file():
            absoluta = alterna
    try:
        guardado = absoluta.relative_to(config.BASE_DIR).as_posix()
    except ValueError:
        guardado = str(absoluta)
    return absoluta, guardado

def _error_flyer(ruta: Path) -> Optional[str]:
    try:
        WhatsAppClient._validar_imagen(ruta)
    except ErrorMeta as error:
        return error.mensaje
    return None

def _tiene_envios(db: Database, campana: dict) -> bool:
    if not campana.get("id"):
        return False
    return db.consultar('SELECT COUNT(*) AS n FROM envios WHERE "campaña_id" = ?',
                        (campana["id"],))[0]["n"] > 0

def _verificar_coherencia(existente: dict, args, seg_arg: Optional[str]) -> None:
    """Una campaña a mitad de camino no cambia de oferta, flyer ni segmento."""
    diferencias = []
    if args.oferta and _norm(args.oferta) != _norm(existente["oferta"]):
        diferencias.append("oferta")
    if args.vigencia and _norm(args.vigencia) != _norm(existente["vigencia"]):
        diferencias.append("vigencia")
    if args.plantilla and args.plantilla.strip() != existente["plantilla"]:
        diferencias.append("plantilla")
    if seg_arg is not None and seg_arg != (existente.get("segmento") or ""):
        diferencias.append("segmento")
    if args.flyer and resolver_flyer(args.flyer)[1] != existente.get("flyer_path"):
        diferencias.append("flyer")
    if diferencias:
        raise UsoError(
            f"La campaña '{existente['nombre']}' ya existe con otro valor de: {', '.join(diferencias)}. "
            f"No se cambia a mitad de campaña. Para una campaña nueva usa otro nombre en --campaña=..., "
            f"o ejecuta sin esos parámetros para continuar la existente.")

def definir_campana(db: Database, args) -> tuple[dict, bool]:
    """(campaña, ya_existe). Si es nueva, devuelve un diccionario SIN id y no escribe en la base."""
    nombre = (args.campana or "").strip()
    if not nombre:
        raise UsoError("Indica la campaña: --campaña=oferta_gusanito")
    try:
        seg_arg = normalizar_segmentos(args.segmento) if args.segmento else None
    except ValueError as error:
        raise UsoError(str(error))

    existente = db.obtener_ultima_campana_por_nombre(nombre)
    if existente and existente["estado"] != "COMPLETADA":
        _verificar_coherencia(existente, args, seg_arg)
        return existente, True
    if existente and not (args.oferta or args.vigencia or args.flyer):
        raise UsoError(
            f"La campaña '{nombre}' ya está COMPLETADA. Para una nueva usa otro nombre en "
            f"--campaña=... e indica --oferta, --vigencia y --flyer.")

    plantilla = inferir_plantilla(nombre, args.plantilla)
    oferta = _pedir(args.oferta, "Oferta (ej. 2x1 en cuentos infantiles)")
    vigencia = _pedir(args.vigencia, "Vigencia (ej. el domingo 29 de noviembre)")
    flyer = _pedir(args.flyer, "Ruta del flyer (ej. flyers/oferta_2x1_cuentos.jpg)")
    _, guardado = resolver_flyer(flyer)
    return {
        "id": None, "nombre": nombre, "plantilla": plantilla, "media_id": None, "media_fecha": None,
        "flyer_path": guardado, "oferta": oferta, "vigencia": vigencia, "segmento": seg_arg,
        "estado": "BORRADOR", "motivo_detencion": None,
    }, False

# ----------------------------------------------------------------------------
# Dry-run
# ----------------------------------------------------------------------------

def vista_pendiente(db: Database, campana: dict, ahora: datetime,
                    salida=print, continuar_corte: bool = False) -> int:
    """Dry-run de una campaña ya programada (días 2, 3, 4...). Devuelve cuántos saldrían HOY.
    continuar_corte: el que envía es el trabajador del servidor, que continúa el mismo día lo que quedó
    (por ejemplo, tras reanudar un envío frenado). Sin esto la revisión decía 0 y no se enviaba nada."""
    guardian = Guardian(db)
    cid = campana["id"]
    hoy = config.fecha_local_str(ahora)
    stats = db.estadisticas_campana(cid)
    total_pendiente = stats["PENDIENTE"]

    salida("=" * 72)
    salida("SIMULACIÓN (dry-run) de campaña ya programada: NO se envía nada y NO se guarda nada")
    salida("=" * 72)
    salida(f"Campaña   : {campana['nombre']}   (estado {campana['estado']})")
    salida(f"Plantilla : {campana['plantilla']}")
    salida(f"Oferta    : {campana['oferta']}   (vigencia: {campana['vigencia']})")
    salida(f"Segmento  : {campana.get('segmento') or 'TODOS los clientes con opt_in'}")
    salida(f"Avance    : {stats['ENVIADO'] + stats['NO_ENTREGADO']} enviados | {total_pendiente} pendientes | "
           f"{stats['FALLIDO'] + stats['NO_ENTREGADO']} fallidos | {stats['BLOQUEADO']} bloqueados")

    por_fecha = db.consultar(
        """SELECT fecha_programada AS fecha, COUNT(*) AS n FROM envios
           WHERE "campaña_id" = ? AND estado = 'PENDIENTE'
           GROUP BY fecha_programada ORDER BY fecha_programada""", (cid,))
    atrasados = sum(f["n"] for f in por_fecha if f["fecha"] is None or f["fecha"] < hoy)
    corte = not continuar_corte and scheduler.hay_corte_hoy(db, cid, ahora)
    unicos_hoy = db.contar_unicos_dia(ahora)

    if corte:
        distribucion = scheduler.distribuir_en_dias(total_pendiente, ahora, unicos_hoy, permitir_hoy=False)
        candidatos: list = []
        salida("AVISO: hoy ya salió una parte y la ejecución anterior se cortó. El resto pasará a mañana; "
               "no se recupera el mismo día.")
    elif atrasados:
        distribucion = scheduler.distribuir_en_dias(total_pendiente, ahora, unicos_hoy)
        hoy_planeado = next((n for f, n in distribucion if f == hoy), 0)
        candidatos = db.listar_envios_pendientes(cid, limite=hoy_planeado) if hoy_planeado else []
        salida(f"AVISO: {atrasados} envíos quedaron atrasados de días anteriores; se reprograman "
               f"(no se 'recuperan' de golpe).")
    else:
        distribucion = [(f["fecha"], f["n"]) for f in por_fecha]
        candidatos = db.listar_envios_pendientes(cid, fecha_programada=hoy)

    salida("")
    salida("Plan de envío pendiente:")
    if not distribucion:
        salida("  (no quedan envíos pendientes)")
    for numero, (fecha, cantidad) in enumerate(distribucion, start=1):
        dia = scheduler.DIAS_SEMANA[datetime.strptime(fecha, "%Y-%m-%d").weekday()]
        lotes = "+".join(str(x) for x in scheduler.dividir_en_lotes(cantidad))
        duracion = scheduler.formatear_duracion(scheduler.duracion_estimada_seg(cantidad))
        marca = "   <- HOY" if fecha == hoy and not corte else ""
        salida(f"  {numero}) {dia} {fecha}   {cantidad:>3} mensajes   lotes: {lotes}   "
               f"duración aprox. {duracion}{marca}")

    enviables = 0
    bloqueos: dict[str, int] = {}
    for e in candidatos:
        cliente = {"id": e["cliente_id"], "nombre": e["cliente_nombre"],
                   "opt_in": e["cliente_opt_in"], "estado": e["cliente_estado"]}
        veredicto = guardian.verificar_cliente(cliente, campana, ahora)
        if veredicto.accion == ENVIAR:
            enviables += 1
        else:
            bloqueos[veredicto.codigo] = bloqueos.get(veredicto.codigo, 0) + 1
    if bloqueos:
        salida("El Guardián dejaría fuera hoy a: " + ", ".join(f"{k} x{v}" for k, v in bloqueos.items()))

    cupo = guardian.cupo_restante(ahora)
    enviables = min(enviables, cupo["dia"])
    salida(f"Cupo      : {cupo['dia']} (tope diario) / {cupo['rolling_24h']} (ventana de 24 h). "
           f"Si la ventana de 24 h es menor, el sistema esperará a que se libere cupo.")
    salida(f"Ritmo     : {config.DELAY_MIN_SEG}-{config.DELAY_MAX_SEG} s entre mensajes, pausa de "
           f"{config.PAUSA_MINUTOS} min cada {config.PAUSA_CADA_N}, horario "
           f"{config.HORARIO_INICIO:%H:%M}-{config.HORARIO_FIN:%H:%M} {config.TIMEZONE}")
    if enviables:
        salida("")
        salida("Así verán el mensaje los primeros clientes de hoy (más el flyer como imagen):")
        for e in candidatos[:3]:
            variables = templates.armar_variables(e["cliente_nombre"], campana["oferta"], campana["vigencia"])
            salida(f"  > {templates.renderizar_body(campana['plantilla'], variables)}")
    return enviables

def vista_previa(db: Database, campana: dict, existe: bool, ahora: datetime,
                 continuar_corte: bool = False) -> tuple[int, bool]:
    """Imprime el dry-run. Devuelve (mensajes que saldrían hoy, sin_errores). No escribe en la base."""
    if existe and _tiene_envios(db, campana):
        return vista_pendiente(db, campana, ahora, continuar_corte=continuar_corte), True

    plan = scheduler.construir_plan(db, campana, campana.get("segmento"), ahora)
    if campana.get("flyer_path"):
        ruta = scheduler.resolver_ruta_flyer(campana["flyer_path"])
        if ruta.is_file():
            problema = _error_flyer(ruta)
            if problema:
                plan.errores.append(problema)
    scheduler.imprimir_plan(plan)
    hoy = config.fecha_local_str(ahora)
    primero = plan.dias[0] if plan.dias else None
    hoy_n = primero.cantidad if primero and primero.fecha == hoy else 0
    return hoy_n, not plan.errores

# ----------------------------------------------------------------------------
# Chequeos en Meta antes de pedir la confirmación
# ----------------------------------------------------------------------------

def chequear_numero(client: WhatsAppClient) -> bool:
    """Calidad RED bloquea el envío; YELLOW avisa. Si la consulta falla por algo menor, continúa."""
    try:
        info = client.consultar_numero()
    except ErrorMeta as error:
        if error.info["accion"] == "DETENER_CAMPANA":
            print(f"NO SE PUEDE ENVIAR: {error}")
            return False
        print(f"AVISO: no pude consultar la calidad del número ({error}). Continúo sin ese dato.")
        return True
    calidad = str(info.get("quality_rating", "NA")).upper()
    tier = info.get("messaging_limit_tier", "?")
    print(f"Número    : {info.get('display_phone_number', '?')} | calidad {calidad} | nivel {tier}")
    if calidad == "RED":
        print("NO SE PUEDE ENVIAR: la calidad de tu número es BAJA (RED). Enviar más marketing ahora "
              "pone en riesgo el número. Espera a que se recupere (puedes verlo con: python main.py estado --calidad).")
        return False
    if calidad == "YELLOW":
        print("AVISO: la calidad es MEDIA (YELLOW). Lo prudente es pausar y revisar antes de enviar.")
    limite = dashboard.limite_desde_tier(tier)
    if limite is not None and limite < config.LIMITE_ROLLING_24H:
        print(f"AVISO: tu nivel permite {limite} personas únicas por 24 h, menos que tu tope de "
              f"{config.LIMITE_ROLLING_24H}. Meta te frenará antes.")
    return True

def chequear_plantilla(client: WhatsAppClient, nombre: str) -> bool:
    """La plantilla debe estar APPROVED y ser MARKETING. Avisa si el flyer no se va a mostrar."""
    try:
        aprobada = client.verificar_plantilla_aprobada(nombre)
    except PlantillaNoAprobada as error:
        print(f"NO SE PUEDE ENVIAR: {error}")
        return False
    print(f"Plantilla : {nombre} está APPROVED y es MARKETING en Meta.")
    if aprobada.get("components") and not client.tiene_header_imagen(aprobada):
        print("AVISO: esta plantilla se aprobó SIN imagen; el mensaje saldrá solo con texto, sin el flyer.")
    return True

# ----------------------------------------------------------------------------
# Pausa manual y lanzamiento (compartidos por la consola y la interfaz web)
# ----------------------------------------------------------------------------

PREFIJO_PAUSA = "PAUSA_MANUAL"

def pausada_a_mano(campana: dict) -> bool:
    """True si la detuvo el usuario con `pausa` (no un freno ni una alerta de Meta)."""
    return campana["estado"] == "DETENIDA" and (campana.get("motivo_detencion") or "").startswith(PREFIJO_PAUSA)

def preparar_envio(db: Database, campana: dict, existe: bool) -> int:
    """Respalda, crea y programa la campaña si hace falta. Devuelve su id. Solo tras la confirmación."""
    _respaldar_db()
    if existe:
        campana_id = campana["id"]
        programar = not _tiene_envios(db, campana)
    else:
        campana_id = db.crear_campana(
            campana["nombre"], campana["plantilla"], campana["oferta"], campana["vigencia"],
            flyer_path=campana["flyer_path"], segmento=campana["segmento"])
        programar = True
    if programar:
        plan = scheduler.programar(db, campana_id, campana.get("segmento"))
        print(f"Campaña programada: {plan.creados} envíos en {len(plan.dias)} día(s).")
    if pausada_a_mano(campana):
        db.actualizar_estado_campana(campana_id, "PROGRAMADA")     # una pausa no reinicia el freno
    elif campana["estado"] == "DETENIDA":
        Guardian(db).reiniciar_freno(campana_id, f"Reanudada manualmente. Motivo previo: "
                                                 f"{campana.get('motivo_detencion')}")
        db.actualizar_estado_campana(campana_id, "PROGRAMADA")
    return campana_id


def lanzar_envio(db: Database, client: WhatsAppClient, campana: dict, existe: bool, **opciones_sender):
    """Consola: prepara y envía en este mismo proceso. Llamar SOLO después de la confirmación."""
    import trabajador
    bloqueo = trabajador.Bloqueo(trabajador.ruta_bloqueo())
    if not bloqueo.tomar():
        raise UsoError("Ya hay un envío en curso (desde la página o el servidor). Espera a que termine.")
    try:
        campana_id = preparar_envio(db, campana, existe)
        return SenderAgent(db, client, **opciones_sender).ejecutar(campana_id)
    finally:
        bloqueo.soltar()

# ----------------------------------------------------------------------------
# Comandos
# ----------------------------------------------------------------------------

def cmd_importar(args) -> int:
    try:
        resultado = importer.importar(args.archivo, aplicar=not args.validar_solo)
    except importer.ArchivoInvalido as error:
        print(f"ERROR: {error}")
        return 1
    importer.imprimir_resumen(resultado)
    return 0

def cmd_simular(args) -> int:
    db = Database()
    ahora = config.ahora_utc()
    campana, existe = definir_campana(db, args)
    if existe and campana["estado"] == "DETENIDA":
        print(f"AVISO: esta campaña está DETENIDA ({campana.get('motivo_detencion') or 'sin motivo'}).")
    _, ok = vista_previa(db, campana, existe, ahora)
    print()
    print("Esto fue SOLO una simulación: no se envió nada y no se guardó nada.")
    if ok:
        print("Para enviar de verdad, repite el mismo comando cambiando 'simular' por 'enviar' "
              "(te pedirá confirmación S/N).")
    return 0 if ok else 1

def cmd_enviar(args) -> int:
    config.validar(requiere_api=True)
    ahora = config.ahora_utc()
    if not config.en_horario_permitido(ahora):
        print(f"Fuera del horario de envío ({config.HORARIO_INICIO:%H:%M}-{config.HORARIO_FIN:%H:%M} "
              f"{config.TIMEZONE}); ahora son las {config.ahora_lima():%H:%M}. No se hizo ningún cambio. "
              f"Vuelve a ejecutar dentro del horario.")
        return 1

    db = Database()
    campana, existe = definir_campana(db, args)
    detenida = existe and campana["estado"] == "DETENIDA"
    if detenida:
        print(f"La campaña '{campana['nombre']}' está DETENIDA.")
        print(f"Motivo: {campana.get('motivo_detencion') or 'sin motivo registrado'}")
        if not args.reanudar:
            print("Revisa y corrige el motivo. Cuando esté resuelto, reanúdala con:\n"
                  f"  python main.py enviar --campaña={campana['nombre']} --reanudar")
            return 1
    elif args.reanudar:
        raise UsoError("--reanudar solo se usa con una campaña DETENIDA que ya existe.")

    client = WhatsAppClient()

    # 1) DRY-RUN obligatorio: siempre se muestra antes de preguntar
    hoy_n, ok = vista_previa(db, campana, existe, ahora)
    if not ok:
        return 1

    # 2) Chequeos en Meta (nada se escribe todavía)
    print()
    if not chequear_numero(client):
        return 1
    if not chequear_plantilla(client, campana["plantilla"]):
        return 1

    # 3) Confirmación manual
    print("\n" + "=" * 72)
    print("CONFIRMACIÓN MANUAL")
    print("=" * 72)
    if detenida and not pausada_a_mano(campana):
        if not confirmar_palabra("REANUDAR", "Escribe REANUDAR si ya revisaste y corregiste el motivo de la detención"):
            print("Cancelado. No se envió nada y no se guardó nada.")
            return 0
    if hoy_n:
        print("Recuerda: mantén la PC encendida y sin suspenderse mientras dure el envío. "
              "Con Ctrl+C se corta de forma segura y lo pendiente pasa a mañana.")
        pregunta = f"¿Enviar AHORA la campaña '{campana['nombre']}'? Hoy saldrán hasta {hoy_n} mensajes"
    else:
        pregunta = (f"Hoy no hay mensajes para enviar de '{campana['nombre']}' (solo se programa o reprograma). "
                    f"¿Continuar?")
    if not confirmar(pregunta):
        print("Cancelado. No se envió nada y no se guardó nada.")
        return 0
    # 4) Recién ahora se escribe en la base y se envía
    _silenciar_consola()
    resultado = lanzar_envio(db, client, campana, existe)
    print()
    imprimir_resultado(resultado)
    # Bloque 6: resumen amistoso al final del día
    campana_final = db.obtener_campana(resultado.campana_id)
    progreso.imprimir_resumen_dia(db, campana_final, config.ahora_utc())
    return 3 if resultado.campana_detenida else 0

def cmd_pausa(args) -> int:
    """Bloque 7 - Pausa hoy sin detener toda la campaña."""
    db = Database()
    nombre = (args.campana or "").strip()
    if not nombre:
        print("Indica la campaña: py main.py pausa --campaña=oferta_gusanito_cuentos")
        return 2
    campana = db.obtener_ultima_campana_por_nombre(nombre)
    if campana is None:
        print(f"No existe la campaña {nombre!r}.")
        return 1
    if campana["estado"] in ("COMPLETADA", "DETENIDA"):
        print(f"La campaña ya está {campana['estado']}, no se puede pausar.")
        return 1
    db.actualizar_estado_campana(campana["id"], "DETENIDA", f"{PREFIJO_PAUSA}: pausada por el usuario, hoy no sale nada más.")
    print(f"Campaña '{nombre}' pausada. Hoy ya no saldrá nada más.")
    print(f"Para seguir mañana: py main.py mañana --campaña={nombre}")
    print(f"O para seguir hoy mismo: py main.py enviar --campaña={nombre} --reanudar")
    return 0


def cmd_manana(args) -> int:
    """Atajo amistoso: te dice dónde quedaste ayer y continúa hoy con S/N."""
    config.validar(requiere_api=True)
    ahora = config.ahora_utc()
    if not config.en_horario_permitido(ahora):
        print(f"Fuera de horario ({config.HORARIO_INICIO:%H:%M}-{config.HORARIO_FIN:%H:%M} {config.TIMEZONE}). Vuelve dentro del horario.")
        return 1
    db = Database()
    nombre = (args.campana or "").strip()
    if not nombre:
        print("Indica la campaña: py main.py mañana --campaña=oferta_gusanito_cuentos")
        return 2
    campana = db.obtener_ultima_campana_por_nombre(nombre)
    if campana is None:
        print(f"No existe la campaña {nombre!r}. Revisa el nombre.")
        return 1
    est = db.estadisticas_campana(campana["id"])
    pendientes = est["PENDIENTE"]
    enviados_total = est["ENVIADO"] + est["NO_ENTREGADO"]
    print(f"Ayer dejaste {pendientes} pendientes. Llevas {enviados_total} de {est['total']} enviados.")
    print(f"Hoy salen hasta {min(pendientes, config.MAX_POR_DIA)} mensajes.")
    args.campana = nombre
    args.segmento = None
    args.flyer = None
    args.plantilla = None
    args.oferta = None
    args.vigencia = None
    args.reanudar = pausada_a_mano(campana)      # un freno de emergencia sí exige `enviar --reanudar`
    return cmd_enviar(args)

def cmd_estado(args) -> int:
    db = Database()
    campana = dashboard.seleccionar_campana(db, nombre=args.campana)
    if args.campana and campana is None:
        print(f"No existe la campaña {args.campana!r}.")
        return 1
    dashboard.imprimir_reporte(dashboard.generar_reporte(db, campana))
    return dashboard.imprimir_calidad() if args.calidad else 0

def cmd_baja(args) -> int:
    """Baja manual, para quien la pidió por otro medio o cuando Meta no envió su teléfono."""
    db = Database()
    if not args.telefono:
        pendientes = db.bajas_sin_telefono()
        if not pendientes:
            print("No hay bajas sin teléfono por resolver.")
        else:
            print("Pidieron la baja, pero Meta no envió su teléfono (hora de Lima):")
            for p in pendientes:
                print(f"  - {config.desde_iso(p['fecha_baja']).astimezone(config.TZ):%d/%m/%Y %H:%M}")
            print("Busca en el WhatsApp del negocio quién escribió a esa hora.")
            print("Se quitan solas de esta lista cuando Meta informa su número.")
        print("Para dar de baja: py main.py baja 987654321")
        return 0
    try:
        telefono = importer.normalizar_telefono(" ".join(args.telefono))
    except importer.TelefonoInvalido as error:
        raise UsoError(f"Teléfono no válido: {error}")
    cliente = db.obtener_cliente_por_telefono(telefono)
    if cliente and cliente["estado"] == "BAJA":
        print(f"{telefono} ya estaba de baja.")
        return 0
    print(f"{telefono} - {cliente['nombre'] if cliente else 'no está en tu lista; quedará bloqueado por si lo importas'}")
    print("No recibirá más campañas, y volver a importarlo no lo reactiva.")
    if not confirmar("¿Dar de baja?"):
        print("Cancelado. No se cambió nada.")
        return 1
    resultado = db.marcar_opt_out(telefono, "MANUAL")
    print(f"Baja registrada. Envíos pendientes bloqueados: {resultado['envios_bloqueados']}")
    return 0


def cmd_usuario(args) -> int:
    """Cuentas de la página. La contraseña se escribe sin que se vea y nunca queda en el historial."""
    import getpass
    import usuarios
    db = Database()
    if not args.nombre:
        for u in usuarios.listar(db):
            print(f"  {u['usuario']}   último acceso: {u['ultimo_acceso'] or 'nunca'}")
        print("Para crear uno o cambiar su contraseña: py main.py usuario NOMBRE")
        return 0
    if not _interactivo():
        raise UsoError("Este comando pide la contraseña y necesita una terminal.")
    clave = getpass.getpass(f"Contraseña para {args.nombre} (mínimo {usuarios.MIN_LARGO} caracteres): ")
    if clave != getpass.getpass("Repítela: "):
        raise UsoError("Las contraseñas no coinciden. No se cambió nada.")
    try:
        resultado = usuarios.guardar(db, args.nombre, clave)
    except usuarios.ClaveInvalida as error:
        raise UsoError(str(error))
    print(f"Usuario {args.nombre}: {'creado' if resultado == 'CREADO' else 'contraseña cambiada'}.")
    return 0


def cmd_plantillas(args) -> int:
    return templates.main(args.resto)

def cmd_webhook(args) -> int:
    import webhook_server          # se importa aquí para no exigir Flask en los demás comandos
    return webhook_server.main(args.resto)

COMANDOS = {
    "importar": cmd_importar, "simular": cmd_simular, "enviar": cmd_enviar,
    "estado": cmd_estado, "plantillas": cmd_plantillas, "webhook": cmd_webhook,
        "mañana": cmd_manana, "pausa": cmd_pausa, "baja": cmd_baja,
        "usuario": cmd_usuario,
}

def construir_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="main.py", description="Gusanito Lector - envío por WhatsApp Cloud API oficial")
    sub = parser.add_subparsers(dest="comando", required=True)

    p = sub.add_parser("importar", help="Importa clientes.csv o .xlsx")
    p.add_argument("archivo", nargs="?", default=str(config.BASE_DIR / "clientes.csv"))
    p.add_argument("--validar-solo", action="store_true", help="Revisa el archivo sin guardar nada")

    for nombre, ayuda in (("simular", "Dry-run: muestra qué se enviaría, sin enviar ni guardar nada"),
                          ("enviar", "Envía (siempre pide confirmación S/N)")):
        p = sub.add_parser(nombre, help=ayuda)
        p.add_argument("--campaña", "--campana", dest="campana", help="Nombre de la campaña")
        p.add_argument("--segmento", help="padres_compraron, clientes_nuevos, profesores, oferta_flyer "
                                          "(varios separados por coma)")
        p.add_argument("--flyer", help="Imagen JPG/PNG en flyers/")
        p.add_argument("--plantilla", help="Solo si no se deduce del nombre de la campaña")
        p.add_argument("--oferta", help="Texto de la oferta, ej. '2x1 en cuentos infantiles'")
        p.add_argument("--vigencia", help="Ej. 'el domingo 29 de noviembre'")
        if nombre == "simular":
            p.add_argument("--dry-run", action="store_true",
                           help="(opcional) simular siempre es un dry-run")
        else:
            p.add_argument("--reanudar", action="store_true",
                           help="Reanuda una campaña DETENIDA tras revisar el motivo")

    p = sub.add_parser("estado", help="Reporte: enviados, pendientes, fallidos, tasa de entrega...")
    p.add_argument("--campaña", "--campana", dest="campana", help="Nombre de la campaña")
    p.add_argument("--calidad", action="store_true", help="Consulta calidad y nivel del número en Meta")

    p = sub.add_parser("mañana", help="Continúa la campaña: te dice dónde quedaste y sigue hoy")
    p.add_argument("--campaña", "--campana", dest="campana", help="Nombre de la campaña")
    p.add_argument("--segmento", default=None)
    p.add_argument("--flyer", default=None)
    p.add_argument("--plantilla", default=None)
    p.add_argument("--oferta", default=None)
    p.add_argument("--vigencia", default=None)
    p.add_argument("--reanudar", action="store_true")

    p = sub.add_parser("pausa", help="Pausa hoy sin detener toda la campaña")
    p.add_argument("--campaña", "--campana", dest="campana", help="Nombre de la campaña")

    p = sub.add_parser("baja", help="Da de baja un número a mano; sin número, lista las bajas sin teléfono")
    p.add_argument("telefono", nargs="*", help="Celular, ej. 987654321")

    p = sub.add_parser("usuario", help="Crea un usuario de la página o cambia su contraseña; sin nombre, los lista")
    p.add_argument("nombre", nargs="?")

    sub.add_parser("plantillas", add_help=False,
                   help="Plantillas: --estado | --mostrar | --json | --crear --flyer ruta")
    sub.add_parser("webhook", add_help=False, help="Arranca el servidor de webhooks (--puerto N)")
    return parser

def main(argv: Optional[list] = None) -> int:
    _preparar_consola()
    config.configurar_logging()
    parser = construir_parser()
    args, extras = parser.parse_known_args(argv)
    if args.comando in ("plantillas", "webhook"):
        args.resto = extras
    elif extras:
        parser.error("argumentos no reconocidos: " + " ".join(extras))
    try:
        return COMANDOS[args.comando](args)
    except UsoError as error:
        print(f"ERROR: {error}")
        return 2
    except config.ConfigError as error:
        print(f"ERROR de configuración: {error}")
        return 1
    except (scheduler.PlanError, importer.ArchivoInvalido, templates.PlantillaError) as error:
        print(f"ERROR: {error}")
        return 1
    except PlantillaNoAprobada as error:
        print(f"NO SE PUEDE ENVIAR: {error}")
        return 1
    except ErrorMeta as error:
        print(f"ERROR de Meta: {error}  ->  acción sugerida: {error.info['accion']}")
        return 1
    except KeyboardInterrupt:
        print("\nInterrumpido por el usuario.")
        return 130

if __name__ == "__main__":
    sys.exit(main())