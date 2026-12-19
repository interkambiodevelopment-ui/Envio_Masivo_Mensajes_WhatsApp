# -*- coding: utf-8 -*-
import hashlib
import hmac
import io
import json
import unittest
from contextlib import redirect_stdout
from unittest import mock

from _comun import (AHORA, crear_campana, crear_cliente, fijar_valores_por_defecto, nueva_bd,
                    registrar_envio_enviado, telefono_falso)
import config
import main
import webhook_server as wh

SECRETO = "secreto_de_prueba"


def firmar(cuerpo: bytes, secreto: str = SECRETO) -> str:
    return "sha256=" + hmac.new(secreto.encode("utf-8"), cuerpo, hashlib.sha256).hexdigest()


class TestFirmaHMAC(unittest.TestCase):
    cuerpo = b'{"object":"whatsapp_business_account","entry":[]}'

    def test_firma_correcta(self):
        self.assertTrue(wh.verificar_firma(self.cuerpo, firmar(self.cuerpo), SECRETO))

    def test_acepta_hexadecimal_en_mayusculas(self):
        cab = "sha256=" + firmar(self.cuerpo)[len("sha256="):].upper()
        self.assertTrue(wh.verificar_firma(self.cuerpo, cab, SECRETO))

    def test_cuerpo_alterado_se_rechaza(self):
        self.assertFalse(wh.verificar_firma(self.cuerpo + b" ", firmar(self.cuerpo), SECRETO))

    def test_secreto_equivocado_se_rechaza(self):
        self.assertFalse(wh.verificar_firma(self.cuerpo, firmar(self.cuerpo, "otro"), SECRETO))

    def test_cabecera_ausente_o_malformada_se_rechaza(self):
        for cab in (None, "", "sha1=abc", "abc", "sha256="):
            with self.subTest(cabecera=cab):
                self.assertFalse(wh.verificar_firma(self.cuerpo, cab, SECRETO))

    def test_sin_secreto_configurado_nada_pasa(self):
        self.assertFalse(wh.verificar_firma(self.cuerpo, firmar(self.cuerpo, ""), ""))


class TestDeteccionDeBaja(unittest.TestCase):
    def test_pide_baja(self):
        for texto in ("STOP", "stop", "Stop.", "NO", "No quiero más", "BAJA", "Baja por favor",
                      "Ya no quiero recibir mensajes", "Quiero darme de baja", "dejen de escribirme",
                      "🛑 STOP", "Cancelar", "No gracias", "NO QUIERO MÁS OFERTAS"):
            with self.subTest(texto=texto):
                self.assertTrue(wh.es_baja(texto))

    def test_no_es_baja(self):
        for texto in ("Hola", "Sí, me interesa", "¿Cuánto cuesta el 2x1?", "Ver oferta",
                      "No sé cuál elegir", "Gracias, me interesa el libro de dinosaurios", "", None):
            with self.subTest(texto=texto):
                self.assertFalse(wh.es_baja(texto))


