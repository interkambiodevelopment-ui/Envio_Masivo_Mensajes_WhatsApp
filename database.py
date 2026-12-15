# -*- coding: utf-8 -*-
"""
database.py - Capa SQLite de Gusanito Lector.

Tablas: clientes, campañas, envios (+ log_errores para el freno de emergencia).
Todas las fechas se guardan en UTC ISO. Los límites diarios se calculan con el día de Lima.
"""
from __future__ import annotations

import re
import unicodedata
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Iterable, Optional

import config

# Listas con las que nace la base. Desde la página se crean más (tabla listas).
LISTAS_INICIALES = {"padres_compraron": "Padres que ya compraron", "clientes_nuevos": "Clientes nuevos",
                    "profesores": "Profesores", "oferta_flyer": "Oferta flyer", "prueba_real": "Contactos de prueba"}
SEGMENTOS_VALIDOS = set(LISTAS_INICIALES)      # se recarga desde la tabla listas al abrir la base
ESTADOS_ENVIO = ("PENDIENTE", "ENVIADO", "FALLIDO", "BLOQUEADO", "NO_ENTREGADO")
ESTADOS_CAMPANA = ("BORRADOR", "PROGRAMADA", "EN_CURSO", "DETENIDA", "COMPLETADA")

SCHEMA = """
CREATE TABLE IF NOT EXISTS clientes (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    nombre                  TEXT    NOT NULL,
    telefono_e164           TEXT    NOT NULL UNIQUE,
    opt_in                  INTEGER NOT NULL DEFAULT 0 CHECK (opt_in IN (0, 1)),
    fecha_optin             TEXT,
    segmento                TEXT    NOT NULL DEFAULT '',
    estado                  TEXT    NOT NULL DEFAULT 'ACTIVO'
                            CHECK (estado IN ('ACTIVO', 'BAJA', 'INVALIDO')),
    fecha_baja              TEXT,
    motivo_baja             TEXT,
    ultimo_mensaje_entrante TEXT,
    fecha_creacion          TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS "campañas" (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    nombre            TEXT NOT NULL,
    plantilla         TEXT NOT NULL,
    media_id          TEXT,
    media_fecha       TEXT,
    flyer_path        TEXT,
    oferta            TEXT NOT NULL,
    vigencia          TEXT NOT NULL,
    segmento          TEXT,
    fecha_creacion    TEXT NOT NULL,
    estado            TEXT NOT NULL DEFAULT 'BORRADOR'
                      CHECK (estado IN ('BORRADOR', 'PROGRAMADA', 'EN_CURSO', 'DETENIDA', 'COMPLETADA')),
    motivo_detencion  TEXT
);

CREATE TABLE IF NOT EXISTS envios (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    cliente_id          INTEGER NOT NULL REFERENCES clientes(id),
    "campaña_id"        INTEGER NOT NULL REFERENCES "campañas"(id),
    estado              TEXT    NOT NULL DEFAULT 'PENDIENTE'
                        CHECK (estado IN ('PENDIENTE', 'ENVIADO', 'FALLIDO', 'BLOQUEADO', 'NO_ENTREGADO')),
    message_id_meta     TEXT,
    fecha_programada    TEXT,
    lote                INTEGER,
    intentos            INTEGER NOT NULL DEFAULT 0,
    fecha_envio         TEXT,
    fecha_entregado     TEXT,
    fecha_leido         TEXT,
    error_code          TEXT,
    error_detalle       TEXT,
    fecha_actualizacion TEXT,
    UNIQUE (cliente_id, "campaña_id")
);

CREATE TABLE IF NOT EXISTS log_errores (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    fecha          TEXT NOT NULL,
    "campaña_id"   INTEGER,
    envio_id       INTEGER,
    codigo         TEXT,
    detalle        TEXT,
    origen         TEXT
);

-- Meta puede omitir el teléfono de quien usa nombre de usuario y mandar solo su ID (PE.123...).
CREATE TABLE IF NOT EXISTS usuarios_meta (
    user_id             TEXT PRIMARY KEY,
    telefono_e164       TEXT,
    baja_pendiente      TEXT,
    fecha_baja          TEXT,
    fecha_actualizacion TEXT NOT NULL
);

-- Mensajes de clientes que hay que reenviar al chatbot y aún no se pudieron entregar
CREATE TABLE IF NOT EXISTS reenvios_bot (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    cuerpo        TEXT    NOT NULL,
    intentos      INTEGER NOT NULL DEFAULT 0,
    ultimo_error  TEXT    NOT NULL DEFAULT '',
    fecha         TEXT    NOT NULL
);

-- Rescata los STOP sin teléfono anotados antes de que existiera esta tabla
INSERT OR IGNORE INTO usuarios_meta (user_id, baja_pendiente, fecha_baja, fecha_actualizacion)
    SELECT substr(detalle, 9), 'STOP_SIN_TELEFONO', fecha, fecha FROM log_errores
    WHERE codigo = 'BAJA_SIN_TELEFONO' AND detalle LIKE 'Usuario __.%' ORDER BY id;

-- Plantillas creadas desde la página (sección Mensajes). Las fijas están en templates.py.
CREATE TABLE IF NOT EXISTS plantillas_propias (
    nombre          TEXT PRIMARY KEY,
    titulo          TEXT NOT NULL,
    body            TEXT NOT NULL,
    con_imagen      INTEGER NOT NULL DEFAULT 1,
    enlace_texto    TEXT,
    enlace_url      TEXT,
    con_baja        INTEGER NOT NULL DEFAULT 1,
    eliminada       INTEGER NOT NULL DEFAULT 0,   -- borrada en Meta: su nombre no se vuelve a usar
    creada_por      TEXT,
    fecha_creacion  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS listas (
    clave           TEXT PRIMARY KEY,
    nombre          TEXT NOT NULL,
    fecha_creacion  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ajustes (
    clave TEXT PRIMARY KEY,
    valor TEXT NOT NULL
);

-- Lo que el enviador va contando, para que cualquier PC lo vea en Progreso
-- Mensajes que no se ofrecen en «Nuevo envío» (siguen en Meta; se pueden volver a mostrar).
CREATE TABLE IF NOT EXISTS plantillas_ocultas (
    nombre  TEXT PRIMARY KEY
);

-- Quién hizo qué en la página (Mi cuenta > Actividad).
CREATE TABLE IF NOT EXISTS actividad (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    fecha   TEXT NOT NULL,
    usuario TEXT NOT NULL,
    texto   TEXT NOT NULL,
    ip      TEXT
);
CREATE INDEX IF NOT EXISTS idx_actividad_usuario ON actividad(usuario COLLATE NOCASE, id);

CREATE TABLE IF NOT EXISTS registro_envio (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    fecha   TEXT NOT NULL,
    texto   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_envios_message_id ON envios(message_id_meta);
CREATE INDEX IF NOT EXISTS idx_envios_fecha_envio ON envios(fecha_envio);
CREATE INDEX IF NOT EXISTS idx_envios_campana_estado ON envios("campaña_id", estado, fecha_programada);
CREATE INDEX IF NOT EXISTS idx_envios_cliente ON envios(cliente_id);
CREATE INDEX IF NOT EXISTS idx_log_errores_campana ON log_errores("campaña_id", codigo);
"""


