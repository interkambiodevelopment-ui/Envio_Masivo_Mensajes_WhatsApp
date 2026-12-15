# -*- coding: utf-8 -*-
import unittest
from datetime import datetime, timedelta
from unittest import mock

from _comun import (AHORA, crear_campana, crear_cliente, fijar_valores_por_defecto, nueva_bd,
                    registrar_envio_enviado, telefono_falso)
import config
from guardian_agent import (DETENER_CAMPANA, DETENER_DIA, OMITIR, Guardian)


class TestHorario(unittest.TestCase):
    def setUp(self):
        fijar_valores_por_defecto(self)

    def test_solo_de_9_a_19_hora_de_lima(self):
        def lima(h, m):
            return datetime(2026, 11, 27, h, m, tzinfo=config.TZ)
        self.assertFalse(config.en_horario_permitido(lima(8, 59)))
        self.assertTrue(config.en_horario_permitido(lima(9, 0)))
        self.assertTrue(config.en_horario_permitido(lima(18, 59)))
        self.assertFalse(config.en_horario_permitido(lima(19, 0)))
        self.assertFalse(config.en_horario_permitido(lima(23, 30)))

    def test_el_guardian_detiene_el_dia_fuera_de_horario(self):
        db = nueva_bd()
        cliente = crear_cliente(db, "Ana", telefono_falso(1))
        campana = crear_campana(db)
        envio = db.obtener_envio(db.crear_envio_pendiente(cliente["id"], campana["id"]))
        de_noche = datetime(2026, 11, 27, 21, 0, tzinfo=config.TZ)
        v = Guardian(db).verificar(envio, de_noche)
        self.assertEqual((v.accion, v.codigo), (DETENER_DIA, "FUERA_HORARIO"))


class TestCupos(unittest.TestCase):
    def setUp(self):
        fijar_valores_por_defecto(self)
        self.db = nueva_bd()

    def test_una_persona_cuenta_una_sola_vez_aunque_reciba_dos_campanas(self):
        cliente = crear_cliente(self.db, "Ana", telefono_falso(1))
        c1 = crear_campana(self.db, nombre="c1")
        c2 = crear_campana(self.db, oferta="otra oferta", nombre="c2")
        registrar_envio_enviado(self.db, cliente, c1, AHORA)
        registrar_envio_enviado(self.db, cliente, c2, AHORA + timedelta(minutes=5))
        self.assertEqual(self.db.contar_unicos_dia(AHORA), 1)

    def test_el_conteo_diario_ignora_otros_dias(self):
        c = crear_campana(self.db)
        hoy = crear_cliente(self.db, "Hoy", telefono_falso(1))
        antes = crear_cliente(self.db, "Antes", telefono_falso(2))
        registrar_envio_enviado(self.db, hoy, c, AHORA)
        registrar_envio_enviado(self.db, antes, c, AHORA - timedelta(days=2))
        self.assertEqual(self.db.contar_unicos_dia(AHORA), 1)

    def test_ventana_movil_de_24_horas(self):
        c = crear_campana(self.db)
        dentro = crear_cliente(self.db, "Dentro", telefono_falso(1))
        fuera = crear_cliente(self.db, "Fuera", telefono_falso(2))
        registrar_envio_enviado(self.db, dentro, c, AHORA - timedelta(hours=23))
        registrar_envio_enviado(self.db, fuera, c, AHORA - timedelta(hours=25))
        self.assertEqual(self.db.contar_unicos_24h(AHORA), 1)

    def test_cupo_restante_descuenta_lo_enviado(self):
        c = crear_campana(self.db)
        for i in range(1, 4):
            registrar_envio_enviado(self.db, crear_cliente(self.db, f"C{i}", telefono_falso(i)), c, AHORA)
        cupo = Guardian(self.db).cupo_restante(AHORA)
        self.assertEqual(cupo["dia"], config.MAX_POR_DIA - 3)
        self.assertEqual(cupo["rolling_24h"], config.LIMITE_ROLLING_24H - 3)
        self.assertEqual(cupo["efectivo"], config.MAX_POR_DIA - 3)

    def test_al_llegar_al_tope_diario_se_detiene_el_dia(self):
        c = crear_campana(self.db)
        for i in (1, 2):
            registrar_envio_enviado(self.db, crear_cliente(self.db, f"C{i}", telefono_falso(i)), c, AHORA)
        tercero = crear_cliente(self.db, "C3", telefono_falso(3))
        envio = self.db.obtener_envio(self.db.crear_envio_pendiente(tercero["id"], c["id"]))
        with mock.patch.object(config, "MAX_POR_DIA", 2):
            v = Guardian(self.db).verificar(envio, AHORA)
        self.assertEqual((v.accion, v.codigo), (DETENER_DIA, "LIMITE_DIARIO"))