class TestMensajesEntrantes(unittest.TestCase):
    def setUp(self):
        fijar_valores_por_defecto(self)
        self.db = nueva_bd()
        self.cliente = crear_cliente(self.db, "Ana", "+51987654321")
        self.campana = crear_campana(self.db)
        self.envio_id = self.db.crear_envio_pendiente(self.cliente["id"], self.campana["id"])

    def _texto(self, cuerpo):
        return {"from": "51987654321", "type": "text", "text": {"body": cuerpo}}

    def test_stop_sin_telefono_no_se_pierde_en_silencio(self):
        for extra in ({}, {"from": "PE.13491208655302741918"}):
            with self.subTest(extra=extra):
                msg = {"from_user_id": "PE.13491208655302741918", "type": "text",
                       "text": {"body": "STOP"}, **extra}
                with self.assertLogs("webhook", level="ERROR") as registro:
                    r = wh.procesar_mensaje_entrante(self.db, msg)
                self.assertEqual(r["accion"], "BAJA_SIN_TELEFONO")
                self.assertIn("BAJA SIN TELÉFONO", registro.output[0])
        errores = self.db.consultar("SELECT codigo FROM log_errores")
        self.assertEqual([e["codigo"] for e in errores], ["BAJA_SIN_TELEFONO"] * 2)
        self.assertEqual(len(self.db.consultar("SELECT id FROM clientes")), 1)
        self.assertEqual(len(self.db.bajas_sin_telefono()), 1)

    ID = "PE.13491208655302741918"

    def _stop_sin_telefono(self):
        return {"from_user_id": self.ID, "type": "text", "text": {"body": "STOP"}}

    def _estado(self):
        c = self.db.obtener_cliente(self.cliente["id"])
        return c["opt_in"], c["estado"]

    def test_stop_sin_telefono_se_reconoce_por_el_aviso_de_entrega(self):
        self.db.marcar_enviado(self.envio_id, "wamid.X", AHORA)
        otra = crear_campana(self.db, nombre="otra")
        pendiente = self.db.crear_envio_pendiente(self.cliente["id"], otra["id"])
        # sin recipient_id: el teléfono sale del envío guardado
        wh.procesar_status(self.db, {"id": "wamid.X", "status": "delivered", "recipient_user_id": self.ID})
        self.assertEqual(self._estado(), (1, "ACTIVO"))
        r = wh.procesar_mensaje_entrante(self.db, self._stop_sin_telefono())
        self.assertEqual((r["accion"], r["envios_bloqueados"]), ("BAJA", 1))
        self.assertEqual(self._estado(), (0, "BAJA"))
        self.assertEqual(self.db.consultar("SELECT estado FROM envios WHERE id = ?", (pendiente,))[0]["estado"],
                         "BLOQUEADO")

    def test_stop_sin_telefono_se_reconoce_por_un_mensaje_anterior(self):
        wh.procesar_mensaje_entrante(self.db, {**self._texto("Hola"), "from_user_id": self.ID})
        self.assertEqual(wh.procesar_mensaje_entrante(self.db, self._stop_sin_telefono())["accion"], "BAJA")
        self.assertEqual(self._estado(), (0, "BAJA"))

    def test_baja_pendiente_se_aplica_al_conocer_el_telefono(self):
        wh.procesar_mensaje_entrante(self.db, self._stop_sin_telefono())
        self.assertEqual(self._estado(), (1, "ACTIVO"))
        # 'sent' puede llegar antes de guardar el message_id: se usa recipient_id
        wh.procesar_status(self.db, {"id": "wamid.Y", "status": "sent", "recipient_id": "51987654321",
                                     "recipient_user_id": self.ID})
        self.assertEqual(self._estado(), (0, "BAJA"))
        self.assertEqual(self.db.bajas_sin_telefono(), [])

    def test_otro_id_no_afecta_al_cliente(self):
        wh.procesar_mensaje_entrante(self.db, {**self._texto("Hola"), "from_user_id": self.ID})
        wh.procesar_mensaje_entrante(self.db, {**self._stop_sin_telefono(), "from_user_id": "PE.999"})
        self.assertEqual(self._estado(), (1, "ACTIVO"))

    def test_rescata_bajas_anotadas_por_la_version_anterior(self):
        self.db.registrar_error(None, None, "BAJA_SIN_TELEFONO", "Usuario " + self.ID, "WEBHOOK")
        self.db.registrar_error(None, None, "BAJA_SIN_TELEFONO", "Usuario desconocido", "WEBHOOK")
        self.db.inicializar()
        self.assertEqual([b["user_id"] for b in self.db.bajas_sin_telefono()], [self.ID])
        self.db.vincular_usuario(self.ID, "+51987654321")
        self.db.inicializar()                         # al reiniciar no vuelve a quedar pendiente
        self.assertEqual(self.db.bajas_sin_telefono(), [])
        self.assertEqual(self._estado(), (0, "BAJA"))

    def test_comando_de_baja_manual(self):
        with mock.patch.object(main, "Database", return_value=self.db), \
                mock.patch.object(config, "configurar_logging"), redirect_stdout(io.StringIO()):
            with mock.patch.object(main, "confirmar", return_value=False):
                self.assertEqual(main.main(["baja", "987654321"]), 1)
            self.assertEqual(self._estado(), (1, "ACTIVO"))
            with mock.patch.object(main, "confirmar", return_value=True):
                self.assertEqual(main.main(["baja", "987", "654", "321"]), 0)
            self.assertEqual(self._estado(), (0, "BAJA"))
            self.assertEqual(main.main(["baja", "123"]), 2)
            self.assertEqual(main.main(["baja"]), 0)

    def test_stop_da_de_baja_y_bloquea_pendientes(self):
        r = wh.procesar_mensaje_entrante(self.db, self._texto("STOP"))
        self.assertEqual(r["accion"], "BAJA")
        self.assertEqual(r["envios_bloqueados"], 1)
        cliente = self.db.obtener_cliente(self.cliente["id"])
        self.assertEqual((cliente["opt_in"], cliente["estado"]), (0, "BAJA"))
        self.assertEqual(self.db.obtener_envio(self.envio_id)["estado"], "BLOQUEADO")

    def test_boton_no_recibir_mas_da_de_baja(self):
        msg = {"from": "51987654321", "type": "button",
               "button": {"text": "No recibir más", "payload": config.PAYLOAD_NO_RECIBIR}}
        self.assertEqual(wh.procesar_mensaje_entrante(self.db, msg)["accion"], "BAJA")
        self.assertEqual(self.db.obtener_cliente(self.cliente["id"])["opt_in"], 0)

    def test_boton_ver_oferta_no_da_de_baja(self):
        msg = {"from": "51987654321", "type": "button",
               "button": {"text": "Ver oferta", "payload": config.PAYLOAD_VER_OFERTA}}
        self.assertEqual(wh.procesar_mensaje_entrante(self.db, msg)["accion"], "INTERES")
        self.assertEqual(self.db.obtener_cliente(self.cliente["id"])["opt_in"], 1)

    def test_ver_oferta_le_pasa_al_bot_la_oferta_de_esa_campana(self):
        otra = crear_campana(self.db, oferta="20% en libros de ciencia", vigencia="el 31 de diciembre",
                             nombre="campana_ciencia")
        self.db.marcar_enviado(self.envio_id, "wamid.CUENTOS", AHORA)
        envio_ciencia = self.db.crear_envio_pendiente(self.cliente["id"], otra["id"])
        self.db.marcar_enviado(envio_ciencia, "wamid.CIENCIA", AHORA)
        boton = {"from": "51987654321", "type": "button",
                 "button": {"text": "Ver oferta", "payload": config.PAYLOAD_VER_OFERTA}}

        # Pulsó el botón en la primera promoción (Meta lo indica en context.id).
        r = wh.procesar_mensaje_entrante(self.db, {**boton, "context": {"id": "wamid.CUENTOS"}})
        self.assertEqual(r["reenvio"]["oferta"], {"oferta": self.campana["oferta"], "vigencia": self.campana["vigencia"]})

        # Sin context.id: la última campaña que se le envió.
        r = wh.procesar_mensaje_entrante(self.db, boton)
        self.assertIn(r["reenvio"]["oferta"]["oferta"], (self.campana["oferta"], "20% en libros de ciencia"))

        # Un mensaje normal no lleva oferta.
        self.assertNotIn("oferta", wh.procesar_mensaje_entrante(self.db, self._texto("Hola"))["reenvio"])

    def test_le_pasa_al_bot_el_anuncio_desde_el_que_escribio(self):
        referral = {"source_type": "ad", "source_id": "120210000000001", "source_url": "https://fb.me/abc",
                    "headline": "Isadora Moon", "body": "x" * 5000, "ctwa_clid": "no-hace-falta"}
        r = wh.procesar_mensaje_entrante(self.db, {**self._texto("¡Hola! Quiero más información"), "referral": referral})
        self.assertEqual(r["reenvio"]["anuncio"], {"id": "120210000000001", "titulo": "Isadora Moon",
                                                   "texto": "x" * 1500, "enlace": "https://fb.me/abc"})
        for raro in (None, "x", {}, {"headline": "sin id"}):
            r = wh.procesar_mensaje_entrante(self.db, {**self._texto("Hola"), "referral": raro})
            self.assertNotIn("anuncio", r["reenvio"], raro)

    def test_mensaje_normal_abre_la_ventana_de_24_horas(self):
        self.assertFalse(self.db.tiene_ventana_24h(self.cliente["id"]))
        r = wh.procesar_mensaje_entrante(self.db, self._texto("Hola, ¿tienen cuentos de dinosaurios?"))
        self.assertEqual(r["accion"], "MENSAJE")
        self.assertTrue(self.db.tiene_ventana_24h(self.cliente["id"]))
        self.assertEqual(self.db.obtener_cliente(self.cliente["id"])["opt_in"], 1)


