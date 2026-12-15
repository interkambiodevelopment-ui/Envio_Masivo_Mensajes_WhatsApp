# -*- coding: utf-8 -*-
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from _comun import (AHORA, OFERTA, crear_campana, crear_cliente, fijar_valores_por_defecto,
                    nueva_bd, registrar_envio_enviado, telefono_falso)
import config
import importer
from guardian_agent import BLOQUEAR, ENVIAR, Guardian

CABECERA = "nombre,telefono,opt_in,fecha_optin,segmento\n"


class TestImportacionSinDuplicados(unittest.TestCase):
    def _importar(self, filas: str, db=None):
        db = db or nueva_bd()
        with tempfile.TemporaryDirectory() as tmp:
            ruta = Path(tmp) / "clientes.csv"
            ruta.write_text(CABECERA + filas, encoding="utf-8")
            with mock.patch.object(config, "CARPETA_DATOS", Path(tmp)):
                res = importer.importar(ruta, db=db, aplicar=True)
        return res, db

    def test_mismo_numero_en_tres_formatos_es_un_solo_cliente(self):
        filas = ("María,987654321,TRUE,,padres_compraron\n"
                 "Maria Lopez,+51 987 654 321,TRUE,,oferta_flyer\n"
                 "MARIA,51987654321,TRUE,,\n")
        res, db = self._importar(filas)
        self.assertEqual(res.total_filas, 3)
        self.assertEqual(res.unicos_validos, 1)
        self.assertEqual(res.duplicados, 2)
        self.assertEqual(res.rechazados, 0)
        clientes = db.listar_clientes_elegibles()
        self.assertEqual(len(clientes), 1)
        self.assertEqual(clientes[0]["telefono_e164"], "+51987654321")
        self.assertEqual(clientes[0]["segmento"], "padres_compraron|oferta_flyer")

    def test_conflicto_de_opt_in_gana_false(self):
        ordenes = {
            "TRUE y luego FALSE": "Ana,987654321,TRUE,,\nAna,987654321,FALSE,,\n",
            "FALSE y luego TRUE": "Ana,987654321,FALSE,,\nAna,987654321,TRUE,,\n",
        }
        for nombre, filas in ordenes.items():
            with self.subTest(caso=nombre):
                res, db = self._importar(filas)
                self.assertEqual(res.duplicados, 1)
                self.assertEqual(res.con_opt_in, 0)
                self.assertEqual(db.listar_clientes_elegibles(), [])
                self.assertEqual(db.obtener_cliente_por_telefono("+51987654321")["opt_in"], 0)

    def test_filas_invalidas_se_rechazan_y_quedan_en_el_log(self):
        filas = ("Ana,987654321.0,TRUE,,profesores\n"
                 "Beto,abc,TRUE,,profesores\n"
                 "Carla,12345,TRUE,,profesores\n"
                 "Dina,923456789,quizas,,profesores\n"
                 "Eva,934567891,TRUE,,segmento_inexistente\n")
        res, db = self._importar(filas)
        self.assertEqual(res.unicos_validos, 2)       # Eva entra igual, sin la lista que no existe
        self.assertEqual(res.rechazados, 3)
        motivos = sorted(f["motivo"] for f in res.log_filas if f["tipo"] == "RECHAZADO")
        self.assertEqual(motivos, ["CARACTERES_INVALIDOS", "LONGITUD_INVALIDA", "OPT_IN_INVALIDO"])
        avisos = [f["motivo"] for f in res.log_filas if f["tipo"] == "ADVERTENCIA"]
        self.assertEqual(avisos, ["LISTA_DESCONOCIDA"])

    def test_la_lista_elegida_en_la_pagina_manda_sobre_la_columna(self):
        db = nueva_bd()
        clave = db.crear_lista("Pruebita")
        with tempfile.TemporaryDirectory() as tmp:
            ruta = Path(tmp) / "clientes.csv"
            ruta.write_text(CABECERA + "Ana,987654321,SI,,clientes_nuevos\nBeto,923456789,SI,,no_existe\n",
                            encoding="utf-8")
            with mock.patch.object(config, "CARPETA_DATOS", Path(tmp)):
                res = importer.importar(ruta, db=db, aplicar=True, lista=clave)
        self.assertEqual((res.unicos_validos, res.rechazados), (2, 0))
        self.assertFalse([f for f in res.log_filas if f["tipo"] == "ADVERTENCIA"])
        for tel in ("+51987654321", "+51923456789"):
            self.assertEqual(db.obtener_cliente_por_telefono(tel)["segmento"], clave)

    def test_lista_por_nombre_visible_sin_tildes_ni_mayusculas(self):
        db = nueva_bd()
        clave = db.crear_lista("Pruebita Navideña")
        res, db = self._importar("Ana,987654321,SI,,pruebita navidena; Clientes Nuevos\n", db=db)
        self.assertEqual(res.rechazados, 0)
        cliente = db.obtener_cliente_por_telefono("+51987654321")
        self.assertEqual(cliente["segmento"].split("|"), [clave, "clientes_nuevos"])

    def test_opt_in_vacio_se_guarda_pero_nunca_es_elegible(self):
        res, db = self._importar("Ana,987654321,,,padres_compraron\n")
        self.assertEqual(res.sin_opt_in, 1)
        self.assertEqual(db.listar_clientes_elegibles(), [])
        self.assertIsNotNone(db.obtener_cliente_por_telefono("+51987654321"))

    def test_reimportar_el_mismo_archivo_no_duplica(self):
        filas = "Ana,987654321,TRUE,,padres_compraron\n"
        _, db = self._importar(filas)
        res2, _ = self._importar(filas, db=db)
        self.assertEqual(res2.nuevos, 0)
        self.assertEqual(res2.actualizados, 1)
        self.assertEqual(db.consultar("SELECT COUNT(*) AS n FROM clientes")[0]["n"], 1)

    def test_cliente_en_baja_no_se_reactiva_al_reimportar(self):
        filas = "Ana,987654321,TRUE,,padres_compraron\n"
        _, db = self._importar(filas)
        db.marcar_opt_out("+51987654321", "STOP")
        res2, _ = self._importar(filas, db=db)
        self.assertEqual(res2.bajas_respetadas, 1)
        cliente = db.obtener_cliente_por_telefono("+51987654321")
        self.assertEqual(cliente["opt_in"], 0)
        self.assertEqual(cliente["estado"], "BAJA")
        self.assertEqual(db.listar_clientes_elegibles(), [])


