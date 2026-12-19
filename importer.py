# -*- coding: utf-8 -*-
"""
importer.py - Importa la lista de clientes de Gusanito Lector (CSV o Excel .xlsx).

Columnas (el orden no importa; se aceptan sinónimos como celular, whatsapp, acepta...):
    nombre, telefono, opt_in, fecha_optin (opcional), segmento (opcional; desde la página se ignora:
    manda la lista que se elige al subir el archivo)

Qué hace:
  - Normaliza teléfonos peruanos a +51XXXXXXXXX (acepta 987654321, 51987654321, +51 987 654 321,
    0051..., y números que Excel dañó como 987654321.0).
  - Elimina duplicados dentro del archivo (fusiona segmentos; ante duda en opt_in, gana FALSE).
  - opt_in: solo TRUE/SI/1 cuentan como consentimiento. Vacío = sin consentimiento (se guarda pero
    nunca recibe mensajes). Un valor ilegible rechaza la fila.
  - Un cliente que ya pidió BAJA NO se reactiva aunque el CSV diga TRUE.
  - Todo lo rechazado o fusionado queda en datos/importacion_AAAAMMDD_HHMMSS.csv

Uso:
    python importer.py clientes.csv                 # importa
    python importer.py clientes.csv --validar-solo  # revisa sin tocar la base de datos
"""
from __future__ import annotations

import argparse
import csv
import io
import logging
import re
import sys
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional

import config
from database import SEGMENTOS_VALIDOS, Database

log = logging.getLogger("importer")


class ArchivoInvalido(Exception):
    """El archivo no se puede leer o le faltan columnas obligatorias."""


class TelefonoInvalido(ValueError):
    def __init__(self, motivo: str, detalle: str = ""):
        self.motivo = motivo
        self.detalle = detalle
        super().__init__(f"{motivo}: {detalle}" if detalle else motivo)


MOTIVOS_TELEFONO = {
    "VACIO": "Teléfono vacío.",
    "CARACTERES_INVALIDOS": "El teléfono contiene letras o símbolos.",
    "NOTACION_CIENTIFICA": "Excel cortó el número (notación científica). Formatea la columna como Texto.",
    "NO_PERUANO": "No es un número peruano (+51).",
    "TELEFONO_FIJO": "Parece un teléfono fijo (WhatsApp necesita celular).",
    "NO_ES_CELULAR": "Un celular peruano empieza con 9.",
    "LONGITUD_INVALIDA": "Longitud incorrecta: un celular peruano tiene 9 dígitos.",
    "NUMERO_FALSO": "Número con dígitos repetidos (parece de prueba).",
}


# ----------------------------------------------------------------------------
# Normalización de teléfono
# ----------------------------------------------------------------------------