class TestStatusesYAlertas(unittest.TestCase):
    def setUp(self):
        fijar_valores_por_defecto(self)
        self.db = nueva_bd()
        self.campana = crear_campana(self.db)
        self.db.actualizar_estado_campana(self.campana["id"], "PROGRAMADA")

    def _enviado(self, i, message_id):
        cliente = crear_cliente(self.db, f"C{i}", telefono_falso(i))
        return registrar_envio_enviado(self.db, cliente, self.campana, AHORA, message_id)

    @staticmethod
    def _fallo(message_id, codigo):
        return {"id": message_id, "status": "failed", "recipient_id": "51900000001",
                "timestamp": "1796000000", "errors": [{"code": codigo, "title": "prueba"}]}

    def test_entregado_y_leido(self):
        envio_id = self._enviado(1, "wamid.A")
        r = wh.procesar_status(self.db, {"id": "wamid.A", "status": "delivered", "timestamp": "1796000000"})
        self.assertEqual(r["accion"], "DELIVERED")
        self.assertIsNotNone(self.db.obtener_envio(envio_id)["fecha_entregado"])
        wh.procesar_status(self.db, {"id": "wamid.A", "status": "read", "timestamp": "1796000100"})
        self.assertIsNotNone(self.db.obtener_envio(envio_id)["fecha_leido"])

    def test_fallido_marca_no_entregado_y_un_reintento_de_meta_no_cuenta_doble(self):
        envio_id = self._enviado(1, "wamid.B")
        self.assertEqual(wh.procesar_status(self.db, self._fallo("wamid.B", 131026))["accion"], "FALLIDO")
        self.assertEqual(self.db.obtener_envio(envio_id)["estado"], "NO_ENTREGADO")
        self.assertEqual(wh.procesar_status(self.db, self._fallo("wamid.B", 131026))["accion"], "DUPLICADO")
        n = self.db.consultar("SELECT COUNT(*) AS n FROM log_errores WHERE envio_id = ?", (envio_id,))[0]["n"]
        self.assertEqual(n, 1)

    def test_mensaje_desconocido_se_ignora(self):
        r = wh.procesar_status(self.db, {"id": "wamid.NO_ES_MIO", "status": "delivered"})
        self.assertEqual(r["accion"], "DESCONOCIDO")

    def test_tres_errores_131047_detienen_la_campana(self):
        for i in (1, 2, 3):
            self._enviado(i, f"wamid.F{i}")
        for i in (1, 2, 3):
            wh.procesar_status(self.db, self._fallo(f"wamid.F{i}", 131047))
        campana = self.db.obtener_campana(self.campana["id"])
        self.assertEqual(campana["estado"], "DETENIDA")
        self.assertIn("131047", campana["motivo_detencion"])

    def test_plantilla_con_calidad_roja_detiene_solo_las_campanas_de_esa_plantilla(self):
        otra = crear_campana(self.db, plantilla="plantilla_recordatorio_oferta", nombre="recordatorio")
        self.db.actualizar_estado_campana(otra["id"], "PROGRAMADA")
        r = wh.procesar_alerta(self.db, "message_template_quality_update", {
            "message_template_name": "plantilla_oferta_gusanito",
            "previous_quality_score": "GREEN", "new_quality_score": "RED"})
        self.assertEqual(r["campanas_detenidas"], 1)
        self.assertEqual(self.db.obtener_campana(self.campana["id"])["estado"], "DETENIDA")
        self.assertEqual(self.db.obtener_campana(otra["id"])["estado"], "PROGRAMADA")

    def test_baja_de_calidad_del_numero_detiene_todas_las_campanas_activas(self):
        r = wh.procesar_alerta(self.db, "phone_number_quality_update",
                               {"event": "DOWNGRADE", "current_limit": "TIER_250"})
        self.assertEqual(r["campanas_detenidas"], 1)
        self.assertEqual(self.db.obtener_campana(self.campana["id"])["estado"], "DETENIDA")