class TestBajaYUnicidad(unittest.TestCase):
    def setUp(self):
        fijar_valores_por_defecto(self)
        self.db = nueva_bd()

    def test_un_cliente_tiene_un_solo_envio_por_campana(self):
        cliente = crear_cliente(self.db, "Ana", telefono_falso(1))
        campana = crear_campana(self.db)
        self.assertIsNotNone(self.db.crear_envio_pendiente(cliente["id"], campana["id"]))
        self.assertIsNone(self.db.crear_envio_pendiente(cliente["id"], campana["id"]))

    def test_baja_bloquea_envios_pendientes(self):
        cliente = crear_cliente(self.db, "Ana", telefono_falso(1))
        campana = crear_campana(self.db)
        envio_id = self.db.crear_envio_pendiente(cliente["id"], campana["id"])
        resultado = self.db.marcar_opt_out(cliente["telefono_e164"], "STOP")
        self.assertEqual(resultado["envios_bloqueados"], 1)
        envio = self.db.obtener_envio(envio_id)
        self.assertEqual(envio["estado"], "BLOQUEADO")
        self.assertEqual(envio["error_code"], "OPT_OUT")
        veredicto = Guardian(self.db).verificar_cliente(
            self.db.obtener_cliente(cliente["id"]), campana, AHORA)
        self.assertEqual((veredicto.accion, veredicto.codigo), (BLOQUEAR, "OPT_OUT"))

    def test_baja_de_numero_desconocido_se_respeta_en_importaciones_futuras(self):
        resultado = self.db.marcar_opt_out("+51912345678", "BAJA")
        self.assertTrue(resultado["nuevo"])
        self.assertEqual(self.db.upsert_cliente("Ana", "+51912345678", True, ""), "BAJA_RESPETADA")
        self.assertEqual(self.db.listar_clientes_elegibles(), [])