class TestFrenoDeEmergencia(unittest.TestCase):
    def setUp(self):
        fijar_valores_por_defecto(self)
        self.db = nueva_bd()
        self.guardian = Guardian(self.db)
        self.campana = crear_campana(self.db)

    def test_tres_errores_de_proteccion_detienen_todo(self):
        for codigo in (131047, 132000, 130429):
            self.assertIsNone(self.guardian.evaluar_freno(self.campana["id"]))
            self.db.registrar_error(self.campana["id"], None, codigo, "prueba")
        self.assertIsNotNone(self.guardian.evaluar_freno(self.campana["id"]))

    def test_dos_errores_todavia_no_frenan(self):
        self.db.registrar_error(self.campana["id"], None, 131047, "x")
        self.db.registrar_error(self.campana["id"], None, 131047, "x")
        self.assertIsNone(self.guardian.evaluar_freno(self.campana["id"]))

    def test_errores_comunes_no_cuentan_para_el_freno(self):
        for _ in range(5):
            self.db.registrar_error(self.campana["id"], None, 131026, "no entregable")
        self.assertIsNone(self.guardian.evaluar_freno(self.campana["id"]))

    def _llenar(self, enviados: int, fallidos: int) -> None:
        for i in range(1, enviados + 1):
            registrar_envio_enviado(self.db, crear_cliente(self.db, f"E{i}", telefono_falso(i)),
                                    self.campana, AHORA)
        for j in range(fallidos):
            cliente = crear_cliente(self.db, f"F{j}", telefono_falso(500 + j))
            envio_id = self.db.crear_envio_pendiente(cliente["id"], self.campana["id"])
            self.db.marcar_fallido(envio_id, "131026", "prueba")

    def test_mas_de_10_por_ciento_de_fallos_frena(self):
        self._llenar(enviados=8, fallidos=2)           # 2 de 10 = 20 %
        self.assertIn("20.0%", self.guardian.evaluar_freno(self.campana["id"]))

    def test_exactamente_10_por_ciento_no_frena(self):
        self._llenar(enviados=9, fallidos=1)           # 1 de 10 = 10 %
        self.assertIsNone(self.guardian.evaluar_freno(self.campana["id"]))

    def test_con_muestra_diminuta_no_se_evalua_la_tasa(self):
        self._llenar(enviados=0, fallidos=1)           # 1 de 1 = 100 %, pero es 1 solo intento
        self.assertIsNone(self.guardian.evaluar_freno(self.campana["id"]))

    def test_reanudar_reinicia_la_cuenta_del_freno(self):
        for _ in range(3):
            self.db.registrar_error(self.campana["id"], None, 131047, "x")
        self.assertIsNotNone(self.guardian.evaluar_freno(self.campana["id"]))
        self.guardian.reiniciar_freno(self.campana["id"], "revisado")
        self.assertIsNone(self.guardian.evaluar_freno(self.campana["id"]))


class TestVeredictosDeCampana(unittest.TestCase):
    def setUp(self):
        fijar_valores_por_defecto(self)
        self.db = nueva_bd()
        self.guardian = Guardian(self.db)
        self.cliente = crear_cliente(self.db, "Ana", telefono_falso(1))

    def test_campana_detenida_no_envia(self):
        campana = crear_campana(self.db)
        envio = self.db.obtener_envio(self.db.crear_envio_pendiente(self.cliente["id"], campana["id"]))
        self.db.actualizar_estado_campana(campana["id"], "DETENIDA", "motivo de prueba")
        v = self.guardian.verificar(envio, AHORA)
        self.assertEqual((v.accion, v.codigo), (DETENER_CAMPANA, "CAMPANA_DETENIDA"))

    def test_sin_flyer_no_envia(self):
        campana_id = self.db.crear_campana("sin_flyer", "plantilla_oferta_gusanito", "2x1", "hoy")
        envio = self.db.obtener_envio(self.db.crear_envio_pendiente(self.cliente["id"], campana_id))
        v = self.guardian.verificar(envio, AHORA)
        self.assertEqual((v.accion, v.codigo), (DETENER_CAMPANA, "SIN_FLYER"))

    def test_envio_que_ya_no_esta_pendiente_se_omite(self):
        campana = crear_campana(self.db)
        envio_id = registrar_envio_enviado(self.db, self.cliente, campana, AHORA)
        v = self.guardian.verificar(self.db.obtener_envio(envio_id), AHORA)
        self.assertEqual((v.accion, v.codigo), (OMITIR, "NO_PENDIENTE"))


if __name__ == "__main__":
    unittest.main()