class TestServidorFlask(unittest.TestCase):
    def setUp(self):
        fijar_valores_por_defecto(self)
        self.db = nueva_bd()
        self.cliente_db = crear_cliente(self.db, "Ana", "+51987654321")
        self.app = wh.crear_app(db=self.db, app_secret=SECRETO, verify_token="token_de_prueba")
        self.http = self.app.test_client()

    def _payload(self, texto):
        return json.dumps({
            "object": "whatsapp_business_account",
            "entry": [{"changes": [{"field": "messages", "value": {
                "metadata": {"phone_number_id": config.PHONE_NUMBER_ID or "100000000000001"},
                "messages": [{"from": "51987654321", "type": "text", "text": {"body": texto}}],
            }}]}],
        }).encode("utf-8")

    def test_verificacion_inicial_de_meta(self):
        r = self.http.get("/webhook?hub.mode=subscribe&hub.verify_token=token_de_prueba&hub.challenge=12345")
        self.assertEqual((r.status_code, r.get_data(as_text=True)), (200, "12345"))
        r = self.http.get("/webhook?hub.mode=subscribe&hub.verify_token=malo&hub.challenge=12345")
        self.assertEqual(r.status_code, 403)

    def test_post_sin_firma_o_con_firma_falsa_se_rechaza_y_no_procesa_nada(self):
        cuerpo = self._payload("STOP")
        r1 = self.http.post("/webhook", data=cuerpo, content_type="application/json")
        r2 = self.http.post("/webhook", data=cuerpo, content_type="application/json",
                            headers={"X-Hub-Signature-256": firmar(cuerpo, "otro_secreto")})
        self.assertEqual((r1.status_code, r2.status_code), (403, 403))
        self.assertEqual(self.db.obtener_cliente(self.cliente_db["id"])["opt_in"], 1)

    def test_post_firmado_con_stop_da_de_baja(self):
        cuerpo = self._payload("STOP")
        r = self.http.post("/webhook", data=cuerpo, content_type="application/json",
                           headers={"X-Hub-Signature-256": firmar(cuerpo)})
        self.assertEqual((r.status_code, r.get_data(as_text=True)), (200, "EVENT_RECEIVED"))
        self.assertEqual(self.db.obtener_cliente(self.cliente_db["id"])["estado"], "BAJA")

    def test_resumen_del_payload(self):
        resumen = wh.procesar_payload(self.db, json.loads(self._payload("BAJA")))
        self.assertEqual((resumen["mensajes"], resumen["bajas"], resumen["errores"]), (1, 1, 0))

    def test_salud(self):
        self.assertEqual(self.http.get("/salud").get_data(as_text=True), "ok")


if __name__ == "__main__":
    unittest.main()