def quitar_tildes(texto: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", texto) if unicodedata.category(c) != "Mn")


def sin_invisibles(texto: str) -> str:
    """Quita caracteres invisibles (marcas de dirección, espacios de ancho cero…) que vienen al copiar desde
    WhatsApp o una web. Con ellos, un celular bueno parecía tener símbolos y se rechazaba."""
    return "".join(c for c in str(texto) if unicodedata.category(c) != "Cf")


def _arreglar_excel(texto: str) -> str:
    """'987654321.0' -> '987654321' | '9.87654321E+8' -> '987654321' (solo si no perdió dígitos)."""
    t = texto.strip()
    if re.fullmatch(r"\d+\.0+", t):
        return t.split(".")[0]
    m = re.fullmatch(r"(\d)(?:\.(\d+))?[eE]\+?(\d+)", t)
    if m:
        mantisa_digitos = len(m.group(1)) + len(m.group(2) or "")
        try:
            entero = format(Decimal(t), "f")
        except InvalidOperation:
            raise TelefonoInvalido("NOTACION_CIENTIFICA")
        if "." in entero or mantisa_digitos < len(entero):
            raise TelefonoInvalido("NOTACION_CIENTIFICA")   # Excel ya redondeó: no se puede adivinar
        return entero
    return t


def normalizar_telefono(valor) -> str:
    """Devuelve '+51XXXXXXXXX' o lanza TelefonoInvalido(motivo)."""
    if valor is None or str(valor).strip() == "":
        raise TelefonoInvalido("VACIO")
    texto = _arreglar_excel(sin_invisibles(valor))
    if re.search(r"[^\d\s+\-().]", texto):
        raise TelefonoInvalido("CARACTERES_INVALIDOS", texto)
    digitos = re.sub(r"\D", "", texto)
    if not digitos:
        raise TelefonoInvalido("VACIO")
    if digitos.startswith("00"):
        digitos = digitos[2:]
    if texto.strip().startswith("+") and not digitos.startswith("51"):
        raise TelefonoInvalido("NO_PERUANO", texto)

    if len(digitos) == 9:
        nacional = digitos
    elif len(digitos) == 11 and digitos.startswith("51"):
        nacional = digitos[2:]
    elif len(digitos) > 11 and not digitos.startswith("51"):
        raise TelefonoInvalido("NO_PERUANO", texto)
    else:
        raise TelefonoInvalido("LONGITUD_INVALIDA", f"{len(digitos)} dígitos")

    if nacional.startswith("0"):
        raise TelefonoInvalido("TELEFONO_FIJO", texto)
    if not nacional.startswith("9"):
        raise TelefonoInvalido("NO_ES_CELULAR", texto)
    if len(set(nacional[1:])) == 1:
        raise TelefonoInvalido("NUMERO_FALSO", texto)
    return "+51" + nacional


# ----------------------------------------------------------------------------
# opt_in, fecha, nombre
# ----------------------------------------------------------------------------

_OPT_SI = {"TRUE", "1", "SI", "S", "YES", "Y", "VERDADERO", "X", "OK", "ACEPTA", "ACEPTO"}
_OPT_NO = {"FALSE", "0", "NO", "N", "FALSO", "NO ACEPTA", "BAJA", "STOP"}


def parse_opt_in(valor) -> bool:
    """TRUE/SI/1 -> True | FALSE/NO/0/vacío -> False | cualquier otra cosa -> ValueError."""
    t = quitar_tildes(str(valor or "")).strip().upper()
    if t == "":
        return False
    if t in _OPT_SI:
        return True
    if t in _OPT_NO:
        return False
    raise ValueError(f"Valor de opt_in no reconocido: {valor!r}")


_FORMATOS_FECHA = ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%d/%m/%y",
                   "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S")


def parse_fecha(valor) -> Optional[str]:
    """Fecha de consentimiento -> ISO UTC (medianoche de Lima). Vacío -> None."""
    t = str(valor or "").strip()
    if not t:
        return None
    for formato in _FORMATOS_FECHA:
        try:
            d = datetime.strptime(t, formato)
        except ValueError:
            continue
        if d.date() > config.ahora_lima().date():
            raise ValueError(f"La fecha de opt-in está en el futuro: {t!r}")
        return config.iso_utc(datetime.combine(d.date(), time(0, 0), tzinfo=config.TZ))
    raise ValueError(f"Fecha ilegible: {t!r} (usa AAAA-MM-DD o DD/MM/AAAA)")


def limpiar_nombre(valor) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[\r\n\t]+", " ", str(valor or ""))).strip()[:80]


def revisar_nombre(nombre: str) -> str:
    """Motivo para revisar el nombre (vacío si se ve bien). Un nombre vacío está bien: saluda «Hola 👋»."""
    import templates
    nombre = limpiar_nombre(nombre)
    if not nombre:
        return ""
    saludo = templates.nombre_para_saludo(nombre)
    if saludo == templates.NOMBRE_FALLBACK:
        return f"No se usará como nombre: el mensaje dirá «Hola {saludo}». Si sabes el nombre, escríbelo."
    tokens = templates.quitar_relleno(nombre.split())    # «Zumina Cliente» saluda «Zumina»: está bien
    while len(tokens) > 1 and quitar_tildes(tokens[0]).lower().strip(".,:") in templates._TITULOS:
        tokens.pop(0)                                    # «Sra. Rosa» saluda «Rosa»: está bien
    primero = tokens[0]
    if re.search(r"[^A-Za-zÁÉÍÓÚÜÑáéíóúüñ'\-]", primero):
        return "Tiene puntos, números o símbolos."
    if re.search(r"[a-záéíóúñ][A-ZÁÉÍÓÚÑ]", primero):
        return "Parece el nombre de una empresa."
    return ""


