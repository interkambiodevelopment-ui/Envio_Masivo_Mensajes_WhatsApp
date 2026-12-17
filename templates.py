# -*- coding: utf-8 -*-
"""
templates.py - Las 3 plantillas MARKETING de Gusanito Lector.

Cada plantilla lleva: HEADER imagen (el flyer) + BODY con 3 variables + FOOTER + 2 botones.
  {{1}} = nombre del padre/madre   {{2}} = oferta   {{3}} = fecha de vigencia

IMPORTANTE: Meta puede tardar HASTA 24 HORAS en aprobar cada plantilla. No se puede enviar
hasta que el estado sea APPROVED (el comando `python templates.py --estado` lo consulta).

Uso:
    python templates.py --mostrar                       # ver textos y vista previa
    python templates.py --json                          # JSON exacto que se envía a Meta
    python templates.py --crear --flyer flyers/x.jpg    # crear las 3 plantillas en tu WABA
    python templates.py --estado                        # ver si ya están APPROVED
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import unicodedata
from dataclasses import dataclass
from typing import Optional

import config
from whatsapp_client import ErrorMeta, WhatsAppClient

log = logging.getLogger("templates")

FOOTER_TEXTO = "Responde STOP si no quieres recibir ofertas"
BOTONES = ("Ver oferta", "No recibir más")
_PAYLOAD_DE_BOTON = {"Ver oferta": "PAYLOAD_VER_OFERTA", "No recibir más": "PAYLOAD_NO_RECIBIR"}
NOMBRE_FALLBACK = "👋"           # Meta no acepta el nombre vacío: sin nombre el saludo queda «Hola 👋»

MAX_BODY = 1024
MAX_FOOTER = 60
MAX_BOTON = 25
MAX_VARIABLE = 120


class PlantillaError(Exception):
    """Plantilla mal definida o variable inválida."""


@dataclass(frozen=True)
class PlantillaDef:
    nombre: str
    body: str
    ejemplo: tuple                 # valores de ejemplo para {{1}}, {{2}}, {{3}} (Meta los exige)
    descripcion: str
    aplica_regla_7_dias: bool      # False => puede salir aunque la oferta se envió hace < 7 días
    max_envios_por_campana: int = 1
    botones: tuple = BOTONES       # botones de respuesta rápida, en el orden aprobado por Meta
    imagen: bool = True            # lleva el flyer arriba (HEADER de imagen)
    titulo: str = ""               # nombre para mostrar (las creadas desde la página)
    enlace: tuple = ()             # botón que abre una página: (texto, https://...). Va antes de los otros


PLANTILLAS: dict[str, PlantillaDef] = {
    "plantilla_oferta_gusanito": PlantillaDef(
        nombre="plantilla_oferta_gusanito",
        body=("Hola {{1}} 🐛📚 ¡Gusanito Lector tiene {{2}}! Válido hasta {{3}}. "
              "Mira el flyer 👆 ¿Te separo algún librito?"),
        ejemplo=("María", "2x1 en cuentos infantiles", "el domingo 29 de noviembre"),
        descripcion="Oferta principal con flyer.",
        aplica_regla_7_dias=True,
    ),
    "plantilla_nuevo_ingreso": PlantillaDef(
        nombre="plantilla_nuevo_ingreso",
        body=("Hola {{1}} 🐛 ¡Llegaron nuevos cuentos a Gusanito Lector! {{2}} hasta {{3}}. "
              "Revisa el flyer 👆"),
        ejemplo=("Carlos", "Nuevos títulos desde S/ 15", "el viernes 4 de diciembre"),
        descripcion="Aviso de nuevo ingreso de cuentos.",
        aplica_regla_7_dias=True,
    ),
    "plantilla_recordatorio_oferta": PlantillaDef(
        nombre="plantilla_recordatorio_oferta",
        body=("Hola {{1}} 🐛 Te recordamos que {{2}} termina {{3}}. "
              "¡No te quedes sin tu cuento!"),
        ejemplo=("Lucía", "el 15% de descuento en libros de lectura", "este domingo 29 de noviembre"),
        descripcion="Recordatorio de una oferta ya enviada (1 sola vez por cliente y campaña).",
        aplica_regla_7_dias=False,
        imagen=False,                  # así se aprobó en Meta: solo texto
    ),
    "plantilla_oferta_gusanito_v2": PlantillaDef(
        nombre="plantilla_oferta_gusanito_v2",
        body=("Hola {{1}} 🐛📚 ¡Gusanito Lector tiene {{2}}! Válido hasta {{3}}. "
              "Mira el flyer 👆 ¿Te separo algún librito?"),
        ejemplo=("María", "2x1 en cuentos infantiles", "el domingo 29 de noviembre"),
        descripcion="Oferta principal con flyer y botón para darse de baja.",
        aplica_regla_7_dias=True,
        botones=("No recibir más",),
    ),
}


# ----------------------------------------------------------------------------
# Plantillas creadas desde la página (sección Mensajes)
# ----------------------------------------------------------------------------

DATOS = (("[nombre]", "{{1}}"), ("[oferta]", "{{2}}"), ("[fecha]", "{{3}}"))
EJEMPLO_PROPIAS = ("María", "2x1 en cuentos infantiles", "el domingo 29 de noviembre")


def registrar_propia(nombre: str, titulo: str, body: str, imagen: bool, enlace: tuple = (),
                     con_baja: bool = True) -> PlantillaDef:
    """La deja disponible para todo el programa (envío, guardián, webhook)."""
    import whatsapp_client
    d = PlantillaDef(nombre=nombre, body=body, ejemplo=EJEMPLO_PROPIAS, descripcion=titulo,
                     aplica_regla_7_dias=True, botones=("No recibir más",) if con_baja else (), imagen=imagen,
                     titulo=titulo, enlace=tuple(enlace or ()))
    PLANTILLAS[nombre] = d
    config.PLANTILLAS_PERMITIDAS.add(nombre)
    whatsapp_client._VARIABLES_POR_PLANTILLA[nombre] = 3
    return d


MAX_URL = 2000


def validar_enlace(texto: str, url: str) -> tuple:
    """Botón con enlace opcional. () si no se usa; (texto, url) limpio; PlantillaError si está mal."""
    texto, url = " ".join((texto or "").split()), (url or "").strip()
    if not texto and not url:
        return ()
    if not texto:
        raise PlantillaError("Escribe el texto del botón con enlace, por ejemplo «Participar en el sorteo».")
    if not url:
        raise PlantillaError("Escribe la dirección del botón con enlace, por ejemplo https://gusanitolector.pe/sorteo/")
    if len(texto) > MAX_BOTON:
        raise PlantillaError(f"El texto del botón tiene {len(texto)} letras; WhatsApp permite hasta {MAX_BOTON}.")
    if not re.fullmatch(r"https://[^\s/$.?#][^\s]*\.[^\s]+", url) or "{{" in url or len(url) > MAX_URL:
        raise PlantillaError("La dirección del botón debe empezar con https:// y no tener espacios, "
                             "por ejemplo https://gusanitolector.pe/sorteo/")
    if texto.lower() == "no recibir más":
        raise PlantillaError("Ese texto ya lo usa el botón para darse de baja. Elige otro.")
    return (texto, url)


def texto_a_body(texto: str) -> str:
    """'Hola [nombre], ...' -> 'Hola {{1}}, ...'. Lanza PlantillaError con un motivo entendible."""
    texto = re.sub(r"\n{3,}", "\n\n", texto.replace("\r\n", "\n").strip())
    if "{{" in texto or "}}" in texto:
        raise PlantillaError("No uses llaves {{ }}. Para los datos usa [nombre], [oferta] y [fecha].")
    minus = texto.lower()
    posiciones = []
    for dato, _ in DATOS:
        veces = minus.count(dato)
        if veces != 1:
            raise PlantillaError(f"El texto debe tener {dato} exactamente una vez (tiene {veces}).")
        posiciones.append(minus.index(dato))
    if posiciones != sorted(posiciones):
        raise PlantillaError("Los datos deben ir en este orden: primero [nombre], luego [oferta] y al final [fecha].")
    body = texto
    for dato, variable in DATOS:
        body = re.sub(re.escape(dato), variable, body, flags=re.IGNORECASE)
    libre = re.sub(r"\{\{\d\}\}", "", body)
    if len(libre.split()) < 8:
        raise PlantillaError("El texto es muy corto: Meta rechaza mensajes con casi puros datos. "
                             "Escribe al menos una frase completa además de [nombre], [oferta] y [fecha].")
    return body


def nombre_para_meta(titulo: str, ocupados) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", unicodedata.normalize("NFKD", titulo.lower())
                  .encode("ascii", "ignore").decode()).strip("_")[:40] or "mensaje"
    nombre, n = f"gusanito_{base}", 1
    while nombre in ocupados:
        n += 1
        nombre = f"gusanito_{base}_{n}"
    return nombre


def obtener_definicion(nombre: str) -> PlantillaDef:
    try:
        return PLANTILLAS[nombre]
    except KeyError:
        raise PlantillaError(
            f"Plantilla desconocida: {nombre!r}. Disponibles: {', '.join(PLANTILLAS)}")


def payloads_botones(nombre: Optional[str] = None) -> list[str]:
    """En el orden de los botones de la plantilla. El cliente solo los envía si la plantilla
    aprobada tiene esa misma cantidad de botones."""
    botones = PLANTILLAS[nombre].botones if nombre in PLANTILLAS else BOTONES
    return [getattr(config, _PAYLOAD_DE_BOTON[b]) for b in botones]


# ----------------------------------------------------------------------------
# Validación local (para no gastar un intento de aprobación con una plantilla mal armada)
# ----------------------------------------------------------------------------


def _variables_en(texto: str) -> list[int]:
    return [int(n) for n in re.findall(r"\{\{(\d+)\}\}", texto)]


def validar_definicion(d: PlantillaDef) -> list[str]:
    errores: list[str] = []
    if not re.fullmatch(r"[a-z0-9_]{1,512}", d.nombre):
        errores.append("El nombre solo admite minúsculas, números y guion bajo.")

    numeros = _variables_en(d.body)
    unicas = sorted(set(numeros))
    if unicas != list(range(1, len(unicas) + 1)):
        errores.append(f"Las variables deben ser consecutivas desde {{{{1}}}} (halladas: {unicas}).")
    if len(d.ejemplo) != len(unicas):
        errores.append(f"Hay {len(unicas)} variables pero {len(d.ejemplo)} ejemplos.")

    cuerpo = d.body.strip()
    if cuerpo.startswith("{{") or cuerpo.endswith("}}"):
        errores.append("Meta rechaza mensajes que empiezan o terminan con un dato: agrega texto antes del "
                       "primero y después del último.")
    if "}}{{" in d.body:
        errores.append("Meta rechaza variables pegadas sin texto entre ellas.")
    if len(d.body) > MAX_BODY:
        errores.append(f"El texto supera {MAX_BODY} caracteres.")
    if len(FOOTER_TEXTO) > MAX_FOOTER:
        errores.append(f"El footer supera {MAX_FOOTER} caracteres.")
    if d.enlace:
        try:
            validar_enlace(*d.enlace)
        except PlantillaError as e:
            errores.append(str(e))
    for boton in d.botones:
        if boton not in _PAYLOAD_DE_BOTON:
            errores.append(f"El botón {boton!r} no tiene payload conocido.")
        if len(boton) > MAX_BOTON:
            errores.append(f"El botón {boton!r} supera {MAX_BOTON} caracteres.")
    return errores


def validar_todas() -> dict[str, list[str]]:
    return {n: errs for n, d in PLANTILLAS.items() if (errs := validar_definicion(d))}


# ----------------------------------------------------------------------------
# JSON exacto para POST https://graph.facebook.com/{version}/{WABA_ID}/message_templates
# ----------------------------------------------------------------------------


def body_a_texto(body: str) -> str:
    """'Hola {{1}}, ...' -> 'Hola [nombre], ...' (para editar un mensaje ya creado)."""
    for dato, variable in DATOS:
        body = body.replace(variable, dato)
    return body


def construir_componentes(nombre: str, header_handle: str = "") -> list:
    return construir_payload(nombre, header_handle)["components"]


def construir_payload(nombre: str, header_handle: str, idioma: Optional[str] = None) -> dict:
    """
    `header_handle` es el handle de EJEMPLO de la imagen (Resumable Upload API), no el media_id
    de envío. Lo obtiene WhatsAppClient.obtener_handle_ejemplo().
    """
    d = obtener_definicion(nombre)
    cabecera = [{"type": "HEADER", "format": "IMAGE", "example": {"header_handle": [header_handle]}}] \
        if d.imagen else []
    botones = ([{"type": "URL", "text": d.enlace[0], "url": d.enlace[1]}] if d.enlace else []) \
        + [{"type": "QUICK_REPLY", "text": texto} for texto in d.botones]
    return {
        "name": d.nombre,
        "language": idioma or config.IDIOMA_PLANTILLA,
        "category": "MARKETING",
        "components": [
            *cabecera,
            {"type": "BODY", "text": d.body,
             "example": {"body_text": [list(d.ejemplo)]}},
            {"type": "FOOTER", "text": FOOTER_TEXTO},      # siempre: «Responde STOP…» también da de baja
            *([{"type": "BUTTONS", "buttons": botones}] if botones else []),
        ],
    }


def json_exacto(nombre: str, header_handle: str = "<HEADER_HANDLE_DE_EJEMPLO>") -> str:
    return json.dumps(construir_payload(nombre, header_handle), ensure_ascii=False, indent=2)


# ----------------------------------------------------------------------------
# Variables de cada mensaje
# ----------------------------------------------------------------------------

_TITULOS = {"prof", "profe", "profesor", "profesora", "sra", "sr", "srta", "mama", "papa",
            "miss", "teacher", "lic", "dra", "dr", "senora", "senor", "senorita"}
_CONECTORES = {"de", "del", "la", "las", "los", "el", "y"}
# Palabras de relleno que se agregan junto al nombre («Zumina Cliente», «Cliente Zoé»): se quitan y se usa el resto.
# Si no queda nada («Cliente», «CLIENTE 2»), se saluda como sin nombre («Hola 👋», no «Hola Cliente»).
PALABRAS_DE_RELLENO = {"cliente", "clientes", "client", "contacto", "usuario", "usuaria", "sin", "nombre",
                       "desconocido", "desconocida", "whatsapp", "wsp", "numero", "celular", "nn", "xx", "xxx", "online", ""}
# Palabras que indican que no es una persona («Librería El Sol», «Familia Pérez»): se saluda como sin nombre.
NO_SON_NOMBRES = {"tienda", "empresa", "negocio", "libreria", "importaciones", "industrias", "sac", "eirl",
                  "srl", "ventas", "pedido", "pedidos", "mayorista", "familia"}


def _clave(token: str) -> str:
    return _sin_tildes(token).lower().strip(".,:;-")


def quitar_relleno(tokens: list) -> list:
    """Quita «cliente», «contacto», etc. de la lista de palabras del nombre."""
    return [t for t in tokens if _clave(t) not in PALABRAS_DE_RELLENO]


def _sin_tildes(texto: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", texto) if unicodedata.category(c) != "Mn")


def nombre_para_saludo(nombre: Optional[str]) -> str:
    """
    'MARÍA DEL CARMEN López' -> 'María' | 'Prof. juan' -> 'Juan' | 'Zumina Cliente' -> 'Zumina'
    | '', 'Cliente' o 'Cliente online' -> '👋'.
    Quita títulos, palabras de relleno, emojis y números; toma solo el primer nombre.
    """
    if not nombre:
        return NOMBRE_FALLBACK
    tokens = [t for t in re.split(r"\s+", nombre.strip()) if t]
    if any(_clave(t) in NO_SON_NOMBRES for t in tokens):
        return NOMBRE_FALLBACK
    tokens = quitar_relleno(tokens)
    if not tokens:
        return NOMBRE_FALLBACK
    while tokens and _sin_tildes(tokens[0]).lower().strip(".,:") in _TITULOS:
        tokens.pop(0)
    if not tokens:
        return NOMBRE_FALLBACK
    primero = re.sub(r"[^A-Za-zÁÉÍÓÚÜÑáéíóúüñ'\-]", "", tokens[0])
    if len(primero) < 2 or _sin_tildes(primero).lower() in _CONECTORES:
        return NOMBRE_FALLBACK
    return primero[:30].capitalize()


def limpiar_variable(valor: str, campo: str) -> str:
    texto = re.sub(r"[\r\n\t]+", " ", str(valor or ""))
    texto = re.sub(r" {2,}", " ", texto).strip()
    if not texto:
        raise PlantillaError(f"La variable '{campo}' está vacía.")
    if len(texto) > MAX_VARIABLE:
        raise PlantillaError(f"La variable '{campo}' supera {MAX_VARIABLE} caracteres ({len(texto)}).")
    if "{{" in texto or "}}" in texto:
        raise PlantillaError(f"La variable '{campo}' no puede contener llaves dobles.")
    return texto


def armar_variables(nombre_cliente: Optional[str], oferta: str, vigencia: str) -> list[str]:
    """[{{1}}, {{2}}, {{3}}] listos para enviar_plantilla_marketing()."""
    return [
        nombre_para_saludo(nombre_cliente),
        limpiar_variable(oferta, "oferta"),
        limpiar_variable(vigencia, "vigencia"),
    ]


def renderizar_body(nombre_plantilla: str, variables: list[str]) -> str:
    """Texto final tal como lo verá el cliente (lo usa el dry-run)."""
    d = obtener_definicion(nombre_plantilla)
    cantidad = len(set(_variables_en(d.body)))
    if len(variables) != cantidad:
        raise PlantillaError(
            f"{nombre_plantilla} necesita {cantidad} variables y recibió {len(variables)}.")
    texto = d.body
    for i, valor in enumerate(variables, start=1):
        texto = texto.replace(f"{{{{{i}}}}}", valor)
    return texto


# ----------------------------------------------------------------------------
# Creación y estado en Meta
# ----------------------------------------------------------------------------


def crear_plantillas(cliente: WhatsAppClient, flyer_path, nombres: Optional[list] = None) -> list[dict]:
    """
    Crea las plantillas en tu WABA (quedan en PENDING hasta que Meta las apruebe, hasta 24 h).
    Si una ya existe en el idioma configurado, no la vuelve a crear.
    """
    nombres = list(nombres or PLANTILLAS)
    for n in nombres:
        obtener_definicion(n)
    problemas = {n: e for n, e in validar_todas().items() if n in nombres}
    if problemas:
        raise PlantillaError("Plantillas con errores: " + json.dumps(problemas, ensure_ascii=False))

    imagenes = any(PLANTILLAS[n].imagen for n in nombres)
    handle = cliente.obtener_handle_ejemplo(flyer_path) if imagenes else ""
    resultados: list[dict] = []
    for n in nombres:
        try:
            existente = cliente.obtener_plantilla(n)
            if existente and existente.get("language") == config.IDIOMA_PLANTILLA:
                resultados.append({"plantilla": n, "accion": "YA_EXISTE",
                                   "estado": existente.get("status"),
                                   "categoria": existente.get("category")})
                continue
            resp = cliente.crear_plantilla(construir_payload(n, handle))
            categoria = resp.get("category")
            resultados.append({"plantilla": n, "accion": "CREADA", "id": resp.get("id"),
                               "estado": resp.get("status", "PENDING"), "categoria": categoria})
            if categoria and categoria != "MARKETING":
                log.warning("Meta recategorizó %s como %s; no podrá usarse hasta que sea MARKETING.",
                            n, categoria)
        except ErrorMeta as error:
            resultados.append({"plantilla": n, "accion": "ERROR", "estado": str(error.codigo),
                               "detalle": str(error)})
    return resultados


def estado_plantillas(cliente: WhatsAppClient) -> list[dict]:
    salida: list[dict] = []
    for n in PLANTILLAS:
        try:
            t = cliente.obtener_plantilla(n)
        except ErrorMeta as error:
            salida.append({"plantilla": n, "estado": "ERROR_CONSULTA", "detalle": str(error)})
            continue
        if t is None:
            salida.append({"plantilla": n, "estado": "NO_EXISTE", "categoria": "-", "idioma": "-"})
        else:
            salida.append({"plantilla": n, "estado": t.get("status"), "categoria": t.get("category"), "id": t.get("id"),
                           "idioma": t.get("language"),
                           "motivo_rechazo": t.get("rejected_reason", "")})
    return salida


def imprimir_estado(filas: list[dict]) -> None:
    for f in filas:
        marca = "✔ lista para enviar" if (f["estado"] == "APPROVED" and f.get("categoria") == "MARKETING") else ""
        extra = f" | {f['motivo_rechazo']}" if f.get("motivo_rechazo") not in (None, "", "NONE") else ""
        print(f"  {f['plantilla']:32} {str(f['estado']):12} {str(f.get('categoria', '')):10} "
              f"{str(f.get('idioma', '')):6} {marca}{extra}")
    if any(f["estado"] == "PENDING" for f in filas):
        print("\n  Hay plantillas en PENDING: Meta puede tardar hasta 24 horas. No envíes todavía.")


def mostrar_plantillas() -> None:
    for d in PLANTILLAS.values():
        print("=" * 78)
        print(f"{d.nombre}  ({d.descripcion})")
        print(f"  Regla de 7 días : {'SÍ aplica' if d.aplica_regla_7_dias else 'NO aplica (máx. 1 vez por cliente y campaña)'}")
        print(f"  HEADER          : IMAGEN (tu flyer)")
        print(f"  BODY            : {d.body}")
        print(f"  FOOTER          : {FOOTER_TEXTO}")
        print(f"  BOTONES         : {' | '.join(d.botones)}")
        print(f"  Vista previa    : {renderizar_body(d.nombre, list(d.ejemplo))}")
    errores = validar_todas()
    print("=" * 78)
    print("Validación local:", "OK, las 3 plantillas cumplen las reglas de Meta." if not errores else errores)


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Plantillas MARKETING de Gusanito Lector")
    grupo = parser.add_mutually_exclusive_group()
    grupo.add_argument("--mostrar", action="store_true", help="Ver textos y vista previa (por defecto)")
    grupo.add_argument("--json", nargs="?", const="todas", metavar="NOMBRE",
                       help="Imprime el JSON exacto del POST a /message_templates")
    grupo.add_argument("--crear", action="store_true", help="Crea las plantillas en tu WABA")
    grupo.add_argument("--estado", action="store_true", help="Consulta si ya están APPROVED")
    parser.add_argument("--flyer", help="Imagen de ejemplo para el header (obligatoria con --crear)")
    parser.add_argument("--solo", help="Crear/mostrar solo esta plantilla")
    args = parser.parse_args(argv)

    config.configurar_logging()
    try:
        if args.json:
            nombres = list(PLANTILLAS) if args.json == "todas" else [args.json]
            for n in nombres:
                print(f"\n# POST {config.GRAPH_BASE_URL}/{config.WABA_ID or '{WABA_ID}'}/message_templates")
                print(json_exacto(n))
            print("\nNota: la aprobación de Meta puede tardar hasta 24 horas.")
            return 0
        if args.crear:
            if not args.flyer:
                print("Con --crear debes indicar --flyer flyers/tu_imagen.jpg")
                return 2
            config.validar(requiere_api=True, requiere_app_id=True)
            cliente = WhatsAppClient()
            resultados = crear_plantillas(cliente, args.flyer, [args.solo] if args.solo else None)
            for r in resultados:
                print(f"  {r['plantilla']:32} {r['accion']:10} {r.get('estado', '')} {r.get('detalle', '')}")
            print("\nMeta puede tardar HASTA 24 HORAS en aprobarlas. Revisa con: python templates.py --estado")
            return 0 if all(r["accion"] != "ERROR" for r in resultados) else 1
        if args.estado:
            config.validar(requiere_api=True)
            imprimir_estado(estado_plantillas(WhatsAppClient()))
            return 0
        mostrar_plantillas()
        return 0
    except (config.ConfigError, PlantillaError, ErrorMeta) as error:
        print(f"ERROR: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())