def normalizar_segmentos(valor) -> str:
    """'Padres_Compraron; oferta_flyer' -> 'padres_compraron|oferta_flyer'. Lanza ValueError si no existe."""
    if not valor:
        return ""
    if isinstance(valor, (list, tuple, set)):
        partes = [str(p) for p in valor]
    else:
        partes = re.split(r"[|;,]", str(valor))
    resultado: list[str] = []
    for parte in partes:
        seg = parte.strip().lower()
        if not seg:
            continue
        if seg not in SEGMENTOS_VALIDOS:
            raise ValueError(
                f"Segmento desconocido: {seg!r}. Válidos: {', '.join(SEGMENTOS_VALIDOS)}"
            )
        if seg not in resultado:
            resultado.append(seg)
    return "|".join(resultado)


class Database:
    def __init__(self, ruta=None):
        self.ruta = str(ruta or config.DB_PATH)
        self._conn_fija: Optional[sqlite3.Connection] = None
        if self.ruta == ":memory:":
            self._conn_fija = sqlite3.connect(":memory:")
            self._conn_fija.row_factory = sqlite3.Row
            self._conn_fija.execute("PRAGMA foreign_keys = ON")
        self.inicializar()

    # ------------------------------------------------------------------ base
    @contextmanager
    def _conexion(self):
        if self._conn_fija is not None:
            conn, cerrar = self._conn_fija, False
        else:
            conn = sqlite3.connect(self.ruta, timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            cerrar = True
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            if cerrar:
                conn.close()

    def inicializar(self) -> None:
        with self._conexion() as c:
            if self._conn_fija is None:
                c.execute("PRAGMA journal_mode = WAL")   # permite webhook y sender a la vez
            c.executescript(SCHEMA)
            columnas = {f[1] for f in c.execute("PRAGMA table_info(plantillas_propias)")}
            for col, tipo in (("enlace_texto", "TEXT"), ("enlace_url", "TEXT"),       # bases antiguas
                              ("con_baja", "INTEGER NOT NULL DEFAULT 1"),
                              ("eliminada", "INTEGER NOT NULL DEFAULT 0")):
                if col not in columnas:
                    c.execute(f"ALTER TABLE plantillas_propias ADD COLUMN {col} {tipo}")
            for clave, nombre in LISTAS_INICIALES.items():
                c.execute("INSERT OR IGNORE INTO listas (clave, nombre, fecha_creacion) VALUES (?, ?, ?)",
                          (clave, nombre, self._ahora()))
            claves = {f[0] for f in c.execute("SELECT clave FROM listas")}
            propias = [dict(f) for f in c.execute("SELECT * FROM plantillas_propias WHERE eliminada = 0")]
        SEGMENTOS_VALIDOS.clear()
        SEGMENTOS_VALIDOS.update(claves)
        if propias:
            import templates                     # aquí para no crear una importación circular
            for p in propias:
                enlace = (p["enlace_texto"], p["enlace_url"]) if p.get("enlace_url") else ()
                templates.registrar_propia(p["nombre"], p["titulo"], p["body"], bool(p["con_imagen"]), enlace,
                                           con_baja=bool(p.get("con_baja", 1)))

    def guardar_plantilla_propia(self, nombre: str, titulo: str, body: str, con_imagen: bool, quien: str,
                                 enlace: tuple = (), con_baja: bool = True) -> None:
        texto, url = enlace if enlace else (None, None)
        with self._conexion() as c:
            c.execute("""INSERT INTO plantillas_propias (nombre, titulo, body, con_imagen, enlace_texto, enlace_url,
                                                         con_baja, creada_por, fecha_creacion)
                         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                      (nombre, titulo, body, int(con_imagen), texto, url, int(con_baja), quien, self._ahora()))

    def plantillas_propias(self, incluir_eliminadas: bool = False) -> list[dict]:
        return self.consultar("SELECT * FROM plantillas_propias WHERE ? OR eliminada = 0 ORDER BY fecha_creacion DESC",
                              (int(incluir_eliminadas),))

    def plantilla_propia(self, nombre: str) -> Optional[dict]:
        filas = self.consultar("SELECT * FROM plantillas_propias WHERE nombre = ? AND eliminada = 0", (nombre,))
        return filas[0] if filas else None

    def actualizar_plantilla_propia(self, nombre: str, body: str, enlace: tuple, con_baja: bool) -> None:
        texto, url = enlace if enlace else (None, None)
        with self._conexion() as c:
            c.execute("UPDATE plantillas_propias SET body = ?, enlace_texto = ?, enlace_url = ?, con_baja = ? "
                      "WHERE nombre = ?", (body, texto, url, int(con_baja), nombre))

    def marcar_plantilla_eliminada(self, nombre: str) -> None:
        with self._conexion() as c:
            c.execute("UPDATE plantillas_propias SET eliminada = 1 WHERE nombre = ?", (nombre,))
            c.execute("DELETE FROM plantillas_ocultas WHERE nombre = ?", (nombre,))

    def plantillas_ocultas(self) -> set:
        return {f["nombre"] for f in self.consultar("SELECT nombre FROM plantillas_ocultas")}

    def ocultar_plantilla(self, nombre: str, ocultar: bool = True) -> None:
        with self._conexion() as c:
            if ocultar:
                c.execute("INSERT OR IGNORE INTO plantillas_ocultas (nombre) VALUES (?)", (nombre,))
            else:
                c.execute("DELETE FROM plantillas_ocultas WHERE nombre = ?", (nombre,))

    def campanas_abiertas_con_plantilla(self, nombre: str) -> list[dict]:
        return self.consultar("""SELECT id, nombre FROM "campañas" WHERE plantilla = ? AND estado != 'COMPLETADA'""",
                              (nombre,))

    # ------------------------------------------------------------------ listas
    def listas(self) -> list[dict]:
        return self.consultar("SELECT clave, nombre FROM listas ORDER BY nombre COLLATE NOCASE")

    def nombre_lista(self, clave: str) -> str:
        filas = self.consultar("SELECT nombre FROM listas WHERE clave = ?", (clave,))
        return filas[0]["nombre"] if filas else clave

    def crear_lista(self, nombre: str) -> str:
        """Devuelve la clave interna (sin tildes ni espacios). Lanza ValueError si el nombre no sirve."""
        nombre = " ".join(nombre.split())[:50]
        base = re.sub(r"[^a-z0-9]+", "_", unicodedata.normalize("NFKD", nombre.lower())
                      .encode("ascii", "ignore").decode()).strip("_")[:40]
        if not base:
            raise ValueError("Escribe un nombre para la lista.")
        if any(l["nombre"].lower() == nombre.lower() for l in self.listas()):
            raise ValueError(f"Ya existe una lista llamada «{nombre}».")
        clave, n = base, 1
        while clave in {l["clave"] for l in self.listas()} or clave == "todos":
            n += 1
            clave = f"{base}_{n}"
        with self._conexion() as c:
            c.execute("INSERT INTO listas (clave, nombre, fecha_creacion) VALUES (?, ?, ?)",
                      (clave, nombre, self._ahora()))
        SEGMENTOS_VALIDOS.add(clave)
        return clave

    def clientes_en_lista(self, clave: str) -> int:
        return self.consultar("""SELECT COUNT(*) AS n FROM clientes
                                 WHERE '|' || segmento || '|' LIKE ?""", (f"%|{clave}|%",))[0]["n"]

    def renombrar_lista(self, clave: str, nombre: str) -> None:
        """Solo cambia el nombre visible; los clientes y el historial siguen igual."""
        nombre = " ".join(nombre.split())[:50]
        if not nombre:
            raise ValueError("Escribe un nombre para la lista.")
        if any(l["nombre"].lower() == nombre.lower() and l["clave"] != clave for l in self.listas()):
            raise ValueError(f"Ya existe una lista llamada «{nombre}».")
        with self._conexion() as c:
            c.execute("UPDATE listas SET nombre = ? WHERE clave = ?", (nombre, clave))

    def borrar_lista(self, clave: str) -> int:
        """Borra la lista y la quita de sus clientes. Los clientes NO se borran (siguen en Clientes y en
        sus otras listas). Devuelve cuántos clientes la tenían."""
        afectados = 0
        with self._conexion() as c:
            for fila in c.execute("SELECT id, segmento FROM clientes WHERE '|' || segmento || '|' LIKE ?",
                                  (f"%|{clave}|%",)).fetchall():
                resto = "|".join(s for s in fila["segmento"].split("|") if s and s != clave)
                c.execute("UPDATE clientes SET segmento = ? WHERE id = ?", (resto, fila["id"]))
                afectados += 1
            c.execute("DELETE FROM listas WHERE clave = ?", (clave,))
        SEGMENTOS_VALIDOS.discard(clave)
        return afectados

    # ------------------------------------------------------------------ gasto
    def mensajes_cobrados(self, desde_iso: Optional[str] = None, campana_id: Optional[int] = None) -> int:
        """Meta cobra cada mensaje de marketing entregado (leído implica entregado)."""
        sql = """SELECT COUNT(*) AS n FROM envios
                 WHERE COALESCE(fecha_entregado, fecha_leido) IS NOT NULL"""
        params: list = []
        if desde_iso:
            sql += " AND COALESCE(fecha_entregado, fecha_leido) >= ?"
            params.append(desde_iso)
        if campana_id:
            sql += ' AND "campaña_id" = ?'
            params.append(campana_id)
        return self.consultar(sql, params)[0]["n"]

    def cancelar_pendientes(self, campana_id: int, quien: str) -> int:
        """Quita los mensajes que aún no salieron. Lo ya enviado queda en el historial."""
        with self._conexion() as c:
            cur = c.execute("""DELETE FROM envios WHERE "campaña_id" = ? AND estado = 'PENDIENTE'""", (campana_id,))
            c.execute("""UPDATE "campañas" SET estado = 'COMPLETADA' WHERE id = ?""", (campana_id,))
        if cur.rowcount:
            self.registrar_error(campana_id, None, "PENDIENTES_CANCELADOS",
                                 f"{quien} canceló {cur.rowcount} mensajes que faltaban.", origen="PAGINA")
        return cur.rowcount

    @staticmethod
    def _ahora(ahora: Optional[datetime] = None) -> str:
        return config.iso_utc(ahora or config.ahora_utc())

    def consultar(self, sql: str, params: Iterable = ()) -> list[dict]:
        """SELECT libre (lo usa el dashboard)."""
        with self._conexion() as c:
            return [dict(f) for f in c.execute(sql, tuple(params)).fetchall()]

    # -------------------------------------------------------------- clientes
    def upsert_cliente(self, nombre: str, telefono_e164: str, opt_in: bool,
                       segmento="", fecha_optin: Optional[str] = None) -> str:
        """
        Devuelve INSERTADO | ACTUALIZADO | BAJA_RESPETADA.
        Un cliente que ya pidió BAJA jamás se reactiva por reimportar el CSV.
        """
        ahora = self._ahora()
        segmento_n = normalizar_segmentos(segmento)
        with self._conexion() as c:
            fila = c.execute("SELECT * FROM clientes WHERE telefono_e164 = ?",
                             (telefono_e164,)).fetchone()
            if fila is None:
                c.execute(
                    """INSERT INTO clientes (nombre, telefono_e164, opt_in, fecha_optin,
                       segmento, estado, fecha_creacion) VALUES (?, ?, ?, ?, ?, 'ACTIVO', ?)""",
                    (nombre, telefono_e164, 1 if opt_in else 0,
                     (fecha_optin or ahora) if opt_in else None, segmento_n, ahora),
                )
                return "INSERTADO"
            if fila["estado"] == "BAJA":
                return "BAJA_RESPETADA"
            segmentos = normalizar_segmentos(
                [s for s in (fila["segmento"].split("|") + segmento_n.split("|")) if s]
            )
            nuevo_opt = 1 if opt_in else 0
            fecha = fila["fecha_optin"]
            if nuevo_opt and not fila["opt_in"]:
                fecha = fecha_optin or ahora
            c.execute(
                """UPDATE clientes SET nombre = ?, opt_in = ?, fecha_optin = ?, segmento = ?
                   WHERE id = ?""",
                (nombre or fila["nombre"], nuevo_opt, fecha, segmentos, fila["id"]),
            )
            return "ACTUALIZADO"

    def obtener_cliente(self, cliente_id: int) -> Optional[dict]:
        filas = self.consultar("SELECT * FROM clientes WHERE id = ?", (cliente_id,))
        return filas[0] if filas else None

    def obtener_cliente_por_telefono(self, telefono_e164: str) -> Optional[dict]:
        filas = self.consultar("SELECT * FROM clientes WHERE telefono_e164 = ?", (telefono_e164,))
        return filas[0] if filas else None

    def marcar_opt_out(self, telefono_e164: str, motivo: str = "STOP",
                       ahora: Optional[datetime] = None) -> dict:
        """
        Baja inmediata: opt_in=0, estado=BAJA y bloquea TODOS sus envíos pendientes.
        Si el número no estaba en la base, lo registra como BAJA para que un import futuro lo respete.
        """
        ahora_s = self._ahora(ahora)
        with self._conexion() as c:
            fila = c.execute("SELECT id FROM clientes WHERE telefono_e164 = ?",
                             (telefono_e164,)).fetchone()
            if fila is None:
                cur = c.execute(
                    """INSERT INTO clientes (nombre, telefono_e164, opt_in, segmento, estado,
                       fecha_baja, motivo_baja, fecha_creacion)
                       VALUES ('(desconocido)', ?, 0, '', 'BAJA', ?, ?, ?)""",
                    (telefono_e164, ahora_s, motivo, ahora_s),
                )
                return {"cliente_id": cur.lastrowid, "envios_bloqueados": 0, "nuevo": True}
            cliente_id = fila["id"]
            c.execute(
                """UPDATE clientes SET opt_in = 0, estado = 'BAJA',
                   fecha_baja = COALESCE(fecha_baja, ?), motivo_baja = ? WHERE id = ?""",
                (ahora_s, motivo, cliente_id),
            )
            cur = c.execute(
                """UPDATE envios SET estado = 'BLOQUEADO', error_code = 'OPT_OUT',
                   error_detalle = ?, fecha_actualizacion = ?
                   WHERE cliente_id = ? AND estado = 'PENDIENTE'""",
                (f"Cliente pidió baja: {motivo}", ahora_s, cliente_id),
            )
            return {"cliente_id": cliente_id, "envios_bloqueados": cur.rowcount, "nuevo": False}

    def reactivar_cliente(self, cliente_id: int, detalle: str, ahora: Optional[datetime] = None) -> bool:
        """Solo si el cliente pidió volver a recibir ofertas. Sus envíos ya bloqueados no se reviven."""
        ahora_s = self._ahora(ahora)
        with self._conexion() as c:
            cur = c.execute(
                """UPDATE clientes SET opt_in = 1, estado = 'ACTIVO', fecha_optin = ?, fecha_baja = NULL,
                   motivo_baja = NULL WHERE id = ? AND estado = 'BAJA'""", (ahora_s, cliente_id))
        if cur.rowcount:
            self.registrar_error(None, None, "REACTIVACION_MANUAL", detalle, origen="PAGINA")
        return bool(cur.rowcount)

    # ------------------------------------------------------------ ajustes
    def leer_ajuste(self, clave: str, defecto: int = 0) -> int:
        filas = self.consultar("SELECT valor FROM ajustes WHERE clave = ?", (clave,))
        return int(filas[0]["valor"]) if filas else defecto

    def guardar_ajuste(self, clave: str, valor: int) -> None:
        with self._conexion() as c:
            c.execute("INSERT INTO ajustes (clave, valor) VALUES (?, ?) "
                      "ON CONFLICT(clave) DO UPDATE SET valor = excluded.valor", (clave, str(valor)))

    def anotar_registro(self, texto: str) -> None:
        with self._conexion() as c:
            c.execute("INSERT INTO registro_envio (fecha, texto) VALUES (?, ?)", (self._ahora(), texto[:500]))
            c.execute("DELETE FROM registro_envio WHERE id <= (SELECT MAX(id) FROM registro_envio) - 2000")

    ACTIVIDAD_A_CONSERVAR = 50_000

    def anotar_actividad(self, usuario: str, texto: str, ip: str = "") -> None:
        with self._conexion() as c:
            c.execute("INSERT INTO actividad (fecha, usuario, texto, ip) VALUES (?, ?, ?, ?)",
                      (self._ahora(), (usuario or "")[:40], texto[:500], (ip or "")[:45]))
            c.execute("DELETE FROM actividad WHERE id <= (SELECT MAX(id) FROM actividad) - ?",
                      (self.ACTIVIDAD_A_CONSERVAR,))

    def leer_actividad(self, usuario: str = "", limite: int = 300, antes_de: int = 0) -> list[dict]:
        """Lo más reciente primero. `antes_de`: id para ver la página siguiente."""
        return self.consultar(
            "SELECT * FROM actividad WHERE (? = '' OR usuario = ? COLLATE NOCASE) AND (? = 0 OR id < ?) "
            "ORDER BY id DESC LIMIT ?", (usuario, usuario, antes_de, antes_de, limite))

    def usuarios_con_actividad(self) -> list[str]:
        return [f["usuario"] for f in self.consultar(
            "SELECT usuario FROM actividad GROUP BY usuario COLLATE NOCASE ORDER BY usuario COLLATE NOCASE")]

    def leer_registro(self, desde_id: int = 0, limite: int = 400) -> list[dict]:
        filas = self.consultar("SELECT id, texto FROM registro_envio WHERE id > ? ORDER BY id DESC LIMIT ?",
                               (desde_id, limite))
        return filas[::-1]

    # ------------------------------------------- IDs de usuario de Meta
    def telefono_de_usuario(self, user_id: str) -> Optional[str]:
        filas = self.consultar("SELECT telefono_e164 FROM usuarios_meta WHERE user_id = ?", (user_id,))
        return filas[0]["telefono_e164"] if filas else None

    def vincular_usuario(self, user_id: str, telefono_e164: str) -> Optional[dict]:
        """
        Recuerda qué teléfono tiene ese ID. Si el ID tenía una baja esperando, la aplica ahora y
        devuelve el resultado de marcar_opt_out; si no, None.
        """
        with self._conexion() as c:
            c.execute(
                """INSERT INTO usuarios_meta (user_id, telefono_e164, fecha_actualizacion)
                   VALUES (?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET telefono_e164 = excluded.telefono_e164,
                       fecha_actualizacion = excluded.fecha_actualizacion
                   WHERE telefono_e164 IS NOT excluded.telefono_e164""",
                (user_id, telefono_e164, self._ahora()))
            pendiente = c.execute(
                "SELECT baja_pendiente FROM usuarios_meta WHERE user_id = ? AND baja_pendiente IS NOT NULL",
                (user_id,)).fetchone()
        if pendiente is None:
            return None
        # Primero la baja y después se borra el aviso: si algo se corta en medio, se reintenta.
        resultado = self.marcar_opt_out(telefono_e164, pendiente["baja_pendiente"])
        with self._conexion() as c:
            c.execute("UPDATE usuarios_meta SET baja_pendiente = NULL WHERE user_id = ?", (user_id,))
        return resultado

    def guardar_baja_pendiente(self, user_id: str, motivo: str) -> None:
        """Pidió la baja pero aún no sabemos su teléfono: se aplicará al vincularlo."""
        ahora_s = self._ahora()
        with self._conexion() as c:
            c.execute(
                """INSERT INTO usuarios_meta (user_id, baja_pendiente, fecha_baja, fecha_actualizacion)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET baja_pendiente = excluded.baja_pendiente,
                       fecha_baja = excluded.fecha_baja, fecha_actualizacion = excluded.fecha_actualizacion""",
                (user_id, motivo, ahora_s, ahora_s))

    def bajas_sin_telefono(self) -> list[dict]:
        return self.consultar("""SELECT user_id, fecha_baja FROM usuarios_meta
                                 WHERE baja_pendiente IS NOT NULL ORDER BY fecha_baja""")

    def telefono_por_message_id(self, message_id: str) -> Optional[str]:
        filas = self.consultar("""SELECT c.telefono_e164 FROM envios e JOIN clientes c ON c.id = e.cliente_id
                                  WHERE e.message_id_meta = ?""", (message_id,))
        return filas[0]["telefono_e164"] if filas else None

    def marcar_cliente_invalido(self, cliente_id: int, motivo: str) -> None:
        with self._conexion() as c:
            c.execute(
                "UPDATE clientes SET estado = 'INVALIDO', motivo_baja = ? WHERE id = ? AND estado = 'ACTIVO'",
                (motivo, cliente_id),
            )

    def registrar_mensaje_entrante(self, telefono_e164: str,
                                   ahora: Optional[datetime] = None) -> None:
        """Guarda cuándo nos escribió el cliente (abre ventana de 24 h para texto libre)."""
        with self._conexion() as c:
            c.execute("UPDATE clientes SET ultimo_mensaje_entrante = ? WHERE telefono_e164 = ?",
                      (self._ahora(ahora), telefono_e164))

    def recibio_campana_reciente(self, telefono_e164: str, horas: int,
                                 ahora: Optional[datetime] = None) -> bool:
        """True si a ese teléfono se le envió un mensaje de campaña en las últimas `horas`."""
        if horas <= 0:
            return False
        desde = config.iso_utc((ahora or config.ahora_utc()) - timedelta(hours=horas))
        return bool(self.consultar(
            """SELECT 1 FROM envios e JOIN clientes c ON c.id = e.cliente_id
               WHERE c.telefono_e164 = ? AND e.fecha_envio IS NOT NULL AND e.fecha_envio >= ?
               LIMIT 1""",
            (telefono_e164, desde),
        ))

    def oferta_de_envio(self, message_id: str, telefono_e164: str) -> Optional[dict]:
        """
        Oferta y vigencia de la campaña en la que la persona pulsó "Ver oferta". Meta indica el mensaje
        original (context.id); si no viene o no se encuentra, se usa la última campaña que se le envió.
        """
        filas = []
        if message_id:
            filas = self.consultar(
                """SELECT ca.oferta, ca.vigencia FROM envios e JOIN "campañas" ca ON ca.id = e."campaña_id"
                   WHERE e.message_id_meta = ? LIMIT 1""", (message_id,))
        if not filas and telefono_e164:
            filas = self.consultar(
                """SELECT ca.oferta, ca.vigencia FROM envios e
                   JOIN "campañas" ca ON ca.id = e."campaña_id" JOIN clientes c ON c.id = e.cliente_id
                   WHERE c.telefono_e164 = ? AND e.fecha_envio IS NOT NULL
                   ORDER BY e.fecha_envio DESC LIMIT 1""", (telefono_e164,))
        return {"oferta": filas[0]["oferta"], "vigencia": filas[0]["vigencia"]} if filas else None

    # ------------------------------------------------------------ reenvíos al chatbot
    def guardar_reenvio_bot(self, cuerpo: str, ahora: Optional[datetime] = None) -> int:
        with self._conexion() as c:
            return c.execute("INSERT INTO reenvios_bot (cuerpo, fecha) VALUES (?, ?)",
                             (cuerpo, self._ahora(ahora))).lastrowid

    def reenvios_bot_pendientes(self, limite: int = 50) -> list[dict]:
        return self.consultar("SELECT * FROM reenvios_bot ORDER BY id LIMIT ?", (max(1, int(limite)),))

    def borrar_reenvio_bot(self, reenvio_id: int) -> None:
        with self._conexion() as c:
            c.execute("DELETE FROM reenvios_bot WHERE id = ?", (reenvio_id,))

    def anotar_fallo_reenvio_bot(self, reenvio_id: int, error: str) -> None:
        with self._conexion() as c:
            c.execute("UPDATE reenvios_bot SET intentos = intentos + 1, ultimo_error = ? WHERE id = ?",
                      (str(error)[:300], reenvio_id))

    def tiene_ventana_24h(self, cliente_id: int, ahora: Optional[datetime] = None) -> bool:
        cliente = self.obtener_cliente(cliente_id)
        if not cliente or not cliente["ultimo_mensaje_entrante"]:
            return False
        limite = (ahora or config.ahora_utc()) - timedelta(hours=24)
        return config.desde_iso(cliente["ultimo_mensaje_entrante"]) >= limite

    def listar_clientes_elegibles(self, segmento: Optional[str] = None) -> list[dict]:
        """Solo opt_in = 1 y estado ACTIVO. Opcionalmente filtra por un segmento."""
        sql = "SELECT * FROM clientes WHERE opt_in = 1 AND estado = 'ACTIVO'"
        params: list = []
        if segmento:
            seg = normalizar_segmentos(segmento)
            sql += " AND instr('|' || segmento || '|', ?) > 0"
            params.append(f"|{seg}|")
        sql += " ORDER BY id"
        return self.consultar(sql, params)

    def contar_clientes_por_estado(self) -> dict:
        filas = self.consultar(
            "SELECT estado, opt_in, COUNT(*) AS n FROM clientes GROUP BY estado, opt_in")
        resumen = {"ACTIVO_OPT_IN": 0, "ACTIVO_SIN_OPT_IN": 0, "BAJA": 0, "INVALIDO": 0}
        for f in filas:
            if f["estado"] == "ACTIVO":
                resumen["ACTIVO_OPT_IN" if f["opt_in"] else "ACTIVO_SIN_OPT_IN"] += f["n"]
            else:
                resumen[f["estado"]] += f["n"]
        return resumen

    # -------------------------------------------------------------- campañas
    def crear_campana(self, nombre: str, plantilla: str, oferta: str, vigencia: str,
                      flyer_path: Optional[str] = None, segmento: Optional[str] = None,
                      media_id: Optional[str] = None) -> int:
        seg = normalizar_segmentos(segmento) if segmento else None
        with self._conexion() as c:
            cur = c.execute(
                """INSERT INTO "campañas" (nombre, plantilla, media_id, media_fecha, flyer_path,
                   oferta, vigencia, segmento, fecha_creacion, estado)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'BORRADOR')""",
                (nombre, plantilla, media_id, self._ahora() if media_id else None,
                 flyer_path, oferta, vigencia, seg, self._ahora()),
            )
            return cur.lastrowid

    def obtener_campana(self, campana_id: int) -> Optional[dict]:
        filas = self.consultar('SELECT * FROM "campañas" WHERE id = ?', (campana_id,))
        return filas[0] if filas else None

    def obtener_ultima_campana_por_nombre(self, nombre: str) -> Optional[dict]:
        filas = self.consultar(
            'SELECT * FROM "campañas" WHERE nombre = ? ORDER BY id DESC LIMIT 1', (nombre,))
        return filas[0] if filas else None

    def guardar_media(self, campana_id: int, media_id: str) -> None:
        """El media_id de Meta caduca a los 30 días; por eso guardamos la fecha."""
        with self._conexion() as c:
            c.execute('UPDATE "campañas" SET media_id = ?, media_fecha = ? WHERE id = ?',
                      (media_id, self._ahora(), campana_id))

    def actualizar_estado_campana(self, campana_id: int, estado: str,
                                  motivo: Optional[str] = None) -> None:
        if estado not in ESTADOS_CAMPANA:
            raise ValueError(f"Estado de campaña inválido: {estado}")
        with self._conexion() as c:
            c.execute('UPDATE "campañas" SET estado = ?, motivo_detencion = ? WHERE id = ?',
                      (estado, motivo, campana_id))

    # ---------------------------------------------------------------- envíos
    def crear_envio_pendiente(self, cliente_id: int, campana_id: int,
                              fecha_programada: Optional[str] = None,
                              lote: Optional[int] = None) -> Optional[int]:
        """None si el cliente ya tenía un envío en esa campaña (UNIQUE)."""
        with self._conexion() as c:
            cur = c.execute(
                """INSERT OR IGNORE INTO envios (cliente_id, "campaña_id", estado,
                   fecha_programada, lote, fecha_actualizacion)
                   VALUES (?, ?, 'PENDIENTE', ?, ?, ?)""",
                (cliente_id, campana_id, fecha_programada, lote, self._ahora()),
            )
            return cur.lastrowid if cur.rowcount else None

    def crear_envios_bulk(self, campana_id: int, cliente_ids: Iterable[int]) -> int:
        ahora = self._ahora()
        with self._conexion() as c:
            antes = c.total_changes
            c.executemany(
                """INSERT OR IGNORE INTO envios (cliente_id, "campaña_id", estado, fecha_actualizacion)
                   VALUES (?, ?, 'PENDIENTE', ?)""",
                [(cid, campana_id, ahora) for cid in cliente_ids],
            )
            return c.total_changes - antes

    def programar_envio(self, envio_id: int, fecha_programada: str, lote: int) -> None:
        with self._conexion() as c:
            c.execute(
                """UPDATE envios SET fecha_programada = ?, lote = ?, fecha_actualizacion = ?
                   WHERE id = ? AND estado = 'PENDIENTE'""",
                (fecha_programada, lote, self._ahora(), envio_id),
            )

    def obtener_envio(self, envio_id: int) -> Optional[dict]:
        filas = self.consultar(
            """SELECT e.*, e."campaña_id" AS campana_id, cl.nombre AS cliente_nombre,
                      cl.telefono_e164 AS telefono_e164, cl.opt_in AS cliente_opt_in,
                      cl.estado AS cliente_estado
               FROM envios e JOIN clientes cl ON cl.id = e.cliente_id WHERE e.id = ?""",
            (envio_id,))
        return filas[0] if filas else None

    def listar_envios_pendientes(self, campana_id: int, fecha_programada: Optional[str] = None,
                                 limite: Optional[int] = None) -> list[dict]:
        sql = """SELECT e.*, e."campaña_id" AS campana_id, cl.nombre AS cliente_nombre,
                        cl.telefono_e164 AS telefono_e164, cl.opt_in AS cliente_opt_in,
                        cl.estado AS cliente_estado
                 FROM envios e JOIN clientes cl ON cl.id = e.cliente_id
                 WHERE e."campaña_id" = ? AND e.estado = 'PENDIENTE'"""
        params: list = [campana_id]
        if fecha_programada:
            sql += " AND e.fecha_programada = ?"
            params.append(fecha_programada)
        sql += " ORDER BY e.fecha_programada, e.lote, e.id"
        if limite:
            sql += " LIMIT ?"
            params.append(limite)
        return self.consultar(sql, params)

    def contar_pendientes(self, campana_id: int, fecha_programada: Optional[str] = None) -> int:
        sql = 'SELECT COUNT(*) AS n FROM envios WHERE "campaña_id" = ? AND estado = \'PENDIENTE\''
        params: list = [campana_id]
        if fecha_programada:
            sql += " AND fecha_programada = ?"
            params.append(fecha_programada)
        return self.consultar(sql, params)[0]["n"]

    def proximo_lote_pendiente(self, campana_id: int) -> Optional[dict]:
        filas = self.consultar(
            """SELECT fecha_programada, lote, COUNT(*) AS cantidad FROM envios
               WHERE "campaña_id" = ? AND estado = 'PENDIENTE'
               GROUP BY fecha_programada, lote
               ORDER BY fecha_programada IS NULL, fecha_programada, lote LIMIT 1""",
            (campana_id,))
        return filas[0] if filas else None

    def incrementar_intentos(self, envio_id: int) -> int:
        with self._conexion() as c:
            c.execute("UPDATE envios SET intentos = intentos + 1, fecha_actualizacion = ? WHERE id = ?",
                      (self._ahora(), envio_id))
            return c.execute("SELECT intentos FROM envios WHERE id = ?", (envio_id,)).fetchone()[0]

    def marcar_enviado(self, envio_id: int, message_id: str,
                       ahora: Optional[datetime] = None) -> None:
        ahora_s = self._ahora(ahora)
        with self._conexion() as c:
            c.execute(
                """UPDATE envios SET estado = 'ENVIADO', message_id_meta = ?, fecha_envio = ?,
                   error_code = NULL, error_detalle = NULL, fecha_actualizacion = ? WHERE id = ?""",
                (message_id, ahora_s, ahora_s, envio_id),
            )

    def marcar_fallido(self, envio_id: int, codigo, detalle: str = "") -> None:
        with self._conexion() as c:
            c.execute(
                """UPDATE envios SET estado = 'FALLIDO', error_code = ?, error_detalle = ?,
                   fecha_actualizacion = ? WHERE id = ?""",
                (str(codigo), detalle[:500], self._ahora(), envio_id),
            )

    def marcar_bloqueado(self, envio_id: int, motivo: str, codigo: str = "GUARDIAN") -> None:
        with self._conexion() as c:
            c.execute(
                """UPDATE envios SET estado = 'BLOQUEADO', error_code = ?, error_detalle = ?,
                   fecha_actualizacion = ? WHERE id = ?""",
                (codigo, motivo[:500], self._ahora(), envio_id),
            )

    def actualizar_estado_webhook(self, message_id: str, estado_meta: str,
                                  timestamp_unix: Optional[int] = None,
                                  error_code=None, error_detalle: str = "") -> Optional[dict]:
        """
        Aplica un status de Meta: sent | delivered | read | failed.
        Devuelve {'envio_id', 'campana_id'} o None si el message_id no es nuestro.
        """
        if timestamp_unix:
            ts = config.iso_utc(datetime.fromtimestamp(int(timestamp_unix), tz=config.UTC))
        else:
            ts = self._ahora()
        with self._conexion() as c:
            fila = c.execute(
                'SELECT id, "campaña_id" AS campana_id, fecha_entregado FROM envios WHERE message_id_meta = ?',
                (message_id,)).fetchone()
            if fila is None:
                return None
            envio_id, campana_id = fila["id"], fila["campana_id"]
            if estado_meta == "delivered":
                c.execute("""UPDATE envios SET fecha_entregado = COALESCE(fecha_entregado, ?),
                             fecha_actualizacion = ? WHERE id = ?""", (ts, ts, envio_id))
            elif estado_meta == "read":
                c.execute("""UPDATE envios SET fecha_leido = COALESCE(fecha_leido, ?),
                             fecha_entregado = COALESCE(fecha_entregado, ?),
                             fecha_actualizacion = ? WHERE id = ?""", (ts, ts, ts, envio_id))
            elif estado_meta == "failed":
                if fila["fecha_entregado"] is None:
                    c.execute(
                        """UPDATE envios SET estado = 'NO_ENTREGADO', error_code = ?, error_detalle = ?,
                           fecha_actualizacion = ? WHERE id = ?""",
                        (str(error_code) if error_code is not None else "FAILED",
                         error_detalle[:500], ts, envio_id))
                c.execute(
                    """INSERT INTO log_errores (fecha, "campaña_id", envio_id, codigo, detalle, origen)
                       VALUES (?, ?, ?, ?, ?, 'WEBHOOK')""",
                    (ts, campana_id, envio_id, str(error_code), error_detalle[:500]))
            return {"envio_id": envio_id, "campana_id": campana_id}

    # ------------------------------------------------- errores y freno
    def registrar_error(self, campana_id: Optional[int], envio_id: Optional[int],
                        codigo, detalle: str = "", origen: str = "API") -> None:
        with self._conexion() as c:
            c.execute(
                """INSERT INTO log_errores (fecha, "campaña_id", envio_id, codigo, detalle, origen)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (self._ahora(), campana_id, envio_id, str(codigo), detalle[:500], origen))

    def contar_errores_freno(self, campana_id: int,
                             codigos: Optional[Iterable[int]] = None) -> int:
        """Cuenta cada ocurrencia (incluso reintentadas) de los códigos que activan el freno."""
        lista = [str(c) for c in (codigos or config.CODIGOS_FRENO_EMERGENCIA)]
        marcas = ",".join("?" for _ in lista)
        return self.consultar(
            f'SELECT COUNT(*) AS n FROM log_errores WHERE "campaña_id" = ? AND codigo IN ({marcas})',
            [campana_id, *lista])[0]["n"]

    def tasa_fallos_campana(self, campana_id: int) -> tuple[int, int, float]:
        """(fallos, intentados, tasa). Fallos = FALLIDO + NO_ENTREGADO; intentados = todo lo que salió o falló."""
        fila = self.consultar(
            """SELECT
                 SUM(CASE WHEN estado IN ('FALLIDO', 'NO_ENTREGADO') THEN 1 ELSE 0 END) AS fallos,
                 SUM(CASE WHEN estado IN ('ENVIADO', 'FALLIDO', 'NO_ENTREGADO') THEN 1 ELSE 0 END) AS intentados
               FROM envios WHERE "campaña_id" = ?""", (campana_id,))[0]
        fallos, intentados = fila["fallos"] or 0, fila["intentados"] or 0
        return fallos, intentados, (fallos / intentados if intentados else 0.0)

    # --------------------------------------------- límites y anti-duplicados
    def contar_unicos_dia(self, dt: Optional[datetime] = None) -> int:
        """Personas únicas a las que ya se envió en el día calendario de Lima."""
        inicio, fin = config.limites_dia_local(dt)
        return self.consultar(
            """SELECT COUNT(DISTINCT cliente_id) AS n FROM envios
               WHERE fecha_envio IS NOT NULL AND fecha_envio >= ? AND fecha_envio < ?""",
            (inicio, fin))[0]["n"]

    def contar_unicos_24h(self, dt: Optional[datetime] = None) -> int:
        """Personas únicas en la ventana móvil de 24 h (la que mide Meta)."""
        ahora = dt or config.ahora_utc()
        desde = config.iso_utc(ahora - timedelta(hours=24))
        return self.consultar(
            "SELECT COUNT(DISTINCT cliente_id) AS n FROM envios WHERE fecha_envio IS NOT NULL AND fecha_envio > ?",
            (desde,))[0]["n"]

    def cliente_recibio_oferta_reciente(self, cliente_id: int, oferta: str,
                                        dias: Optional[int] = None,
                                        dt: Optional[datetime] = None) -> bool:
        """True si ya se le envió ESA misma oferta (cualquier plantilla/campaña) dentro de `dias`."""
        dias = max(dias or config.DIAS_SIN_REPETIR_OFERTA, config.DIAS_SIN_REPETIR_PISO)
        desde = config.iso_utc((dt or config.ahora_utc()) - timedelta(days=dias))
        filas = self.consultar(
            """SELECT 1 FROM envios e JOIN "campañas" c ON c.id = e."campaña_id"
               WHERE e.cliente_id = ? AND e.fecha_envio IS NOT NULL AND e.fecha_envio >= ?
                 AND LOWER(TRIM(c.oferta)) = LOWER(TRIM(?)) LIMIT 1""",
            (cliente_id, desde, oferta))
        return bool(filas)

    def cliente_fallo_hoy(self, cliente_id: int, dt: Optional[datetime] = None) -> bool:
        """True si algún envío a este cliente ya falló hoy (no se vuelve a intentar el mismo día)."""
        inicio, fin = config.limites_dia_local(dt)
        filas = self.consultar(
            """SELECT 1 FROM envios WHERE cliente_id = ? AND estado = 'FALLIDO'
               AND fecha_actualizacion >= ? AND fecha_actualizacion < ? LIMIT 1""",
            (cliente_id, inicio, fin))
        return bool(filas)

    # ------------------------------------------------------------ reportes
    def estadisticas_campana(self, campana_id: int) -> dict:
        resumen = {e: 0 for e in ESTADOS_ENVIO}
        for fila in self.consultar(
                'SELECT estado, COUNT(*) AS n FROM envios WHERE "campaña_id" = ? GROUP BY estado',
                (campana_id,)):
            resumen[fila["estado"]] = fila["n"]
        extra = self.consultar(
            """SELECT SUM(CASE WHEN fecha_entregado IS NOT NULL THEN 1 ELSE 0 END) AS entregados,
                      SUM(CASE WHEN fecha_leido IS NOT NULL THEN 1 ELSE 0 END) AS leidos
               FROM envios WHERE "campaña_id" = ?""", (campana_id,))[0]
        resumen["total"] = sum(resumen[e] for e in ESTADOS_ENVIO)
        resumen["entregados"] = extra["entregados"] or 0
        resumen["leidos"] = extra["leidos"] or 0
        return resumen

    def estadisticas_dia(self, dt: Optional[datetime] = None) -> dict:
        inicio, fin = config.limites_dia_local(dt)
        fila = self.consultar(
            """SELECT
                 COUNT(CASE WHEN fecha_envio >= ? AND fecha_envio < ? THEN 1 END) AS enviados_hoy,
                 COUNT(CASE WHEN fecha_entregado >= ? AND fecha_entregado < ? THEN 1 END) AS entregados_hoy,
                 COUNT(CASE WHEN estado = 'FALLIDO' AND fecha_actualizacion >= ? AND fecha_actualizacion < ? THEN 1 END) AS fallidos_hoy,
                 COUNT(CASE WHEN estado = 'BLOQUEADO' AND fecha_actualizacion >= ? AND fecha_actualizacion < ? THEN 1 END) AS bloqueados_hoy
               FROM envios""", (inicio, fin) * 4)[0]
        return fila


if __name__ == "__main__":
    bd = Database()
    print(f"Base de datos lista en: {bd.ruta}")
    print(bd.contar_clientes_por_estado())