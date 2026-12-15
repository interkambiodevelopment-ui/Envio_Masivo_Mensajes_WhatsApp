# -*- coding: utf-8 -*-
"""Punto de entrada para cPanel > Setup Python App: la página y el webhook de Meta (/meta/webhook)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config  # noqa: E402
import interfaz  # noqa: E402

config.configurar_logging()
application = interfaz.aplicacion_completa()
