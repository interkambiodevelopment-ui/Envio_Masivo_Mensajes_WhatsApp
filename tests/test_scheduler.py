# -*- coding: utf-8 -*-
import unittest
from datetime import datetime, timedelta

from _comun import (AHORA, crear_campana, crear_cliente, fijar_valores_por_defecto, nueva_bd,
                    registrar_envio_enviado, telefono_falso)
import config
import scheduler_agent as scheduler


class TestLotesYDias(unittest.TestCase):
    def setUp(self):
        fijar_valores_por_defecto(self)

    def test_lotes_de_45(self):
        self.assertEqual(scheduler.dividir_en_lotes(180, 45), [45, 45, 45, 45])
        self.assertEqual(scheduler.dividir_en_lotes(60, 45), [45, 15])
        self.assertEqual(scheduler.dividir_en_lotes(45, 45), [45])
        self.assertEqual(scheduler.dividir_en_lotes(1, 45), [1])
        self.assertEqual(scheduler.dividir_en_lotes(0, 45), [])

    def test_600_clientes_son_180_180_180_60_en_dias_consecutivos(self):
        dist = scheduler.distribuir_en_dias(600, AHORA)
        self.assertEqual([n for _, n in dist], [180, 180, 180, 60])
        self.assertEqual([f for f, _ in dist],
                         ["2026-11-27", "2026-11-28", "2026-11-29", "2026-11-30"])

    def test_nunca_se_pasa_del_tope_diario(self):
        for total in (1, 179, 180, 181, 599, 600, 1000):
            with self.subTest(total=total):
                dist = scheduler.distribuir_en_dias(total, AHORA)
                self.assertEqual(sum(n for _, n in dist), total)
                self.assertTrue(all(n <= config.MAX_POR_DIA for _, n in dist))

    def test_si_hoy_ya_salieron_mensajes_el_cupo_de_hoy_se_reduce(self):
        dist = scheduler.distribuir_en_dias(600, AHORA, ya_enviados_hoy=100)
        self.assertEqual(dist[0], ("2026-11-27", 80))
        self.assertEqual(sum(n for _, n in dist), 600)

    def test_si_el_cupo_de_hoy_esta_agotado_empieza_manana(self):
        dist = scheduler.distribuir_en_dias(50, AHORA, ya_enviados_hoy=180)
        self.assertEqual(dist, [("2026-11-28", 50)])

    def test_si_ya_no_alcanza_el_horario_empieza_manana(self):
        tarde = datetime(2026, 11, 27, 18, 30, tzinfo=config.TZ)
        self.assertEqual(scheduler.distribuir_en_dias(180, tarde)[0][0], "2026-11-28")

    def test_lo_atrasado_no_se_recupera_el_mismo_dia(self):
        self.assertIs(scheduler.RECUPERAR_MISMO_DIA, False)


