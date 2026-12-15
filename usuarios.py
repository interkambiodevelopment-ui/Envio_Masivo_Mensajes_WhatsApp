# -*- coding: utf-8 -*-
"""usuarios.py - Cuentas para entrar a la página (contraseñas guardadas como hash, nunca en texto)."""
from __future__ import annotations

import time
from typing import Optional

from werkzeug.security import check_password_hash, generate_password_hash

from database import Database

MAX_INTENTOS = 5
BLOQUEO_SEG = 15 * 60
MIN_LARGO = 8
METODO = "pbkdf2:sha256:600000"        # disponible en cualquier Python 3.9 del hosting

ESQUEMA = """
CREATE TABLE IF NOT EXISTS usuarios (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    usuario         TEXT NOT NULL UNIQUE COLLATE NOCASE,
    clave_hash      TEXT NOT NULL,
    intentos        INTEGER NOT NULL DEFAULT 0,
    bloqueado_hasta INTEGER NOT NULL DEFAULT 0,
    ultimo_acceso   TEXT
);
"""


class ClaveInvalida(ValueError):
    pass


def _preparar(db: Database) -> None:
    with db._conexion() as c:
        c.executescript(ESQUEMA)


def validar_clave(clave: str) -> None:
    if len(clave) < MIN_LARGO:
        raise ClaveInvalida(f"La contraseña debe tener al menos {MIN_LARGO} caracteres.")


def guardar(db: Database, usuario: str, clave: str) -> str:
    """Crea el usuario o le cambia la contraseña. Devuelve CREADO o ACTUALIZADO."""
    usuario = usuario.strip()
    if not usuario or len(usuario) > 40 or any(ch.isspace() for ch in usuario):
        raise ClaveInvalida("El usuario no puede estar vacío ni tener espacios.")
    validar_clave(clave)
    _preparar(db)
    hash_ = generate_password_hash(clave, method=METODO)
    with db._conexion() as c:
        existe = c.execute("SELECT id FROM usuarios WHERE usuario = ?", (usuario,)).fetchone()
        if existe:
            c.execute("UPDATE usuarios SET clave_hash = ?, intentos = 0, bloqueado_hasta = 0 WHERE id = ?",
                      (hash_, existe["id"]))
            return "ACTUALIZADO"
        c.execute("INSERT INTO usuarios (usuario, clave_hash) VALUES (?, ?)", (usuario, hash_))
        return "CREADO"


def hay_usuarios(db: Database) -> bool:
    _preparar(db)
    return bool(db.consultar("SELECT 1 FROM usuarios LIMIT 1"))


def comprobar(db: Database, usuario: str, clave: str) -> tuple[Optional[str], str]:
    """(nombre del usuario o None, mensaje de error). Bloquea 15 min tras 5 fallos seguidos."""
    _preparar(db)
    filas = db.consultar("SELECT * FROM usuarios WHERE usuario = ?", (usuario.strip(),))
    ahora = int(time.time())
    if not filas:
        check_password_hash(generate_password_hash("x", method=METODO), clave)   # mismo tiempo de respuesta
        return None, "Usuario o contraseña incorrectos."
    u = filas[0]
    if u["bloqueado_hasta"] > ahora:
        return None, f"Demasiados intentos. Vuelve a intentar en {(u['bloqueado_hasta'] - ahora) // 60 + 1} minutos."
    with db._conexion() as c:
        if check_password_hash(u["clave_hash"], clave):
            c.execute("UPDATE usuarios SET intentos = 0, bloqueado_hasta = 0, ultimo_acceso = ? WHERE id = ?",
                      (db._ahora(), u["id"]))
            return u["usuario"], ""
        intentos = u["intentos"] + 1
        bloqueo = ahora + BLOQUEO_SEG if intentos >= MAX_INTENTOS else 0
        c.execute("UPDATE usuarios SET intentos = ?, bloqueado_hasta = ? WHERE id = ?",
                  (0 if bloqueo else intentos, bloqueo, u["id"]))
    return None, "Usuario o contraseña incorrectos."


def borrar(db: Database, usuario: str) -> bool:
    _preparar(db)
    with db._conexion() as c:
        return c.execute("DELETE FROM usuarios WHERE usuario = ?", (usuario,)).rowcount > 0


def listar(db: Database) -> list[dict]:
    _preparar(db)
    return db.consultar("SELECT usuario, ultimo_acceso FROM usuarios ORDER BY usuario")
