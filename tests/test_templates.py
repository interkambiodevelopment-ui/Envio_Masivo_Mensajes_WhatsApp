# -*- coding: utf-8 -*-
import unittest

import _comun  # noqa: F401
import config
import templates


class TestPlantillas(unittest.TestCase):
    def test_las_tres_plantillas_cumplen_las_reglas_de_meta(self):
        self.assertEqual(templates.validar_todas(), {})
        self.assertEqual(set(templates.PLANTILLAS), set(config.PLANTILLAS_PERMITIDAS))

    def test_regla_de_7_dias_por_plantilla(self):
        self.assertTrue(templates.PLANTILLAS["plantilla_oferta_gusanito"].aplica_regla_7_dias)
        self.assertTrue(templates.PLANTILLAS["plantilla_nuevo_ingreso"].aplica_regla_7_dias)
        self.assertFalse(templates.PLANTILLAS["plantilla_recordatorio_oferta"].aplica_regla_7_dias)

    def test_json_para_meta_tiene_header_imagen_body_footer_y_botones(self):
        for nombre in templates.PLANTILLAS:
            with self.subTest(plantilla=nombre):
                p = templates.construir_payload(nombre, "HANDLE_EJEMPLO")
                self.assertEqual(p["category"], "MARKETING")
                self.assertEqual(p["name"], nombre)
                tipos = [c["type"] for c in p["components"]]
                d = templates.PLANTILLAS[nombre]
                self.assertEqual(tipos, ["HEADER", "BODY", "FOOTER", "BUTTONS"] if d.imagen
                                 else ["BODY", "FOOTER", "BUTTONS"])
                if d.imagen:
                    header = p["components"][0]
                    self.assertEqual(header["format"], "IMAGE")
                    self.assertEqual(header["example"]["header_handle"], ["HANDLE_EJEMPLO"])
                body, footer, botones = p["components"][-3:]
                self.assertEqual(len(body["example"]["body_text"][0]), 3)
                self.assertIn("STOP", footer["text"])
                self.assertEqual([b["text"] for b in botones["buttons"]],
                                 list(templates.PLANTILLAS[nombre].botones))
                self.assertIn("No recibir más", [b["text"] for b in botones["buttons"]])

    def test_payloads_de_botones(self):
        self.assertEqual(templates.payloads_botones(),
                         [config.PAYLOAD_VER_OFERTA, config.PAYLOAD_NO_RECIBIR])
        self.assertEqual(templates.payloads_botones("plantilla_oferta_gusanito_v2"), [config.PAYLOAD_NO_RECIBIR])
        self.assertIn("plantilla_oferta_gusanito_v2", config.PLANTILLAS_PERMITIDAS)

    def test_variables_y_texto_final(self):
        variables = templates.armar_variables("MARÍA LÓPEZ", "2x1 en cuentos infantiles",
                                              "el domingo 29 de noviembre")
        self.assertEqual(variables, ["María", "2x1 en cuentos infantiles", "el domingo 29 de noviembre"])
        texto = templates.renderizar_body("plantilla_oferta_gusanito", variables)
        self.assertIn("Hola María", texto)
        self.assertIn("2x1 en cuentos infantiles", texto)
        self.assertIn("el domingo 29 de noviembre", texto)
        self.assertNotIn("{{", texto)

    def test_variables_invalidas_se_rechazan(self):
        for valor in ("", "   ", "x" * 121, "hola {{1}}"):
            with self.subTest(valor=valor):
                with self.assertRaises(templates.PlantillaError):
                    templates.limpiar_variable(valor, "oferta")

    def test_saltos_de_linea_se_convierten_en_espacios(self):
        self.assertEqual(templates.limpiar_variable("2x1\nen   cuentos", "oferta"), "2x1 en cuentos")

    def test_cantidad_de_variables_incorrecta_falla(self):
        with self.assertRaises(templates.PlantillaError):
            templates.renderizar_body("plantilla_oferta_gusanito", ["solo una"])


if __name__ == "__main__":
    unittest.main()