class TestPlanYProgramacion(unittest.TestCase):
    def setUp(self):
        fijar_valores_por_defecto(self)
        self.db = nueva_bd()

    def test_filtra_por_segmento(self):
        crear_cliente(self.db, "Ana", telefono_falso(1), True, "padres_compraron")
        crear_cliente(self.db, "Beto", telefono_falso(2), True, "profesores")
        crear_cliente(self.db, "Carla", telefono_falso(3), True, "padres_compraron|oferta_flyer")
        crear_cliente(self.db, "Dina", telefono_falso(4), False, "padres_compraron")   # sin opt_in
        campana = crear_campana(self.db)
        self.assertEqual(scheduler.construir_plan(self.db, campana, "padres_compraron", AHORA).total_a_enviar, 2)
        self.assertEqual(scheduler.construir_plan(self.db, campana, "profesores", AHORA).total_a_enviar, 1)
        self.assertEqual(scheduler.construir_plan(self.db, campana, "oferta_flyer", AHORA).total_a_enviar, 1)
        plan_todos = scheduler.construir_plan(self.db, campana, None, AHORA)
        self.assertEqual(plan_todos.total_a_enviar, 3)
        self.assertEqual(plan_todos.errores, [])

    def test_programar_crea_pendientes_y_no_se_puede_programar_dos_veces(self):
        for i in range(1, 4):
            crear_cliente(self.db, f"C{i}", telefono_falso(i))
        campana = crear_campana(self.db)
        scheduler.programar(self.db, campana["id"], None, AHORA)
        pendientes = self.db.listar_envios_pendientes(campana["id"])
        self.assertEqual(len(pendientes), 3)
        self.assertTrue(all(e["fecha_programada"] == "2026-11-27" and e["lote"] == 1 for e in pendientes))
        self.assertEqual(self.db.obtener_campana(campana["id"])["estado"], "PROGRAMADA")
        with self.assertRaises(scheduler.PlanError):
            scheduler.programar(self.db, campana["id"], None, AHORA)

    def test_600_clientes_quedan_180_180_180_60_con_lotes_de_maximo_45(self):
        for i in range(1, 601):
            crear_cliente(self.db, f"Cliente {i}", telefono_falso(i))
        campana = crear_campana(self.db)
        scheduler.programar(self.db, campana["id"], None, AHORA)
        por_dia = self.db.consultar(
            'SELECT fecha_programada AS f, COUNT(*) AS n FROM envios WHERE "campaña_id" = ? '
            "GROUP BY f ORDER BY f", (campana["id"],))
        self.assertEqual([r["n"] for r in por_dia], [180, 180, 180, 60])
        lotes = self.db.consultar(
            'SELECT fecha_programada AS f, lote, COUNT(*) AS n FROM envios WHERE "campaña_id" = ? '
            "GROUP BY f, lote ORDER BY f, lote", (campana["id"],))
        self.assertEqual(len(lotes), 14)                      # 4 + 4 + 4 + 2
        self.assertTrue(all(r["n"] <= 45 for r in lotes))
        dia4 = sorted(r["n"] for r in lotes if r["f"] == "2026-11-30")
        self.assertEqual(dia4, [15, 45])

    def test_plan_excluye_a_quien_ya_recibio_la_misma_oferta(self):
        ana = crear_cliente(self.db, "Ana", telefono_falso(1))
        crear_cliente(self.db, "Beto", telefono_falso(2))
        previa = crear_campana(self.db, nombre="oferta_anterior")
        registrar_envio_enviado(self.db, ana, previa, AHORA - timedelta(days=2))
        nueva = crear_campana(self.db, nombre="oferta_nueva")            # misma oferta
        plan = scheduler.construir_plan(self.db, nueva, None, AHORA)
        self.assertEqual(plan.total_a_enviar, 1)
        self.assertEqual([e["codigo"] for e in plan.excluidos], ["OFERTA_REPETIDA_7D"])
        self.assertEqual(plan.excluidos[0]["cliente_id"], ana["id"])

        scheduler.programar(self.db, nueva["id"], None, AHORA)
        fila = self.db.consultar(
            'SELECT estado, error_code FROM envios WHERE "campaña_id" = ? AND cliente_id = ?',
            (nueva["id"], ana["id"]))[0]
        self.assertEqual((fila["estado"], fila["error_code"]), ("BLOQUEADO", "OFERTA_REPETIDA_7D"))

    def test_lo_pendiente_pasa_al_dia_siguiente(self):
        for i in range(1, 4):
            crear_cliente(self.db, f"C{i}", telefono_falso(i))
        campana = crear_campana(self.db)
        scheduler.programar(self.db, campana["id"], None, AHORA)
        dist = scheduler.replanificar(self.db, campana["id"], AHORA, desde_manana=True)
        self.assertEqual(dist, [("2026-11-28", 3)])
        fechas = {e["fecha_programada"] for e in self.db.listar_envios_pendientes(campana["id"])}
        self.assertEqual(fechas, {"2026-11-28"})


if __name__ == "__main__":
    unittest.main()