class TestReglaSieteDias(unittest.TestCase):
    """Regla 8: la misma oferta no se repite en 7 días (recordatorio incluido en el conteo)."""

    def setUp(self):
        fijar_valores_por_defecto(self)
        self.db = nueva_bd()
        self.guardian = Guardian(self.db)
        self.cliente = crear_cliente(self.db, "Ana", telefono_falso(1))

    def _enviada_hace_2_dias(self, plantilla="plantilla_oferta_gusanito", oferta=OFERTA):
        previa = crear_campana(self.db, plantilla=plantilla, oferta=oferta, nombre="previa")
        registrar_envio_enviado(self.db, self.cliente, previa, AHORA - timedelta(days=2))

    def test_misma_oferta_dentro_de_7_dias_se_bloquea(self):
        self._enviada_hace_2_dias()
        nueva = crear_campana(self.db, nombre="nueva")
        v = self.guardian.verificar_cliente(self.cliente, nueva, AHORA)
        self.assertEqual((v.accion, v.codigo), (BLOQUEAR, "OFERTA_REPETIDA_7D"))

    def test_nuevo_ingreso_con_la_misma_oferta_tambien_se_bloquea(self):
        self._enviada_hace_2_dias()
        nueva = crear_campana(self.db, plantilla="plantilla_nuevo_ingreso", nombre="nueva")
        v = self.guardian.verificar_cliente(self.cliente, nueva, AHORA)
        self.assertEqual(v.codigo, "OFERTA_REPETIDA_7D")

    def test_oferta_distinta_si_pasa(self):
        self._enviada_hace_2_dias()
        otra = crear_campana(self.db, oferta="15% dscto en libros de lectura", nombre="otra")
        self.assertEqual(self.guardian.verificar_cliente(self.cliente, otra, AHORA).accion, ENVIAR)

    def test_comparacion_ignora_mayusculas_y_espacios_en_los_bordes(self):
        self._enviada_hace_2_dias()
        igual = crear_campana(self.db, oferta="  2X1 EN CUENTOS INFANTILES ", nombre="igual")
        self.assertEqual(self.guardian.verificar_cliente(self.cliente, igual, AHORA).codigo,
                         "OFERTA_REPETIDA_7D")

    def test_pasados_los_7_dias_ya_se_puede_repetir(self):
        self._enviada_hace_2_dias()
        nueva = crear_campana(self.db, nombre="nueva")
        despues = AHORA + timedelta(days=config.DIAS_SIN_REPETIR_OFERTA)
        self.assertEqual(self.guardian.verificar_cliente(self.cliente, nueva, despues).accion, ENVIAR)

    def test_recordatorio_se_permite_aunque_la_oferta_salio_hace_menos_de_7_dias(self):
        self._enviada_hace_2_dias()
        recordatorio = crear_campana(self.db, plantilla="plantilla_recordatorio_oferta",
                                     nombre="recordatorio")
        self.assertEqual(self.guardian.verificar_cliente(self.cliente, recordatorio, AHORA).accion, ENVIAR)

    def test_recordatorio_sale_una_sola_vez_por_cliente_y_campana(self):
        self._enviada_hace_2_dias()
        recordatorio = crear_campana(self.db, plantilla="plantilla_recordatorio_oferta",
                                     nombre="recordatorio")
        registrar_envio_enviado(self.db, self.cliente, recordatorio, AHORA)
        v = self.guardian.verificar_cliente(self.cliente, recordatorio, AHORA)
        self.assertEqual((v.accion, v.codigo), (BLOQUEAR, "YA_ENVIADO_EN_CAMPANA"))

    def test_un_recordatorio_previo_cuenta_como_oferta_ya_enviada(self):
        self._enviada_hace_2_dias(plantilla="plantilla_recordatorio_oferta")
        nueva = crear_campana(self.db, nombre="nueva_oferta")
        v = self.guardian.verificar_cliente(self.cliente, nueva, AHORA)
        self.assertEqual((v.accion, v.codigo), (BLOQUEAR, "OFERTA_REPETIDA_7D"))

    def test_sin_opt_in_nunca_pasa(self):
        sin = crear_cliente(self.db, "Beto", telefono_falso(2), opt_in=False)
        v = self.guardian.verificar_cliente(sin, crear_campana(self.db), AHORA)
        self.assertEqual((v.accion, v.codigo), (BLOQUEAR, "SIN_OPT_IN"))


if __name__ == "__main__":
    unittest.main()