# ----------------------------------------------------------------------------
# Lectura de archivos
# ----------------------------------------------------------------------------

ALIAS_COLUMNAS = {
    "nombre": {"nombre", "nombres", "name", "cliente", "nombre_completo", "nombre_cliente"},
    "telefono": {"telefono", "tel", "celular", "movil", "whatsapp", "numero", "phone",
                 "telefono_e164", "nro_celular", "cel"},
    "opt_in": {"opt_in", "optin", "acepta", "acepta_marketing", "consentimiento", "autoriza"},
    "fecha_optin": {"fecha_optin", "fecha_opt_in", "fecha_consentimiento", "fecha_autorizacion"},
    "segmento": {"lista", "listas", "segmento", "segmentos", "segment", "grupo", "tipo_cliente"},
}
OBLIGATORIAS = ("nombre", "telefono", "opt_in")
HOJA_CLIENTES = "Clientes"


def _normalizar_encabezado(texto: str) -> str:
    return re.sub(r"[\s\-]+", "_", quitar_tildes(str(texto)).strip().lower())


def _mapear_encabezados(encabezado: list) -> dict:
    mapa: dict[str, int] = {}
    for indice, crudo in enumerate(encabezado):
        nombre = _normalizar_encabezado(crudo)
        for canonico, alias in ALIAS_COLUMNAS.items():
            if nombre in alias and canonico not in mapa:
                mapa[canonico] = indice
    faltan = [c for c in OBLIGATORIAS if c not in mapa]
    if faltan:
        raise ArchivoInvalido(
            f"Faltan columnas obligatorias: {', '.join(faltan)}. "
            f"Encabezados encontrados: {[str(h) for h in encabezado]}")
    return mapa


def _decodificar(ruta: Path) -> str:
    crudo = ruta.read_bytes()
    for codificacion in ("utf-8-sig", "cp1252"):
        try:
            return crudo.decode(codificacion)
        except UnicodeDecodeError:
            continue
    return crudo.decode("latin-1")


def _celdas_csv(ruta: Path) -> list[tuple[int, list]]:
    texto = _decodificar(ruta)
    primera = next((l for l in texto.splitlines() if l.strip()), "")
    delimitador = max((";", ",", "\t", "|"), key=primera.count) if primera else ","
    if primera.count(delimitador) == 0:
        delimitador = ","
    lector = csv.reader(io.StringIO(texto), delimiter=delimitador)
    filas = []
    for fila in lector:
        filas.append((lector.line_num, [c.strip() for c in fila]))
    return filas


def _celda_a_texto(c) -> str:
    if c is None:
        return ""
    if isinstance(c, bool):
        return "TRUE" if c else "FALSE"
    if isinstance(c, int):
        return str(c)
    if isinstance(c, float):
        return str(int(c)) if c.is_integer() else str(c)
    if isinstance(c, (datetime, date)):
        return c.strftime("%Y-%m-%d")
    return str(c).strip()


def _celdas_xlsx(ruta: Path) -> list[tuple[int, list]]:
    try:
        from openpyxl import load_workbook
    except ImportError:
        raise ArchivoInvalido("Para leer .xlsx instala openpyxl (pip install openpyxl) "
                              "o guarda el Excel como CSV UTF-8.")
    libro = load_workbook(ruta, read_only=True, data_only=True)
    try:
        # La plantilla trae otra hoja con instrucciones: si existe "Clientes", se lee siempre esa.
        hoja = next((h for h in libro.worksheets if h.title.strip().lower() == HOJA_CLIENTES.lower()),
                    libro.active)
        return [(i, [_celda_a_texto(c) for c in fila])
                for i, fila in enumerate(hoja.iter_rows(values_only=True), start=1)]
    finally:
        libro.close()


