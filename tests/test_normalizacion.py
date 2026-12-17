# -*- coding: utf-8 -*-
import unittest

import _comun  # noqa: F401  (ajusta sys.path)
from importer import TelefonoInvalido, normalizar_telefono, parse_opt_in, revisar_nombre
from templates import NOMBRE_FALLBACK, nombre_para_saludo


class TestNormalizarTelefono(unittest.TestCase):
    def test_formatos_validos_dan_e164(self):
        casos = {
            "987654321": "+51987654321",
            "+51987654321": "+51987654321",
            "+51 987 654 321": "+51987654321",
            "51987654321": "+51987654321",
            "0051987654321": "+51987654321",
            "987-654-321": "+51987654321",
            " 987 654 321 ": "+51987654321",
            "987654321.0": "+51987654321",        # Excel agrega .0
            "9.87654321E+8": "+51987654321",      # notación científica SIN pérdida de dígitos
            912345678: "+51912345678",            # número entero
        }
        for entrada, esperado in casos.items():
            with self.subTest(entrada=entrada):
                self.assertEqual(normalizar_telefono(entrada), esperado)

    def test_es_idempotente(self):
        una_vez = normalizar_telefono("987 654 321")
        self.assertEqual(normalizar_telefono(una_vez), una_vez)

    def test_invalidos_se_rechazan_con_su_motivo(self):
        casos = {
            "": "VACIO",
            None: "VACIO",
            "   ": "VACIO",
            "abc": "CARACTERES_INVALIDOS",
            "98765432a": "CARACTERES_INVALIDOS",
            "12345": "LONGITUD_INVALIDA",
            "98765432": "LONGITUD_INVALIDA",       # 8 dígitos
            "9876543210": "LONGITUD_INVALIDA",     # 10 dígitos
            "012345678": "TELEFONO_FIJO",
            "812345678": "NO_ES_CELULAR",
            "999999999": "NUMERO_FALSO",
            "+1 555 123 4567": "NO_PERUANO",
            "+34 612 345 678": "NO_PERUANO",
            "5491112345678": "NO_PERUANO",
            "9.8765E+08": "NOTACION_CIENTIFICA",   # Excel ya redondeó: no se adivina
        }
        for entrada, motivo in casos.items():
            with self.subTest(entrada=entrada):
                with self.assertRaises(TelefonoInvalido) as ctx:
                    normalizar_telefono(entrada)
                self.assertEqual(ctx.exception.motivo, motivo)


class TestCopiadoDeWhatsApp(unittest.TestCase):
    def test_caracteres_invisibles_no_rechazan_el_celular(self):
        for entrada in ("\u202a962 349 990\u202c", "\u200e+51 962 349 990", "962\u00a0349\u00a0990",
                        "\ufeff962349990", "962\u200b349990"):
            with self.subTest(entrada=repr(entrada)):
                self.assertEqual(normalizar_telefono(entrada), "+51962349990")


class TestOptIn(unittest.TestCase):
    def test_valores_afirmativos(self):
        for valor in ("TRUE", "true", "1", "SI", "Sí", "si", "yes", "x"):
            with self.subTest(valor=valor):
                self.assertTrue(parse_opt_in(valor))

    def test_negativos_y_vacio_no_dan_consentimiento(self):
        for valor in ("FALSE", "false", "0", "NO", "no", "", None, "   ", "BAJA", "STOP"):
            with self.subTest(valor=valor):
                self.assertFalse(parse_opt_in(valor))

    def test_valor_ilegible_se_rechaza(self):
        for valor in ("quizás", "tal vez", "2", "talvez"):
            with self.subTest(valor=valor):
                with self.assertRaises(ValueError):
                    parse_opt_in(valor)


class TestNombreParaSaludo(unittest.TestCase):
    def test_toma_primer_nombre_y_capitaliza(self):
        self.assertEqual(nombre_para_saludo("MARÍA DEL CARMEN López"), "María")
        self.assertEqual(nombre_para_saludo("  carlos   huamán "), "Carlos")

    def test_quita_titulos(self):
        self.assertEqual(nombre_para_saludo("Prof. juan Pérez"), "Juan")
        self.assertEqual(nombre_para_saludo("Profesora Lucía"), "Lucía")

    def test_sin_nombre_usa_saludo_generico(self):
        for valor in ("", None, "   ", "😀😀", "de la Cruz", "J", "Cliente", "cliente online", "CLIENTE 2"):
            with self.subTest(valor=valor):
                self.assertEqual(nombre_para_saludo(valor), NOMBRE_FALLBACK)
        self.assertEqual(NOMBRE_FALLBACK, "👋")                     # Meta no acepta el nombre vacío

    def test_quita_la_palabra_cliente_y_usa_el_nombre(self):
        for valor, saludo in (("Zumina Cliente", "Zumina"), ("Cliente Zoé González", "Zoé"),
                              ("Karen Ventura Cliente", "Karen"), ("CLIENTE: mili cruz", "Mili"),
                              ("Contacto Fabrizio", "Fabrizio"), ("Cleme Ysabela - Cliente Online", "Cleme"),
                              ("Yassmily Cliente Online", "Yassmily")):
            with self.subTest(valor=valor):
                self.assertEqual(nombre_para_saludo(valor), saludo)
                self.assertEqual(revisar_nombre(valor), "")         # ya no pide revisar la fila

    def test_empresas_siguen_sin_nombre(self):
        for valor in ("Librería El Sol", "Familia Pérez", "Tienda Ana cliente", "Tienda online"):
            with self.subTest(valor=valor):
                self.assertEqual(nombre_para_saludo(valor), NOMBRE_FALLBACK)


if __name__ == "__main__":
    unittest.main()