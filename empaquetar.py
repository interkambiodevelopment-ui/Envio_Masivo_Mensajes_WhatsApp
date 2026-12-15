# -*- coding: utf-8 -*-
"""
empaquetar.py - Arma gusanito_para_hosting.zip con lo necesario para subirlo a cPanel.

    py empaquetar.py              # programa + flyers (para actualizar el código)
    py empaquetar.py --con-datos  # además gusanito.db (solo la primera vez, al mudarte al hosting)

Nunca incluye .env (tiene las claves de Meta): ese archivo se crea a mano en el servidor.
Tampoco incluye copias de seguridad, registros, ni las listas de clientes importadas.
"""
from __future__ import annotations

import argparse
import sqlite3
import tempfile
import zipfile
from pathlib import Path

RAIZ = Path(__file__).resolve().parent
DESTINO = RAIZ / "gusanito_para_hosting.zip"

ARCHIVOS = [
    "passenger_wsgi.py", "interfaz.py", "trabajador.py", "usuarios.py", "main.py", "config.py",
    "database.py", "sender_agent.py", "scheduler_agent.py", "guardian_agent.py", "whatsapp_client.py",
    "webhook_server.py", "reenvio_bot.py", "templates.py", "importer.py", "dashboard.py", "progreso.py", "tarea.sh", "requirements.txt",
    ".env.example", "INSTALAR_CPANEL.md", "README.md",
]
CARPETAS = ["web", "flyers"]
NUNCA = {".env", "__pycache__"}


def armar(con_datos: bool) -> Path:
    with zipfile.ZipFile(DESTINO, "w", zipfile.ZIP_DEFLATED) as z:
        for nombre in ARCHIVOS:
            z.write(RAIZ / nombre, nombre)
        for carpeta in CARPETAS:
            for ruta in sorted((RAIZ / carpeta).rglob("*")):
                if ruta.is_file() and not (NUNCA & set(ruta.relative_to(RAIZ).parts)):
                    z.write(ruta, ruta.relative_to(RAIZ).as_posix())
        if con_datos:
            with tempfile.TemporaryDirectory() as tmp:
                copia = Path(tmp) / "gusanito.db"
                origen, destino = sqlite3.connect(RAIZ / "gusanito.db"), sqlite3.connect(copia)
                try:
                    origen.backup(destino)          # copia coherente aunque la base esté abierta
                finally:
                    destino.close()
                    origen.close()
                z.write(copia, "gusanito.db")
    return DESTINO


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--con-datos", action="store_true", help="incluir gusanito.db (clientes e historial)")
    args = p.parse_args()
    ruta = armar(args.con_datos)
    with zipfile.ZipFile(ruta) as z:
        nombres = z.namelist()
    assert ".env" not in nombres
    print(f"Listo: {ruta.name} ({len(nombres)} archivos{', con la base de datos' if args.con_datos else ''}).")
    print("Súbelo a la carpeta envios del hosting y descomprímelo ahí (ver INSTALAR_CPANEL.md).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