def leer_filas(ruta) -> list[dict]:
    ruta = Path(ruta)
    if not ruta.is_file():
        raise ArchivoInvalido(f"No encuentro el archivo: {ruta}")
    sufijo = ruta.suffix.lower()
    if sufijo in (".xlsx", ".xlsm"):
        celdas = _celdas_xlsx(ruta)
    elif sufijo in (".csv", ".txt", ".tsv"):
        celdas = _celdas_csv(ruta)
    else:
        raise ArchivoInvalido(f"Formato no soportado: {sufijo}. Usa .csv o .xlsx")

    mapa: Optional[dict] = None
    registros: list[dict] = []
    for numero, fila in celdas:
        if not any(str(c).strip() for c in fila):
            continue
        if mapa is None:
            mapa = _mapear_encabezados(fila)
            continue
        registro = {canon: (sin_invisibles(fila[i]).strip() if i < len(fila) else "") for canon, i in mapa.items()}
        registro["_fila"] = numero
        registros.append(registro)
    if mapa is None:
        raise ArchivoInvalido("El archivo está vacío.")
    return registros


def crear_plantilla(destino) -> None:
    """Excel vacío listo para llenar (destino: ruta o archivo binario). Los ejemplos van en otra hoja."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    negrita, amarillo = Font(bold=True), PatternFill("solid", fgColor="FFD166")
    columnas = ["nombre", "telefono", "opt_in", "fecha_optin"]
    libro = Workbook()
    hoja = libro.active
    hoja.title = HOJA_CLIENTES
    guia = libro.create_sheet("Instrucciones")

    hoja.append(columnas)
    for celda in hoja[1]:
        celda.font, celda.fill = negrita, amarillo
    for letra, ancho in zip("ABCD", (32, 18, 10, 16)):
        hoja.column_dimensions[letra].width = ancho
    hoja.column_dimensions["B"].number_format = "@"            # que Excel no altere los celulares
    hoja.column_dimensions["D"].number_format = "dd/mm/yyyy"
    hoja.freeze_panes = "A2"
    acepta = DataValidation(type="list", formula1='"SI,NO"', allow_blank=True, showErrorMessage=True,
                            errorTitle="opt_in", error="Escribe SI o NO.")
    hoja.add_data_validation(acepta)
    acepta.add("C2:C10000")

    for fila in (
        ("Columna", "¿Obligatoria?", "Qué poner"),
        ("nombre", "Sí", "Nombre del cliente. Se usa en el saludo."),
        ("telefono", "Sí", "Celular peruano: 987654321, 51987654321 o +51 987 654 321."),
        ("opt_in", "Sí", "SI solo si la persona aceptó recibir promociones. NO o vacío: no recibirá mensajes."),
        ("fecha_optin", "No", "Cuándo aceptó, por ejemplo 18/10/2026."),
        ("¿Y la lista?", "", "No va en el Excel: al subir el archivo eliges en la página a qué lista van "
                             "todos. Para otra lista, sube otro archivo."),
        (),
        ("Ejemplo (no se importa)",),
        columnas,
        ("María Ejemplo", "900000001", "SI", "18/10/2026"),
        ("Carlos Ejemplo", "900000002", "NO", ""),
        (),
        ("Llena la hoja Clientes, un cliente por fila, sin cambiar los títulos ni el nombre de la hoja.",),
    ):
        guia.append(fila)
    for numero in (1, 8, 9):
        for celda in guia[numero]:
            celda.font = negrita
    for letra, ancho in zip("ABCD", (24, 16, 70, 16)):
        guia.column_dimensions[letra].width = ancho
    for numero in range(2, 7):
        guia.cell(numero, 3).alignment = Alignment(wrap_text=True, vertical="top")
    libro.save(destino)


# ----------------------------------------------------------------------------
# Importación
# ----------------------------------------------------------------------------


@dataclass
class ResultadoImport:
    archivo: str
    total_filas: int = 0
    unicos_validos: int = 0
    nuevos: int = 0
    actualizados: int = 0
    bajas_respetadas: int = 0
    con_opt_in: int = 0
    sin_opt_in: int = 0
    sin_segmento: int = 0
    sin_fecha_optin: int = 0
    duplicados: int = 0
    rechazados: int = 0
    aplicado: bool = False
    ruta_log: Optional[str] = None
    log_filas: list = field(default_factory=list)
    revisar: list = field(default_factory=list)       # filas para corregir en la página antes de guardar
    corregidas: int = 0
    opt_in_vacios: int = 0


def _clave_texto(texto) -> str:
    return re.sub(r"[\s\-_]+", " ", quitar_tildes(str(texto or ""))).strip().lower()


def _indice_listas(db: Database) -> dict:
    """Texto normalizado -> clave. Se reconoce tanto el nombre que se ve en la página como la clave."""
    indice = {}
    for l in db.listas():
        indice[_clave_texto(l["clave"])] = l["clave"]
        indice[_clave_texto(l["nombre"])] = l["clave"]
    return indice


def _listas_de_fila(valor, por_nombre: dict) -> tuple[list, list]:
    """'Pruebita; Clientes nuevos' -> (['pruebita', 'clientes_nuevos'], [listas que no existen])."""
    claves, desconocidas = [], []
    for parte in re.split(r"[|;,]", str(valor or "")):
        if not parte.strip():
            continue
        clave = por_nombre.get(_clave_texto(parte))
        if clave is None:
            desconocidas.append(parte.strip())
        elif clave not in claves:
            claves.append(clave)
    return claves, desconocidas


def _anotar(res: ResultadoImport, tipo: str, fila: dict, motivo: str, detalle: str = "") -> None:
    res.log_filas.append({
        "tipo": tipo, "fila": fila.get("_fila", ""), "nombre": fila.get("nombre", ""),
        "telefono_original": fila.get("telefono", ""), "motivo": motivo, "detalle": detalle,
    })


def _para_revisar(res: ResultadoImport, fila: dict, motivos: list) -> None:
    """motivos: [(campo, texto)]; campo es nombre, telefono u opt_in (se resalta esa casilla)."""
    import templates
    nombre = limpiar_nombre(fila.get("nombre"))
    opt_in = str(fila.get("opt_in") or "").strip()
    try:
        opt_in = ("SI" if parse_opt_in(opt_in) else "NO") if opt_in else ""
    except ValueError:
        pass                                              # se muestra tal cual para que lo cambien
    res.revisar.append({"fila": fila.get("_fila", ""), "nombre": nombre, "telefono": str(fila.get("telefono") or ""),
                        "opt_in": opt_in, "motivos": [{"campo": c, "texto": t} for c, t in motivos],
                        "campos": [c for c, _ in motivos],
                        "saludo": templates.nombre_para_saludo(nombre)})


def aplicar_correcciones(filas: list[dict], correcciones: Optional[dict]) -> int:
    """correcciones: {numero_de_fila: {"nombre"|"telefono"|"opt_in": valor}}. Devuelve cuántas filas cambiaron."""
    cambiadas = 0
    for fila in filas:
        cambio = (correcciones or {}).get(fila["_fila"]) or (correcciones or {}).get(str(fila["_fila"]))
        if not cambio:
            continue
        nuevo = {k: str(v).strip() for k, v in cambio.items() if k in ("nombre", "telefono", "opt_in")}
        if any(fila.get(k, "") != v for k, v in nuevo.items()):
            cambiadas += 1
        fila.update(nuevo)
    return cambiadas


def importar(ruta, db: Optional[Database] = None, aplicar: bool = True,
             lista: Optional[str] = None, correcciones: Optional[dict] = None) -> ResultadoImport:
    """Importa clientes. Con aplicar=False solo valida y genera el log (no toca la base).
    `lista`: todos los clientes del archivo se agregan a esa lista (y se ignora la columna segmento).
    `correcciones`: cambios hechos en la página a filas del archivo (ver aplicar_correcciones)."""
    config.asegurar_carpetas()
    db = db or Database()                      # también carga las listas creadas en la página
    if lista and lista not in SEGMENTOS_VALIDOS:
        raise ArchivoInvalido("Esa lista ya no existe. Elige otra.")
    filas = leer_filas(ruta)
    corregidas = aplicar_correcciones(filas, correcciones)
    por_nombre = _indice_listas(db)
    res = ResultadoImport(archivo=str(ruta), total_filas=len(filas), corregidas=corregidas)
    validos: dict[str, dict] = {}

    for fila in filas:
        # 1) teléfono
        try:
            telefono = normalizar_telefono(fila.get("telefono"))
        except TelefonoInvalido as error:
            res.rechazados += 1
            _anotar(res, "RECHAZADO", fila, error.motivo,
                    MOTIVOS_TELEFONO.get(error.motivo, "") + (f" [{error.detalle}]" if error.detalle else ""))
            _para_revisar(res, fila, [("telefono", MOTIVOS_TELEFONO.get(error.motivo, "Celular no válido."))])
            continue
        # 2) opt_in
        try:
            opt_in = parse_opt_in(fila.get("opt_in"))
        except ValueError as error:
            res.rechazados += 1
            _anotar(res, "RECHAZADO", fila, "OPT_IN_INVALIDO", str(error))
            _para_revisar(res, fila, [("opt_in", f"En opt_in dice «{fila.get('opt_in')}»: elige SI o NO.")])
            continue
        # 3) lista: la elegida en la página manda (una columna de lista en un Excel viejo se ignora).
        #    Sin lista elegida (línea de comandos) se usa la columna; una lista que no existe NO rechaza
        #    al cliente: se importa sin ella y se avisa.
        segmentos, desconocidas = ([lista], []) if lista else _listas_de_fila(fila.get("segmento", ""), por_nombre)
        if desconocidas:
            _anotar(res, "ADVERTENCIA", fila, "LISTA_DESCONOCIDA",
                    f"No existe la lista {', '.join(repr(d) for d in desconocidas)}: se importó sin ella. "
                    f"Créala en «Tus listas» y vuelve a subir el archivo si la necesitas.")
        # 4) fecha (error de fecha = advertencia, no rechazo)
        try:
            fecha = parse_fecha(fila.get("fecha_optin"))
        except ValueError as error:
            fecha = None
            _anotar(res, "ADVERTENCIA", fila, "FECHA_OPTIN_IGNORADA", str(error))
        nombre = limpiar_nombre(fila.get("nombre"))

        # 5) duplicados dentro del archivo
        if telefono in validos:
            previo = validos[telefono]
            res.duplicados += 1
            detalle = f"Fusionada con la fila {previo['fila']} ({telefono})."
            if previo["opt_in"] != opt_in:
                previo["opt_in"] = False        # ante conflicto, nunca asumimos consentimiento
                detalle += " CONFLICTO de opt_in: se dejó en FALSE por seguridad."
            for s in segmentos:
                if s not in previo["segmentos"]:
                    previo["segmentos"].append(s)
            previo["nombre"] = previo["nombre"] or nombre
            previo["fecha"] = previo["fecha"] or fecha
            _anotar(res, "DUPLICADO", fila, "DUPLICADO_EN_ARCHIVO", detalle)
            continue

        motivos = [("nombre", m)] if (m := revisar_nombre(nombre)) else []
        if not str(fila.get("opt_in") or "").strip():
            res.opt_in_vacios += 1
            motivos.append(("opt_in", "opt_in vacío: se guarda pero no recibirá mensajes."))
        if motivos:
            _para_revisar(res, fila, motivos)
        validos[telefono] = {"fila": fila["_fila"], "nombre": nombre, "opt_in": opt_in,
                             "segmentos": segmentos, "fecha": fecha}

    res.unicos_validos = len(validos)
    for telefono, reg in validos.items():
        res.con_opt_in += 1 if reg["opt_in"] else 0
        res.sin_opt_in += 0 if reg["opt_in"] else 1
        res.sin_segmento += 0 if reg["segmentos"] else 1
        res.sin_fecha_optin += 1 if (reg["opt_in"] and not reg["fecha"]) else 0

    if aplicar:
        for telefono, reg in validos.items():
            resultado = db.upsert_cliente(reg["nombre"], telefono, reg["opt_in"],
                                          "|".join(reg["segmentos"]), reg["fecha"])
            if resultado == "INSERTADO":
                res.nuevos += 1
            elif resultado == "ACTUALIZADO":
                res.actualizados += 1
            else:
                res.bajas_respetadas += 1
                _anotar(res, "BAJA_RESPETADA", {"_fila": reg["fila"], "nombre": reg["nombre"],
                                                "telefono": telefono},
                        "CLIENTE_EN_BAJA", "Ya pidió baja; no se reactiva aunque el archivo diga TRUE.")
        res.aplicado = True

    if res.log_filas:
        sello = config.ahora_lima().strftime("%Y%m%d_%H%M%S")
        ruta_log = config.CARPETA_DATOS / f"importacion_{sello}.csv"
        with open(ruta_log, "w", newline="", encoding="utf-8-sig") as f:
            escritor = csv.DictWriter(
                f, fieldnames=["tipo", "fila", "nombre", "telefono_original", "motivo", "detalle"])
            escritor.writeheader()
            escritor.writerows(res.log_filas)
        res.ruta_log = str(ruta_log)
    log.info("Importación %s: %d filas, %d únicos, %d rechazados, %d duplicados",
             ruta, res.total_filas, res.unicos_validos, res.rechazados, res.duplicados)
    return res


def imprimir_resumen(res: ResultadoImport) -> None:
    print(f"\nArchivo: {res.archivo}")
    print(f"  Filas leídas ................ {res.total_filas}")
    print(f"  Clientes únicos válidos ..... {res.unicos_validos}")
    print(f"    con opt_in (recibirán) .... {res.con_opt_in}")
    print(f"    sin opt_in (NO recibirán) . {res.sin_opt_in}")
    print(f"  Duplicados fusionados ....... {res.duplicados}")
    print(f"  Filas rechazadas ............ {res.rechazados}")
    if res.aplicado:
        print(f"  Nuevos en la base ........... {res.nuevos}")
        print(f"  Actualizados ................ {res.actualizados}")
        print(f"  Bajas respetadas ............ {res.bajas_respetadas}")
    else:
        print("  (Modo --validar-solo: no se guardó nada en la base de datos)")
    if res.sin_segmento:
        print(f"  AVISO: {res.sin_segmento} clientes sin segmento (solo recibirán campañas sin filtro).")
    if res.sin_fecha_optin:
        print(f"  AVISO: {res.sin_fecha_optin} con opt_in sin fecha; se usó la fecha de hoy. "
              f"Conviene completar fecha_optin con la fecha real del consentimiento.")
    if res.ruta_log:
        print(f"  Detalle de rechazos/duplicados: {res.ruta_log}")


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Importar clientes de Gusanito Lector")
    parser.add_argument("archivo", nargs="?", default=str(config.BASE_DIR / "clientes.csv"))
    parser.add_argument("--validar-solo", action="store_true",
                        help="Revisa el archivo sin guardar nada")
    args = parser.parse_args(argv)
    config.configurar_logging()
    try:
        resultado = importar(args.archivo, aplicar=not args.validar_solo)
    except ArchivoInvalido as error:
        print(f"ERROR: {error}")
        return 1
    imprimir_resumen(resultado)
    return 0


if __name__ == "__main__":
    sys.exit(main())