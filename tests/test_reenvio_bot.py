# -*- coding: utf-8 -*-
"""Bajas según haya campaña reciente, y reenvío al chatbot (proyecto aparte) de lo que no es baja."""
import hashlib
import hmac
import json
import unittest
from datetime import timedelta
from unittest import mock

import requests

from _comun import crear_campana, crear_cliente, fijar_valores_por_defecto, nueva_bd, registrar_envio_enviado
import config
import reenvio_bot
import webhook_server as wh

TEL = "+51987654321"


class RespuestaFalsa:
    def __init__(self, status_code=200):
        self.status_code = status_code


class BotFalso:
    """Imita al chatbot: guarda lo recibido y contesta 200 (o falla si está 'caído')."""

    def __init__(self, caido=False):
        self.caido = caido
        self.recibidos = []

    def post(self, url, data=None, headers=None, timeout=None):
        if self.caido:
            raise requests.exceptions.ConnectionError("caído")
        self.recibidos.append((url, data, headers))
        return RespuestaFalsa(200)

    def textos(self):
        return [json.loads(d.decode("utf-8"))["mensajes"][0]["texto"] for _u, d, _h in self.recibidos]


def _texto(texto, msg_id="wamid.X", tel=TEL):
    return {"id": msg_id, "from": tel.lstrip("+"), "type": "text", "text": {"body": texto}}


def _payload(*mensajes, nombre="Lucía"):
    return {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "messages", "value": {
        "contacts": [{"wa_id": TEL.lstrip("+"), "profile": {"name": nombre}}],
        "messages": list(mensajes),
    }}]}]}


class TestBajaSegunCampanaReciente(unittest.TestCase):
    def setUp(self):
        fijar_valores_por_defecto(self)
        self.db = nueva_bd()
        self.cliente = crear_cliente(self.db, "Lucía", TEL)

    def _campana_hace(self, horas):
        campana = crear_campana(self.db, nombre=f"c{horas}")
        registrar_envio_enviado(self.db, self.cliente, campana, config.ahora_utc() - timedelta(hours=horas))

    def test_sin_campana_reciente_no_gracias_no_es_baja_y_va_al_bot(self):
        for frase in ("No gracias", "No", "Cancelar", "no quiero recibir el pedido en casa",
                      "no me envien el libro a Surco"):
            with self.subTest(frase=frase):
                r = wh.procesar_mensaje_entrante(self.db, _texto(frase))
                self.assertEqual(r["accion"], "MENSAJE")
                self.assertEqual(r["reenvio"]["texto"], frase)
        self.assertEqual(self.db.obtener_cliente_por_telefono(TEL)["estado"], "ACTIVO")

    def test_tras_una_campana_la_deteccion_amplia_sigue_igual(self):
        self._campana_hace(5)
        r = wh.procesar_mensaje_entrante(self.db, _texto("No gracias"))
        self.assertEqual(r["accion"], "BAJA")
        self.assertNotIn("reenvio", r)
        self.assertEqual(self.db.obtener_cliente_por_telefono(TEL)["estado"], "BAJA")

    def test_campana_vieja_ya_no_activa_la_deteccion_amplia(self):
        self._campana_hace(80)
        self.assertEqual(wh.procesar_mensaje_entrante(self.db, _texto("No gracias"))["accion"], "MENSAJE")

    def test_bajas_explicitas_y_boton_siempre_dan_de_baja(self):
        for i, frase in enumerate(("STOP", "Ya no quiero recibir mensajes", "Sáquenme de la lista")):
            with self.subTest(frase=frase):
                tel = f"+5198700000{i}"
                crear_cliente(self.db, "X", tel)
                self.assertEqual(wh.procesar_mensaje_entrante(self.db, _texto(frase, tel=tel))["accion"], "BAJA")
        boton = {"id": "wamid.B", "from": TEL.lstrip("+"), "type": "button",
                 "button": {"text": "No recibir más", "payload": config.PAYLOAD_NO_RECIBIR}}
        self.assertEqual(wh.procesar_mensaje_entrante(self.db, boton)["accion"], "BAJA")

    def test_sin_telefono_se_mantiene_la_deteccion_amplia(self):
        msg = {"id": "wamid.U", "from_user_id": "PE.123", "type": "text", "text": {"body": "No gracias"}}
        self.assertEqual(wh.procesar_mensaje_entrante(self.db, msg)["accion"], "BAJA_SIN_TELEFONO")

    def test_ventana_cero_desactiva_la_deteccion_amplia(self):
        self._campana_hace(1)
        with mock.patch.object(config, "VENTANA_BAJA_AMPLIA_HORAS", 0):
            self.assertEqual(wh.procesar_mensaje_entrante(self.db, _texto("No gracias"))["accion"], "MENSAJE")


