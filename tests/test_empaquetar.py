# -*- coding: utf-8 -*-
"""El zip para el hosting debe llevar todos los módulos del proyecto que usa la app."""
import sys
import unittest
from pathlib import Path

import empaquetar


class TestEmpaquetar(unittest.TestCase):
    def test_el_zip_lleva_todos_los_modulos_que_importa_la_app(self):
        import interfaz, reenvio_bot, trabajador, webhook_server  # noqa: F401  (lo que carga el hosting)
        raiz = empaquetar.RAIZ
        propios = {
            Path(m.__file__).name
            for m in list(sys.modules.values())
            if getattr(m, "__file__", None) and Path(m.__file__).resolve().parent == raiz
        }
        propios.discard("empaquetar.py")
        faltan = sorted(propios - set(empaquetar.ARCHIVOS))
        self.assertEqual(faltan, [], f"Agregar a empaquetar.ARCHIVOS: {faltan}")


if __name__ == "__main__":
    unittest.main()
