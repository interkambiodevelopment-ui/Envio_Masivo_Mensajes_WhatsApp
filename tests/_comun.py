# -*- coding: utf-8 -*-
"""Utilidades compartidas por los tests (este archivo no es un test)."""
import sys
from datetime import datetime, time
from pathlib import Path
from unittest import mock

RAIZ = Path(__file__).resolve().parents[1]
if str(RAIZ) not in sys.path:
    sys.path.insert(0, str(RAIZ))

import config  # noqa: E402
from database import Database  # noqa: E402

# Viernes 27/11/2026, 11:00 hora de Lima: dentro del horario permitido, para tests deterministas.
AHORA = datetime(2026, 11, 27, 11, 0, tzinfo=config.TZ)

OFERTA = "2x1 en cuentos infantiles"
VIGENCIA = "el domingo 29 de noviembre"


def fijar_valores_por_defecto(test) -> None:
    """Los tests no dependen de tu .env: fijan los valores oficiales del proyecto."""
    valores = {
        "MAX_POR_DIA": 180, "LIMITE_ROLLING_24H": 199,
        "HORARIO_INICIO": time(9, 0), "HORARIO_FIN": time(19, 0),
        "DIAS_SIN_REPETIR_OFERTA": 7, "MIN_ENVIOS_PARA_TASA": 10,
        "UMBRAL_FALLOS": 0.10, "MAX_ERRORES_FRENO": 3, "TAMANO_LOTE": 45,
        "MODO_SERVIDOR": False,
        # Sin reenvío al chatbot salvo en las pruebas que lo activan: ningún test hace un POST de verdad.
        "VENTANA_BAJA_AMPLIA_HORAS": 72, "BOT_REENVIO_URL": "", "BOT_REENVIO_SECRETO": "",
        "DELAY_MIN_SEG": 45, "DELAY_MAX_SEG": 120, "PAUSA_MINUTOS": 15, "PAUSA_CADA_N": 45,
    }
    for nombre, valor in valores.items():
        parche = mock.patch.object(config, nombre, valor)
        parche.start()
        test.addCleanup(parche.stop)


def nueva_bd() -> Database:
    return Database(":memory:")


def telefono_falso(i: int) -> str:
    """+5190 + 7 dígitos: formato válido y único por cada i."""
    return f"+5190{i:07d}"


def crear_cliente(db, nombre, telefono, opt_in=True, segmento="") -> dict:
    db.upsert_cliente(nombre, telefono, opt_in, segmento)
    return db.obtener_cliente_por_telefono(telefono)


def crear_campana(db, plantilla="plantilla_oferta_gusanito", oferta=OFERTA,
                  vigencia=VIGENCIA, nombre="campana_prueba", segmento=None) -> dict:
    campana_id = db.crear_campana(nombre, plantilla, oferta, vigencia, flyer_path=None,
                                  segmento=segmento, media_id="MEDIA_PRUEBA")
    return db.obtener_campana(campana_id)


def registrar_envio_enviado(db, cliente, campana, cuando, message_id=None) -> int:
    envio_id = db.crear_envio_pendiente(cliente["id"], campana["id"])
    db.marcar_enviado(envio_id, message_id or f"wamid.{envio_id}", cuando)
    return envio_id