class TestReenvioAlBot(unittest.TestCase):
    def setUp(self):
        fijar_valores_por_defecto(self)
        for nombre, valor in (("BOT_REENVIO_URL", "https://bot.ejemplo/entrada"),
                              ("BOT_REENVIO_SECRETO", "secreto-bot")):
            p = mock.patch.object(config, nombre, valor)
            p.start()
            self.addCleanup(p.stop)
        self.db = nueva_bd()
        crear_cliente(self.db, "Lucía", TEL)
        self.bot = BotFalso()
        p = mock.patch.object(reenvio_bot, "requests", mock.Mock(post=self.bot.post,
                                                                  exceptions=requests.exceptions))
        p.start()
        self.addCleanup(p.stop)

    def test_reenvia_firmado_lo_que_no_es_baja_y_no_las_bajas(self):
        r = wh.procesar_payload(self.db, _payload(_texto("Hola, ¿tienen cuentos?", "wamid.1"),
                                                  _texto("STOP", "wamid.2")))
        self.assertEqual((r["mensajes"], r["bajas"], r["al_bot"]), (2, 1, 1))
        url, datos, cabeceras = self.bot.recibidos[0]
        self.assertEqual(url, "https://bot.ejemplo/entrada")
        esperado = "sha256=" + hmac.new(b"secreto-bot", datos, hashlib.sha256).hexdigest()
        self.assertEqual(cabeceras[reenvio_bot.CABECERA_FIRMA], esperado)
        m = json.loads(datos.decode("utf-8"))["mensajes"][0]
        self.assertEqual((m["id"], m["telefono"], m["nombre"], m["texto"]),
                         ("wamid.1", TEL, "Lucía", "Hola, ¿tienen cuentos?"))
        self.assertEqual(self.db.reenvios_bot_pendientes(), [])

    def test_foto_va_al_bot_con_su_media_id_y_pie(self):
        foto = {"id": "wamid.F1", "from": TEL.lstrip("+"), "timestamp": "1765900000", "type": "image",
                "image": {"id": "1234567890", "mime_type": "image/jpeg", "caption": "¿Tienen este?"}}
        r = wh.procesar_payload(self.db, _payload(foto))
        self.assertEqual(r["al_bot"], 1)
        m = json.loads(self.bot.recibidos[0][1].decode("utf-8"))["mensajes"][0]
        self.assertEqual((m["tipo"], m["media_id"], m["mime_type"], m["texto"]),
                         ("image", "1234567890", "image/jpeg", "¿Tienen este?"))

    def test_texto_no_lleva_media_id(self):
        wh.procesar_payload(self.db, _payload(_texto("Hola", "wamid.T1")))
        m = json.loads(self.bot.recibidos[0][1].decode("utf-8"))["mensajes"][0]
        self.assertNotIn("media_id", m)

    def test_boton_ver_oferta_tambien_va_al_bot(self):
        boton = {"id": "wamid.O", "from": TEL.lstrip("+"), "type": "button",
                 "button": {"text": "Ver oferta", "payload": config.PAYLOAD_VER_OFERTA}}
        r = wh.procesar_payload(self.db, _payload(boton))
        self.assertEqual(r["al_bot"], 1)

    def test_respuesta_desde_la_app_business_va_al_bot_como_eco(self):
        datos = {"object": "whatsapp_business_account", "entry": [{"changes": [{
            "field": "smb_message_echoes", "value": {
                "messaging_product": "whatsapp", "metadata": {"phone_number_id": config.PHONE_NUMBER_ID or "1"},
                "message_echoes": [{"from": "51999000111", "to": TEL.lstrip("+"), "id": "wamid.ECO1",
                                    "timestamp": "1765900000", "type": "text", "text": {"body": "STOP"}}],
            }}]}]}
        r = wh.procesar_payload(self.db, datos)
        self.assertEqual((r["al_bot"], r["bajas"], r["mensajes"], r["alertas"]), (1, 0, 0, 0))
        m = json.loads(self.bot.recibidos[0][1].decode("utf-8"))["mensajes"][0]
        self.assertEqual((m["id"], m["telefono"], m["texto"], m["eco"]), ("wamid.ECO1", TEL, "STOP", True))

    def test_cliente_sin_numero_va_al_bot_con_su_id_de_usuario(self):
        # Pasó el 19/12: Meta mandó solo el ID de usuario (cliente con nombre de usuario) y el bot no lo vio.
        datos = {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "messages", "value": {
            "messaging_product": "whatsapp", "metadata": {"phone_number_id": config.PHONE_NUMBER_ID or "1"},
            "contacts": [{"user_id": "PE.13491208655302741918", "profile": {"name": "Rosa"}}],
            "messages": [{"from_user_id": "PE.13491208655302741918", "id": "wamid.SN1", "timestamp": "1765900000",
                          "type": "text", "text": {"body": "Hola, ¿tienen libros para 5 años?"}}],
        }}]}]}
        r = wh.procesar_payload(self.db, datos)
        self.assertEqual((r["mensajes"], r["al_bot"]), (1, 1))
        m = json.loads(self.bot.recibidos[0][1].decode("utf-8"))["mensajes"][0]
        self.assertEqual((m["telefono"], m["usuario"], m["nombre"], m["texto"]),
                         ("", "PE.13491208655302741918", "Rosa", "Hola, ¿tienen libros para 5 años?"))

    def test_eco_a_cliente_sin_numero_va_al_bot(self):
        datos = {"object": "whatsapp_business_account", "entry": [{"changes": [{
            "field": "smb_message_echoes", "value": {
                "messaging_product": "whatsapp", "metadata": {"phone_number_id": config.PHONE_NUMBER_ID or "1"},
                "message_echoes": [{"from": "51999000111", "to_user_id": "PE.13491208655302741918",
                                    "id": "wamid.ECO2", "type": "text", "text": {"body": "Hola, te ayudo"}}],
            }}]}]}
        r = wh.procesar_payload(self.db, datos)
        self.assertEqual(r["al_bot"], 1)
        m = json.loads(self.bot.recibidos[0][1].decode("utf-8"))["mensajes"][0]
        self.assertEqual((m["telefono"], m["usuario"], m["eco"]), ("", "PE.13491208655302741918", True))

    def test_id_de_usuario_raro_no_va_al_bot(self):
        msg = {"from_user_id": "cualquier cosa", "id": "wamid.X", "type": "text", "text": {"body": "Hola"}}
        self.assertEqual(wh.procesar_mensaje_entrante(self.db, msg)["accion"], "IGNORADO")

    def test_sin_configurar_no_reenvia_nada(self):
        with mock.patch.object(config, "BOT_REENVIO_URL", ""):
            r = wh.procesar_payload(self.db, _payload(_texto("Hola")))
        self.assertEqual(r["al_bot"], 0)
        self.assertEqual(self.bot.recibidos, [])
        self.assertEqual(self.db.reenvios_bot_pendientes(), [])

    def test_bot_caido_queda_en_cola_y_el_cron_lo_entrega_en_orden(self):
        self.bot.caido = True
        wh.procesar_payload(self.db, _payload(_texto("primero", "wamid.A"), _texto("segundo", "wamid.B")))
        pendientes = self.db.reenvios_bot_pendientes()
        self.assertEqual(len(pendientes), 2)
        self.assertEqual(pendientes[0]["intentos"], 1)
        self.assertEqual(pendientes[1]["intentos"], 0)       # tras el primer fallo, no se insiste

        # Llega otro mensaje con el bot ya de vuelta: espera su turno detrás de los pendientes.
        self.bot.caido = False
        wh.procesar_payload(self.db, _payload(_texto("tercero", "wamid.C")))
        self.assertEqual(self.bot.recibidos, [])

        r = reenvio_bot.reintentar_pendientes(self.db)
        self.assertEqual(r["entregados"], 3)
        self.assertEqual(self.bot.textos(), ["primero", "segundo", "tercero"])
        self.assertEqual(self.db.reenvios_bot_pendientes(), [])

    def test_lo_muy_antiguo_se_descarta(self):
        self.db.guardar_reenvio_bot('{"mensajes": []}', ahora=config.ahora_utc() - timedelta(hours=30))
        r = reenvio_bot.reintentar_pendientes(self.db)
        self.assertEqual((r["entregados"], r["descartados"]), (0, 1))
        self.assertEqual(self.bot.recibidos, [])

    def test_un_error_del_reenvio_no_afecta_al_webhook(self):
        with mock.patch.object(self.db, "guardar_reenvio_bot", side_effect=RuntimeError("disco lleno")):
            r = wh.procesar_payload(self.db, _payload(_texto("Hola")))
        self.assertEqual((r["mensajes"], r["errores"], r["al_bot"]), (1, 0, 0))


if __name__ == "__main__":
    unittest.main()
