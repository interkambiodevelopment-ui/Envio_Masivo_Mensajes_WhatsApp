# -*- coding: utf-8 -*-
"""La interfaz web, la pausa y los componentes del mensaje. Nunca llama a Meta."""
import contextlib
import re
import io
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from openpyxl import load_workbook

import _comun
import config
import interfaz
import main
import templates
import trabajador
import usuarios
from database import Database
from sender_agent import SenderAgent
from whatsapp_client import WhatsAppClient, clasificar_error


class ClienteFalso:
    tiene_header_imagen = staticmethod(WhatsAppClient.tiene_header_imagen)
    _validar_imagen = staticmethod(WhatsAppClient._validar_imagen)
    enviados: list = []

    def consultar_numero(self):
        return {"quality_rating": "GREEN"}

    def verificar_plantilla_aprobada(self, nombre):
        return {"components": [{"type": "HEADER", "format": "IMAGE"}]}

    def subir_media(self, ruta):
        return "MEDIA"

    def enviar_plantilla_marketing(self, telefono, *args, **kwargs):
        self.enviados.append(telefono)
        return {"message_id": f"wamid.{len(self.enviados)}"}


class SenderFijo(SenderAgent):
    """El reloj queda fijo: los tests no dependen de la hora a la que se ejecutan."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, ahora_fn=lambda: _comun.AHORA, **kwargs)


class RelojFalso:
    """Sustituye a time en trabajador.py: las esperas pasan al instante."""
    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t

    def sleep(self, segundos):
        self.t += segundos

    def time(self):
        return time.time()


class Base(unittest.TestCase):
    def setUp(self):
        _comun.fijar_valores_por_defecto(self)
        carpeta = tempfile.TemporaryDirectory()
        self.addCleanup(carpeta.cleanup)
        raiz = Path(carpeta.name)
        (raiz / "flyers").mkdir()
        (raiz / "flyers" / "f.jpg").write_bytes(b"x")
        ClienteFalso.enviados = []
        self.lanzados = []
        for objeto, nombre, valor in (
                (config, "BASE_DIR", raiz), (config, "DB_PATH", raiz / "g.db"),
                (config, "CARPETA_FLYERS", raiz / "flyers"), (config, "CARPETA_DATOS", raiz / "datos"),
                (config, "CARPETA_LOGS", raiz / "logs"), (config, "WHATSAPP_TOKEN", "falso"),
                (config, "PHONE_NUMBER_ID", "1"), (config, "WABA_ID", "1"),
                (config, "ahora_utc", lambda: _comun.AHORA),
                (main, "WhatsAppClient", ClienteFalso), (main, "SenderAgent", SenderFijo),
                (interfaz, "WhatsAppClient", ClienteFalso),
                (interfaz, "lanzar_trabajador", lambda: self.lanzados.append(1)),
                (trabajador, "time", RelojFalso()),
                (usuarios, "METODO", "pbkdf2:sha256:1000"),
                (interfaz, "_CACHE_PLANTILLAS", {"hasta": 0.0, "datos": None})):        # rápido solo en las pruebas
            parche = mock.patch.object(objeto, nombre, valor)
            parche.start()
            self.addCleanup(parche.stop)
        self.db = Database()
        for i in range(3):
            _comun.crear_cliente(self.db, f"Ana{i}", _comun.telefono_falso(i), segmento="prueba_real")

    def trabajar(self, client=None):
        return trabajador.trabajar(Database(), client=client or ClienteFalso(), sender_cls=SenderFijo)


class TestInterfaz(Base):
    TOKEN = "token-de-prueba"

    def setUp(self):
        super().setUp()
        self.web = interfaz.app.test_client()
        with self.web.session_transaction() as s:
            s.update(usuario="ana", csrf=self.TOKEN)
        self.datos = {"token": self.TOKEN, "campana": "oferta_gusanito_x", "segmento": "prueba_real",
                      "plantilla": "plantilla_oferta_gusanito", "flyer": "flyers/f.jpg",
                      "oferta": "2x1", "vigencia": "el domingo 29 de noviembre"}

    def enviar(self, **extra):
        return self.web.post("/enviar", data={**self.datos, "confirmacion": "ENVIAR", "hoy_n": "3", **extra})

    def test_paginas_cargan(self):
        for ruta in ("/", "/progreso", "/importar", "/historial", "/api/estado", "/cuenta"):
            self.assertEqual(self.web.get(ruta).status_code, 200, ruta)

    def test_rechaza_sin_token_y_desde_otro_host(self):
        self.assertEqual(self.enviar(token="malo").status_code, 403)
        self.assertEqual(self.web.get("/", headers={"Host": "malo.example"}).status_code, 403)
        with mock.patch.object(config, "MODO_SERVIDOR", True):      # en el hosting sí se entra desde internet
            r = self.web.get("/", headers={"Host": "gusanito.example"})
        self.assertEqual(r.status_code, 302)                      # pide entrar, no lo prohíbe
        self.assertEqual(ClienteFalso.enviados, [])

    def test_ver_plan_no_guarda_ni_envia(self):
        r = self.web.post("/plan", data=self.datos)
        texto = r.get_data(as_text=True)
        self.assertEqual(r.status_code, 200)
        for esperado in ("Se enviará a 3 personas hoy", "Ana0", "Hola María", "Enviar a 3 personas"):
            self.assertIn(esperado, texto)
        self.assertEqual(self.db.consultar('SELECT * FROM "campañas"'), [])
        self.assertEqual(ClienteFalso.enviados, [])

    def test_sin_confirmar_o_con_plan_distinto_no_envia(self):
        self.assertEqual(self.enviar(confirmacion="").status_code, 400)
        self.assertEqual(self.enviar(hoy_n="2").status_code, 409)
        self.assertEqual(self.enviar(segmento="").status_code, 400)
        self.assertEqual(ClienteFalso.enviados, [])
        self.assertEqual(self.lanzados, [])

    def test_plan_explica_por_que_no_se_puede(self):
        texto = self.web.post("/plan", data={**self.datos, "segmento": "profesores"}).get_data(as_text=True)
        self.assertIn("No hay nadie a quien enviarle", texto)
        self.assertNotIn('name="confirmacion"', texto)
        with mock.patch.object(config, "en_horario_permitido", return_value=False):
            texto = self.web.post("/plan", data=self.datos).get_data(as_text=True)
        self.assertIn("fuera del horario", texto)
        self.assertNotIn('name="confirmacion"', texto)

    def test_continuar_desde_inicio(self):
        cid = self.db.crear_campana("a_medias", "plantilla_oferta_gusanito", "2x1", "hoy",
                                    flyer_path="flyers/f.jpg", segmento="prueba_real")
        self.db.crear_envio_pendiente(1, cid)
        self.db.programar_envio(1, "2026-11-27", 1)
        self.assertIn('value="a_medias"', self.web.get("/").get_data(as_text=True))
        r = self.web.post("/plan", data={**self.datos, "campana": "a_medias", "vigencia": "hoy"})
        self.assertIn("Se enviará a 1 persona hoy", r.get_data(as_text=True))

    def test_subir_flyer(self):
        def subir(datos, nombre="Navidad 2026.png", token=self.TOKEN):
            return self.web.post("/subir-flyer", data={"token": token, "archivo": (io.BytesIO(datos), nombre)})
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 10
        self.assertEqual(subir(png, token="malo").status_code, 403)
        self.assertEqual(subir(b"<html>").status_code, 400)
        self.assertEqual(subir(png + b"0" * config.FLYER_MAX_BYTES).status_code, 400)
        self.assertEqual(subir(png).get_json(), {"nombre": "Navidad_2026.png"})
        self.assertEqual(subir(png).get_json(), {"nombre": "Navidad_2026_2.png"})       # no reemplaza
        self.assertEqual(subir(png, "../../fuera.png").get_json(), {"nombre": "fuera.png"})
        self.assertTrue((config.CARPETA_FLYERS / "fuera.png").is_file())
        self.assertEqual(self.web.get("/flyer/Navidad_2026.png").status_code, 200)
        self.assertEqual(self.web.get("/flyer/..%5Cg.db").status_code, 404)
        self.assertIn("Navidad_2026.png", self.web.get("/").get_data(as_text=True))

    def test_revisar_y_guardar_sin_elegir_el_archivo_dos_veces(self):
        csv = io.BytesIO("nombre,telefono,opt_in\nEva,987654321,SI\nMal,123,SI\n".encode())
        texto = self.web.post("/importar", data={"token": self.TOKEN, "accion": "validar", "lista": "profesores",
                                                 "archivo": (csv, "c.csv")}).get_data(as_text=True)
        self.assertIn("Guardar con mis cambios", texto)                   # «Mal» queda para corregir
        with self.web.session_transaction() as s:
            revision = s["revision"]
        datos = {"token": self.TOKEN, "accion": "importar", "revision": revision, "lista": "profesores"}
        self.assertIn("Clientes guardados", self.web.post("/importar", data=datos).get_data(as_text=True))
        self.assertIsNotNone(self.db.obtener_cliente_por_telefono("+51987654321"))
        self.assertIn("ya no está disponible", self.web.post("/importar", data=datos).get_data(as_text=True))
        self.assertEqual(list((config.CARPETA_DATOS / "revisiones").iterdir()), [])     # no quedan copias

    def test_opt_in_vacio_en_todo_el_excel_y_dos_avisos_en_una_fila(self):
        csv = io.BytesIO("nombre,telefono,opt_in\nYaki,969900909,\nCliente,\u202a962 349 990\u202c,\n".encode())
        texto = self.web.post("/importar", data={"token": self.TOKEN, "accion": "validar", "lista": "profesores",
                                                 "archivo": (csv, "c.csv")}).get_data(as_text=True)
        self.assertIn("está vacía en todas las filas", texto)
        self.assertIn("2</b><span>Correctos", texto)                        # el celular copiado de WhatsApp entra
        fila3 = texto[texto.index('name="c-3-nombre"'):texto.index('</tr>', texto.index('name="c-3-nombre"'))]
        self.assertIn("No se usará como nombre", fila3)
        self.assertIn("opt_in vacío", fila3)

    def test_corregir_filas_antes_de_guardar(self):
        csv = io.BytesIO(("nombre,telefono,opt_in\nEva,987654321,SI\nCliente,912345678,SI\n"
                          "G.Godiño cliente malraux,923456789,SI\nLuis,12,SI\nAna,934567890,\n"
                          "Rosa,945678901,quizas\n").encode())
        texto = self.web.post("/importar", data={"token": self.TOKEN, "accion": "validar", "lista": "profesores",
                                                 "archivo": (csv, "c.csv")}).get_data(as_text=True)
        self.assertIn("Revisa estas 5 filas", texto)                         # Eva está bien
        self.assertIn("opt_in vacío", texto)
        for fila in (3, 4, 5, 6, 7):
            self.assertIn(f'name="c-{fila}-nombre"', texto)
        self.assertNotIn('name="c-2-nombre"', texto)
        self.assertIn("Hola <b>👋</b>", texto)                       # «Cliente» no es un nombre
        with self.web.session_transaction() as s:
            revision = s["revision"]
        base = {"token": self.TOKEN, "revision": revision, "lista": "profesores"}
        # primera ronda: el nombre genérico se deja vacío y se arregla el celular
        texto = self.web.post("/importar", data={**base, "accion": "validar", "c-3-nombre": "",
                                                 "c-5-telefono": "956789012"}).get_data(as_text=True)
        self.assertIn("2 filas corregidas", texto)
        self.assertIn("Revisa estas 3 filas", texto)
        with self.web.session_transaction() as s:
            self.assertEqual(s["revision"], revision)                       # sigue la misma revisión
        # segunda ronda: las correcciones anteriores se mantienen
        texto = self.web.post("/importar", data={**base, "accion": "importar", "c-4-nombre": "Gloria Godiño",
                                                 "c-6-opt_in": "SI", "c-7-opt_in": "NO"}).get_data(as_text=True)
        self.assertIn("Clientes guardados", texto)
        cliente = self.db.obtener_cliente_por_telefono
        self.assertEqual(cliente("+51912345678")["nombre"], "")
        self.assertEqual(cliente("+51923456789")["nombre"], "Gloria Godiño")
        self.assertIsNotNone(cliente("+51956789012"))
        self.assertEqual(cliente("+51934567890")["opt_in"], 1)
        self.assertEqual(cliente("+51945678901")["opt_in"], 0)
        self.assertIn("5 filas corregidas en la página", self.db.leer_actividad()[0]["texto"])
        self.assertEqual(list((config.CARPETA_DATOS / "revisiones").iterdir()), [])

    def test_progreso_muestra_cada_persona(self):
        cid = self.db.crear_campana("vieja", "plantilla_oferta_gusanito", "2x1", "hoy", flyer_path="flyers/f.jpg")
        self.db.crear_envio_pendiente(1, cid)
        self.db.marcar_enviado(1, "wamid.1", _comun.AHORA)
        self.db.actualizar_estado_webhook("wamid.1", "read")
        d = self.web.get(f"/api/estado?id={cid}").get_json()
        self.assertEqual((d["campana"], d["activo"], d["leidos"]), ("vieja", False, 1))
        self.assertEqual([(p["nombre"], p["estado"]) for p in d["personas"]], [("Ana0", "Leído")])

    def test_confirmar_autoriza_y_el_trabajador_envia(self):
        self.assertEqual(self.enviar().status_code, 303)
        self.assertEqual(self.lanzados, [1])                     # la página no envía: lanza al trabajador
        self.assertEqual(ClienteFalso.enviados, [])
        d = self.web.get("/api/estado").get_json()
        self.assertTrue(d["activo"])
        self.assertIn("todavía no arranca", d["aviso"])          # sin latido
        self.web.get("/api/estado")
        self.assertEqual(self.lanzados, [1, 1])                  # la página lo relanza, una vez por minuto
        self.assertEqual(self.enviar().status_code, 400)        # ya hay uno en curso
        self.trabajar()
        self.assertEqual(len(set(ClienteFalso.enviados)), 3)
        self.assertEqual(self.db.obtener_ultima_campana_por_nombre("oferta_gusanito_x")["estado"], "COMPLETADA")
        self.assertEqual(self.trabajar(), "SIN_TRABAJO")        # el cron del minuto siguiente no repite
        self.assertEqual(len(ClienteFalso.enviados), 3)
        d = self.web.get("/api/estado").get_json()
        self.assertFalse(d["activo"])
        self.assertTrue(any("confirmado por ana" in x for x in d["lineas"]))
        self.assertIn("oferta_gusanito_x", self.web.get("/historial").get_data(as_text=True))
        self.assertTrue(list((config.BASE_DIR / "backups").glob("*.db")))

    def test_detener_desde_otra_pc_pasa_lo_pendiente_a_manana(self):
        self.enviar()
        otra_pc = interfaz.app.test_client()
        with otra_pc.session_transaction() as s:
            s.update(usuario="luis", csrf="otro")
        web = self.web

        class DetieneAlPrimero(ClienteFalso):
            def enviar_plantilla_marketing(self, *args, **kwargs):
                respuesta = super().enviar_plantilla_marketing(*args, **kwargs)
                otra_pc.post("/detener", data={"token": "otro"})
                return respuesta

        self.trabajar(DetieneAlPrimero())
        self.assertEqual(len(ClienteFalso.enviados), 1)
        self.assertEqual({f["fecha_programada"] for f in self.db.listar_envios_pendientes(1)}, {"2026-11-28"})
        self.assertIsNone(trabajador.campana_autorizada(self.db))
        self.assertEqual(self.trabajar(), "SIN_TRABAJO")
        self.assertFalse(web.get("/api/estado").get_json()["activo"])

    def test_dos_confirmaciones_a_la_vez_solo_una_pasa(self):
        candado = trabajador.Bloqueo(str(config.CARPETA_DATOS / "confirmar.lock"))
        self.assertTrue(candado.tomar())
        try:
            r = self.enviar()
        finally:
            candado.soltar()
        self.assertEqual(r.status_code, 400)
        self.assertIn("confirmando un envío", r.get_data(as_text=True))
        self.assertEqual(self.lanzados, [])

    def test_importar_guarda_solo_si_se_pide(self):
        for accion, total in (("validar", 3), ("importar", 4)):
            csv = io.BytesIO("nombre,telefono,opt_in\nEva,987654321,TRUE\n".encode())
            self.web.post("/importar", data={"token": self.TOKEN, "accion": accion, "lista": "profesores",
                                             "archivo": (csv, "c.csv")})
            self.assertEqual(self.db.consultar("SELECT COUNT(*) AS n FROM clientes")[0]["n"], total)

    def test_plantilla_de_excel_se_descarga_y_se_puede_importar(self):
        self.assertIn("/plantilla-clientes", self.web.get("/importar").get_data(as_text=True))
        r = self.web.get("/plantilla-clientes")
        self.assertIn("clientes_plantilla.xlsx", r.headers["Content-Disposition"])
        libro = load_workbook(io.BytesIO(r.data))
        hoja = libro["Clientes"]
        self.assertEqual(hoja.max_row, 1)                 # sin ejemplos que se importen por error
        self.assertEqual([c.value for c in hoja[1]], ["nombre", "telefono", "opt_in", "fecha_optin"])
        hoja.append(["Eva", 987654321, "SI", datetime(2026, 10, 18)])
        libro.active = 1                                  # guardada con Instrucciones abierta
        lleno = io.BytesIO()
        libro.save(lleno)
        lleno.seek(0)
        sin_lista = self.web.post("/importar", data={"token": self.TOKEN, "accion": "importar",
                                                     "archivo": (io.BytesIO(lleno.getvalue()), "mis_clientes.xlsx")})
        self.assertIn("Elige a qué lista", sin_lista.get_data(as_text=True))
        self.assertIsNone(self.db.obtener_cliente_por_telefono("+51987654321"))
        self.web.post("/importar", data={"token": self.TOKEN, "accion": "importar", "lista": "profesores",
                                         "archivo": (lleno, "mis_clientes.xlsx")})
        eva = self.db.obtener_cliente_por_telefono("+51987654321")
        self.assertEqual((eva["nombre"], eva["opt_in"], eva["segmento"]),
                         ("Eva", 1, "profesores"))
        self.assertEqual(len(self.db.consultar("SELECT id FROM clientes")), 4)

    def test_baja_y_reactivacion_desde_la_pagina(self):
        self.db.crear_campana("c", "plantilla_oferta_gusanito", "2x1", "hoy", flyer_path="flyers/f.jpg")
        self.db.crear_envio_pendiente(1, 1)
        r = self.web.post("/clientes/baja", data={"token": self.TOKEN, "cliente": "1"})
        self.assertIn("hecho=baja", r.headers["Location"])
        ana = self.db.obtener_cliente(1)
        self.assertEqual((ana["estado"], ana["opt_in"]), ("BAJA", 0))
        self.assertEqual(self.db.obtener_envio(1)["estado"], "BLOQUEADO")
        self.assertIn("Listo: no recibirá", self.web.get("/importar?hecho=baja").get_data(as_text=True))
        self.web.post("/clientes/baja", data={"token": self.TOKEN, "telefono": "987 654 321"})   # no está en la lista
        self.assertEqual(self.db.obtener_cliente_por_telefono("+51987654321")["estado"], "BAJA")
        r = self.web.post("/clientes/baja", data={"token": self.TOKEN, "telefono": "123"})
        self.assertIn("numero_malo", r.headers["Location"])
        r = self.web.post("/clientes/reactivar", data={"token": self.TOKEN, "cliente": "1"})   # sin la casilla
        self.assertIn("sin_permiso", r.headers["Location"])
        self.assertEqual(self.db.obtener_cliente(1)["estado"], "BAJA")
        self.web.post("/clientes/reactivar", data={"token": self.TOKEN, "cliente": "1", "pidio": "si"})
        ana = self.db.obtener_cliente(1)
        self.assertEqual((ana["estado"], ana["opt_in"]), ("ACTIVO", 1))
        self.assertEqual(self.db.obtener_envio(1)["estado"], "BLOQUEADO")      # lo ya bloqueado no revive
        self.assertTrue(self.db.consultar("SELECT 1 FROM log_errores WHERE codigo = 'REACTIVACION_MANUAL'"))
        self.assertEqual(self.web.post("/clientes/reactivar", data={"token": self.TOKEN, "cliente": "1",
                                                                    "pidio": "si"}).status_code, 404)

    def test_bajas_sin_telefono_se_ven_en_clientes(self):
        self.db.guardar_baja_pendiente("PE.123", "TEXTO:STOP")
        self.assertIn("no sé quiénes son", self.web.get("/importar").get_data(as_text=True))

    def test_reanudar_un_envio_frenado(self):
        self.enviar()
        self.db.actualizar_estado_campana(1, "DETENIDA", "Tasa de fallos alta")
        trabajador.campana_autorizada(self.db) and self.db.guardar_ajuste(trabajador.CLAVE_FECHA, 0)
        texto = self.web.post("/plan", data=self.datos).get_data(as_text=True)
        self.assertIn("Reanudar", texto)
        self.assertNotIn('name="confirmacion"', texto)
        self.assertIn("Se detuvo por seguridad", self.web.get("/historial").get_data(as_text=True))
        r = self.web.post("/reanudar", data={"token": self.TOKEN, "campana": "1", "confirmacion": "si"})
        self.assertIn("REANUDAR", self.web.get(r.headers["Location"]).get_data(as_text=True))
        r = self.web.post("/reanudar", data={"token": self.TOKEN, "campana": "1", "confirmacion": "reanudar"})
        self.assertIn("campana=oferta_gusanito_x", r.headers["Location"])
        self.assertIn('name="confirmacion"', self.web.post("/plan", data=self.datos).get_data(as_text=True))
        self.assertEqual(self.enviar().status_code, 303)
        self.assertEqual(self.db.obtener_campana(1)["estado"], "PROGRAMADA")
        with self.web.session_transaction() as s:
            self.assertNotIn("reanudar", s)

    def test_reanudar_el_mismo_dia_envia_lo_que_falta_y_explica_los_no_entregados(self):
        """Caso real del 16/12: frenado por 2 no entregados (131049 y 130472); al reanudar no salía nada."""
        import webhook_server
        for i in range(3, 26):
            _comun.crear_cliente(self.db, f"Cli{i}", _comun.telefono_falso(i), segmento="prueba_real")
        plan = self.web.post("/plan", data=self.datos).get_data(as_text=True)
        self.enviar(hoy_n=re.search(r'name="hoy_n" value="(\d+)"', plan).group(1))
        self.trabajar()
        with self.db._conexion() as c:                      # 8 quedaron sin salir cuando frenó
            c.execute("""UPDATE envios SET estado = 'PENDIENTE', message_id_meta = NULL, fecha_envio = NULL
                         WHERE id > 18""")
        for mid, codigo in (("wamid.10", 131049), ("wamid.12", 130472)):
            webhook_server.procesar_status(self.db, {"id": mid, "status": "failed", "recipient_id": "51",
                                                     "errors": [{"code": codigo, "title": "x"}]})
        self.db.actualizar_estado_campana(1, "DETENIDA", "La tasa de fallos es 11.1% (2 de 18)")
        estado = self.web.get("/api/estado?id=1").get_json()
        motivos = {g["codigo"]: g for g in estado["no_entregados"]}
        self.assertEqual(set(motivos), {"131049", "130472"})
        self.assertIn("ya recibió suficientes", motivos["131049"]["que"])
        self.assertFalse(motivos["131049"]["de_lista"])
        self.assertTrue(any(p["motivo"] for p in estado["personas"]))
        self.web.post("/reanudar", data={"token": self.TOKEN, "campana": "1", "confirmacion": "reanudar"})
        plan = self.web.post("/plan", data=self.datos).get_data(as_text=True)
        self.assertIn("Se enviará a 8 personas hoy", plan)              # antes decía «Hoy no sale ningún mensaje»
        self.enviar(hoy_n="8")
        self.assertEqual(trabajador.campana_autorizada(self.db), 1)
        ClienteFalso.enviados = []
        self.trabajar()
        self.assertEqual(len(ClienteFalso.enviados), 8)

    def test_crear_lista_subir_excel_y_escribirle(self):
        r = self.web.post("/listas/crear", data={"token": self.TOKEN, "nombre": "Mamás del colegio"})
        self.assertIn("lista=mamas_del_colegio", r.headers["Location"])
        r = self.web.post("/listas/crear", data={"token": self.TOKEN, "nombre": "mamás del colegio"})
        self.assertIn("Ya existe", self.web.get(r.headers["Location"]).get_data(as_text=True))
        inicio = self.web.get("/").get_data(as_text=True)
        self.assertIn("Sin clientes todavía:", inicio)
        self.assertNotIn('value="mamas_del_colegio"', inicio)              # vacía: no se puede elegir
        csv = io.BytesIO("nombre,telefono,opt_in\nEva,987654321,SI\n".encode())
        texto = self.web.post("/importar", data={"token": self.TOKEN, "accion": "importar", "lista": "mamas_del_colegio",
                                                 "archivo": (csv, "c.csv")}).get_data(as_text=True)
        self.assertIn("en la lista «Mamás del colegio»", texto)
        self.assertEqual(self.db.obtener_cliente_por_telefono("+51987654321")["segmento"], "mamas_del_colegio")
        inicio = self.web.get("/").get_data(as_text=True)
        self.assertIn('value="mamas_del_colegio"', inicio)
        self.assertIn('"mamas_del_colegio": "mamas_del_colegio_2026-11-27"', inicio)     # nombre automático
        texto = self.web.post("/plan", data={**self.datos, "segmento": "mamas_del_colegio"}).get_data(as_text=True)
        self.assertIn("Se enviará a 1 persona hoy", texto)
        self.assertIn("Mamás del colegio", self.web.get("/importar").get_data(as_text=True))
        self.web.post("/listas/renombrar", data={"token": self.TOKEN, "lista": "mamas_del_colegio", "nombre": "Mamás 2027"})
        self.assertEqual(self.db.nombre_lista("mamas_del_colegio"), "Mamás 2027")
        r = self.web.post("/listas/renombrar", data={"token": self.TOKEN, "lista": "mamas_del_colegio",
                                                     "nombre": "contactos de prueba"})
        self.assertIn("Ya existe", self.web.get(r.headers["Location"]).get_data(as_text=True))
        texto = self.web.get("/importar?ver=mamas_del_colegio").get_data(as_text=True)
        self.assertIn("Lista «Mamás 2027» (1)", texto)
        self.assertNotIn("Ana0", texto)
        self.web.post("/listas/borrar", data={"token": self.TOKEN, "lista": "mamas_del_colegio"})
        self.assertNotIn("mamas_del_colegio", [l["clave"] for l in self.db.listas()])
        eva = self.db.obtener_cliente_por_telefono("+51987654321")
        self.assertEqual((eva["segmento"], eva["estado"]), ("", "ACTIVO"))         # el cliente no se borra

    def test_quitar_a_alguien_de_una_lista(self):
        self.db.upsert_cliente("Ana0", _comun.telefono_falso(0), True, "prueba_real|profesores")
        self.web.post("/listas/quitar", data={"token": self.TOKEN, "cliente": "1", "lista": "prueba_real"})
        self.assertEqual(self.db.obtener_cliente(1)["segmento"], "profesores")

    def test_cancelar_los_que_faltan(self):
        cid = self.db.crear_campana("vieja", "plantilla_oferta_gusanito", "2x1", "hoy", flyer_path="flyers/f.jpg")
        for cliente in (1, 2, 3):
            self.db.crear_envio_pendiente(cliente, cid)
        self.db.marcar_enviado(1, "wamid.1", _comun.AHORA)
        self.assertIn("Cancelar", self.web.get("/historial").get_data(as_text=True))
        r = self.web.post("/cancelar-pendientes", data={"token": self.TOKEN, "campana": str(cid)})
        self.assertIn("se quitaron 2 mensajes", self.web.get(r.headers["Location"]).get_data(as_text=True))
        st = self.db.estadisticas_campana(cid)
        self.assertEqual((st["total"], st["PENDIENTE"], st["ENVIADO"]), (1, 0, 1))
        self.assertEqual(self.db.obtener_campana(cid)["estado"], "COMPLETADA")

    def test_no_cancela_un_envio_en_curso(self):
        self.enviar()
        r = self.web.post("/cancelar-pendientes", data={"token": self.TOKEN, "campana": "1"})
        self.assertIn("está en curso", self.web.get(r.headers["Location"]).get_data(as_text=True))
        self.assertEqual(self.db.estadisticas_campana(1)["PENDIENTE"], 3)

    def test_gastos_y_presupuesto(self):
        cid = self.db.crear_campana("vieja", "plantilla_oferta_gusanito", "2x1", "hoy", flyer_path="flyers/f.jpg")
        for i, estado in ((1, "delivered"), (2, "read"), (3, None)):
            self.db.crear_envio_pendiente(i, cid)
            self.db.marcar_enviado(i, f"wamid.{i}", _comun.AHORA)
            if estado:
                self.db.actualizar_estado_webhook(f"wamid.{i}", estado)
        self.assertEqual(self.db.mensajes_cobrados(campana_id=cid), 2)      # el no entregado no se cobra
        self.assertEqual(self.web.get(f"/api/estado?id={cid}").get_json()["costo"], "S/ 0.48 (US$ 0.14)")
        self.web.post("/presupuesto", data={"token": self.TOKEN, "monto": "10", "cambio": "3.5"})
        texto = self.web.get("/historial").get_data(as_text=True)
        self.assertIn("Te quedan S/ 9.51", texto)
        self.assertIn("S/ 0.49 (US$ 0.14)", texto)
        self.assertIn("S/ 0.49", self.web.get("/").get_data(as_text=True))
        r = self.web.post("/presupuesto", data={"token": self.TOKEN, "cambio": "35"})
        self.assertIn("entre 1 y 10", self.web.get(r.headers["Location"]).get_data(as_text=True))

    def test_progreso_sin_envio_en_curso_no_muestra_uno_viejo(self):
        self.db.crear_campana("vieja", "plantilla_oferta_gusanito", "2x1", "hoy", flyer_path="flyers/f.jpg")
        d = self.web.get("/api/estado").get_json()
        self.assertEqual((d["titular"], d["vacio"], d["campana"]), ("No hay ningún envío en curso", True, "-"))
        self.enviar()
        d = self.web.get("/api/estado").get_json()
        self.assertEqual((d["campana"], d["vacio"], d["lista"]), ("oferta_gusanito_x", False, "Lista: Contactos de prueba"))

    def test_solo_se_ofrecen_plantillas_aprobadas_con_su_vista_previa(self):
        class SoloAprobadas(ClienteFalso):
            def verificar_plantilla_aprobada(self, nombre):
                if nombre == "plantilla_oferta_gusanito_v2":
                    raise interfaz.PlantillaNoAprobada("no existe")
                if nombre == "plantilla_nuevo_ingreso":
                    return {"components": [{"type": "HEADER", "format": "IMAGE"}, {"type": "BODY", "text": "Hola {{1}}"},
                                           {"type": "FOOTER", "text": "Responde STOP"},
                                           {"type": "BUTTONS", "buttons": [{"type": "QUICK_REPLY", "text": "No recibir más"}]}]}
                return super().verificar_plantilla_aprobada(nombre)
        with mock.patch.object(interfaz, "WhatsAppClient", SoloAprobadas):
            texto = self.web.get("/").get_data(as_text=True)
        self.assertNotIn('value="plantilla_oferta_gusanito_v2"', texto)
        self.assertIn("Esperando aprobación de Meta", texto)
        self.assertIn('"pie": "Responde STOP"', texto)
        self.assertIn("Con flyer y botón para darse de baja", texto)

    def test_desde_historial_se_puede_volver(self):
        self.assertIn("Volver al historial", self.web.get("/progreso?id=1").get_data(as_text=True))
        self.assertNotIn("Volver al historial", self.web.get("/progreso").get_data(as_text=True))

    def test_direccion_secreta_de_tarea_lanza_al_enviador(self):
        url = re.search(r'value="https?://[^/]+(/tarea/[^"]+)"', self.web.get("/cuenta").get_data(as_text=True)).group(1)
        anonimo = interfaz.app.test_client()                         # el servicio externo no tiene sesión
        self.assertEqual(anonimo.get("/tarea/clave-falsa").status_code, 404)
        self.assertEqual(self.lanzados, [])
        r = anonimo.get(url)
        self.assertEqual((r.status_code, r.get_data(as_text=True)), (200, "ok"))
        anonimo.get(url)                                              # dos visitas seguidas: un solo arranque
        self.assertEqual(self.lanzados, [1])

    def test_webhook_de_meta_vive_dentro_de_la_app(self):
        from werkzeug.test import Client
        with mock.patch.object(config, "WEBHOOK_VERIFY_TOKEN", "verifica"):
            http = Client(interfaz.aplicacion_completa())
            r = http.get("/meta/webhook?hub.mode=subscribe&hub.verify_token=verifica&hub.challenge=777")
        self.assertEqual((r.status_code, r.get_data(as_text=True)), (200, "777"))


class TestMensajes(Base):
    TOKEN = "t"

    def setUp(self):
        super().setUp()
        antes = (dict(templates.PLANTILLAS), set(config.PLANTILLAS_PERMITIDAS))

        def restaurar():
            templates.PLANTILLAS.clear(); templates.PLANTILLAS.update(antes[0])
            config.PLANTILLAS_PERMITIDAS.clear(); config.PLANTILLAS_PERMITIDAS.update(antes[1])
        self.addCleanup(restaurar)
        self.creadas, self.editadas, self.borradas = [], [], []
        self.estado_meta = "PENDING"
        creadas, editadas, borradas, prueba = self.creadas, self.editadas, self.borradas, self

        class ClienteMeta(ClienteFalso):
            app_id = "1"

            def obtener_plantilla(self, nombre):
                vivas = [c["name"] for c in creadas if c["name"] not in borradas]
                return {"id": "ID_" + nombre, "status": prueba.estado_meta, "category": "MARKETING",
                        "language": "es"} if nombre in vivas else None

            def editar_plantilla(self, plantilla_id, componentes):
                editadas.append((plantilla_id, componentes))
                return {"success": True}

            def borrar_plantilla(self, nombre):
                borradas.append(nombre)
                return {"success": True}

            def obtener_handle_ejemplo(self, ruta):
                return "HANDLE"

            def crear_plantilla(self, payload):
                creadas.append(payload)
                return {"id": "1", "status": "PENDING", "category": "MARKETING"}
        for objeto, nombre, valor in ((interfaz, "WhatsAppClient", ClienteMeta), (config, "APP_ID", "1")):
            parche = mock.patch.object(objeto, nombre, valor)
            parche.start()
            self.addCleanup(parche.stop)
        self.web = interfaz.app.test_client()
        with self.web.session_transaction() as sesion:
            sesion.update(usuario="ana", csrf=self.TOKEN)
        self.datos = {"token": self.TOKEN, "titulo": "Fin de semana", "imagen": "si", "flyer": "f.jpg", "baja": "si",
                      "texto": "Hola [nombre] 🐛 este fin de semana Gusanito Lector tiene [oferta], "
                               "aprovecha hasta [fecha]. ¿Te separo alguno?"}

    def test_crear_un_mensaje_lo_manda_a_meta_y_queda_en_revision(self):
        r = self.web.post("/mensajes/crear", data=self.datos)
        self.assertEqual(r.status_code, 303)
        p = self.creadas[0]
        self.assertEqual(p["name"], "gusanito_fin_de_semana")
        self.assertEqual([c["type"] for c in p["components"]], ["HEADER", "BODY", "FOOTER", "BUTTONS"])
        self.assertIn("Hola {{1}}", p["components"][1]["text"])
        self.assertEqual(p["components"][3]["buttons"][0]["text"], "No recibir más")
        texto = self.web.get("/mensajes?hecho=creada").get_data(as_text=True)
        self.assertIn("Fin de semana", texto)
        self.assertIn("En revisión de Meta", texto)
        self.assertEqual(len(self.db.plantillas_propias()), 1)
        # al abrir otra vez la base (otro proceso del hosting) sigue disponible para enviar
        templates.PLANTILLAS.pop("gusanito_fin_de_semana")
        Database()
        self.assertIn("gusanito_fin_de_semana", templates.PLANTILLAS)
        self.assertIn("gusanito_fin_de_semana", config.PLANTILLAS_PERMITIDAS)
        self.assertEqual(templates.payloads_botones("gusanito_fin_de_semana"), [config.PAYLOAD_NO_RECIBIR])
        r = self.web.post("/mensajes/crear", data=self.datos)               # mismo nombre
        self.assertIn("Ya tienes un mensaje llamado", r.get_data(as_text=True))

    def test_mensaje_con_boton_que_abre_una_pagina(self):
        datos = {**self.datos, "titulo": "Sorteo", "enlace_texto": "Participar en el sorteo",
                 "enlace_url": "https://gusanitolector.pe/sorteo/"}
        self.assertEqual(self.web.post("/mensajes/crear", data=datos).status_code, 303)
        botones = self.creadas[0]["components"][-1]["buttons"]
        self.assertEqual(botones, [{"type": "URL", "text": "Participar en el sorteo",
                                    "url": "https://gusanitolector.pe/sorteo/"},
                                   {"type": "QUICK_REPLY", "text": "No recibir más"}])
        fila = self.db.plantillas_propias()[0]
        self.assertEqual((fila["enlace_texto"], fila["enlace_url"]),
                         ("Participar en el sorteo", "https://gusanitolector.pe/sorteo/"))
        templates.PLANTILLAS.pop("gusanito_sorteo")
        Database()                                           # otro proceso lo vuelve a cargar con su botón
        self.assertEqual(templates.PLANTILLAS["gusanito_sorteo"].enlace,
                         ("Participar en el sorteo", "https://gusanitolector.pe/sorteo/"))
        self.assertIn("https://gusanitolector.pe/sorteo/", self.web.get("/mensajes").get_data(as_text=True))
        self.assertIn("«Participar en el sorteo» que abre", self.db.leer_actividad()[0]["texto"])

    def test_se_puede_crear_sin_el_boton_de_baja(self):
        sin_casilla = {k: v for k, v in self.datos.items() if k != "baja"}      # casilla desmarcada: no llega
        datos = {**sin_casilla, "titulo": "Ruleta", "enlace_texto": "Gira la ruleta",
                 "enlace_url": "https://gusanitolector.pe/ruleta/"}
        self.assertEqual(self.web.post("/mensajes/crear", data=datos).status_code, 303)
        componentes = self.creadas[0]["components"]
        self.assertEqual(componentes[-2], {"type": "FOOTER", "text": templates.FOOTER_TEXTO})   # STOP sigue
        self.assertEqual(componentes[-1]["buttons"], [{"type": "URL", "text": "Gira la ruleta",
                                                       "url": "https://gusanitolector.pe/ruleta/"}])
        self.assertEqual(templates.payloads_botones("gusanito_ruleta"), [])
        self.assertIn("SIN el botón «No recibir más»", self.db.leer_actividad()[0]["texto"])
        templates.PLANTILLAS.pop("gusanito_ruleta")
        Database()                                                                  # recargada: sigue sin botón
        self.assertEqual(templates.PLANTILLAS["gusanito_ruleta"].botones, ())
        # sin enlace ni baja: no se manda un bloque de botones vacío (Meta lo rechaza)
        self.web.post("/mensajes/crear", data={**sin_casilla, "titulo": "Solo aviso"})
        self.assertEqual([c["type"] for c in self.creadas[1]["components"]], ["HEADER", "BODY", "FOOTER"])

    def test_boton_con_enlace_mal_escrito_no_se_manda_a_meta(self):
        for texto, url, aviso in (("Sorteo", "gusanitolector.pe/sorteo", "https://"),
                                  ("Sorteo", "http://gusanitolector.pe/sorteo/", "https://"),
                                  ("", "https://gusanitolector.pe/sorteo/", "texto del botón"),
                                  ("Sorteo", "", "dirección del botón"),
                                  ("Participa ya en nuestro gran sorteo", "https://gusanitolector.pe/", "hasta 25")):
            r = self.web.post("/mensajes/crear", data={**self.datos, "enlace_texto": texto, "enlace_url": url})
            self.assertEqual(r.status_code, 400)
            self.assertIn(aviso, r.get_data(as_text=True))
        self.assertEqual(self.creadas, [])

    def test_solo_texto_no_pide_flyer(self):
        self.web.post("/mensajes/crear", data={**self.datos, "imagen": "no", "flyer": ""})
        self.assertEqual([c["type"] for c in self.creadas[0]["components"]], ["BODY", "FOOTER", "BUTTONS"])

    def test_textos_que_meta_rechazaria_no_se_envian(self):
        malos = {"Hola [nombre], tenemos [oferta] hasta [fecha] para ti con mucho cariño hoy": "",
                 "Hola María, tenemos [oferta] hasta [fecha] para ti con mucho cariño hoy": "exactamente una vez",
                 "Hola [oferta] [nombre] hasta [fecha] para ti con mucho cariño hoy mismo": "en este orden",
                 "[nombre] tenemos [oferta] hasta [fecha] para ti con mucho cariño hoy mismo": "empiezan o terminan",
                 "Hola [nombre] [oferta] [fecha] ya": "muy corto"}
        for i, (texto, motivo) in enumerate(malos.items()):
            r = self.web.post("/mensajes/crear", data={**self.datos, "texto": texto, "titulo": f"Prueba {i}"})
            if motivo:
                self.assertEqual(r.status_code, 400, texto)
                self.assertIn(motivo, r.get_data(as_text=True), texto)
        self.assertEqual(len(self.creadas), 1)                 # solo el primero era válido

    def test_eliminar_flyer(self):
        (config.CARPETA_FLYERS / "viejo.png").write_bytes(b"x")
        cid = self.db.crear_campana("c", "plantilla_oferta_gusanito", "2x1", "hoy", flyer_path="flyers/f.jpg")
        r = self.web.post("/flyers/borrar", data={"token": self.TOKEN, "nombre": "f.jpg"})
        self.assertEqual(r.status_code, 409)                          # lo usa un envío sin terminar
        self.assertTrue((config.CARPETA_FLYERS / "f.jpg").is_file())
        self.assertEqual(self.web.post("/flyers/borrar", data={"token": self.TOKEN, "nombre": "viejo.png"}).status_code, 200)
        self.assertFalse((config.CARPETA_FLYERS / "viejo.png").exists())
        self.assertEqual(self.web.post("/flyers/borrar", data={"token": self.TOKEN, "nombre": "../g.db"}).status_code, 404)
        self.assertTrue(config.DB_PATH.is_file())
        self.db.actualizar_estado_campana(cid, "COMPLETADA")
        self.assertEqual(self.web.post("/flyers/borrar", data={"token": self.TOKEN, "nombre": "f.jpg"}).status_code, 200)
        self.assertIn("Eliminar", self.web.get("/").get_data(as_text=True)) if list(config.CARPETA_FLYERS.iterdir()) else None

    def test_ocultar_y_volver_a_mostrar(self):
        self.assertIn("plantilla_oferta_gusanito", self.web.get("/").get_data(as_text=True))
        r = self.web.post("/mensajes/ocultar", data={"token": self.TOKEN, "nombre": "plantilla_oferta_gusanito",
                                                     "ocultar": "si"})
        self.assertEqual(r.status_code, 303)
        self.assertNotIn('value="plantilla_oferta_gusanito"', self.web.get("/").get_data(as_text=True))
        self.assertIn("Oculto en Nuevo envío", self.web.get("/mensajes").get_data(as_text=True))
        self.assertIn("ocultó el mensaje", self.db.leer_actividad()[0]["texto"])
        self.web.post("/mensajes/ocultar", data={"token": self.TOKEN, "nombre": "plantilla_oferta_gusanito",
                                                 "ocultar": "no"})
        self.assertIn('value="plantilla_oferta_gusanito"', self.web.get("/").get_data(as_text=True))
        self.assertEqual(self.web.post("/mensajes/ocultar", data={"token": self.TOKEN, "nombre": "no_existe",
                                                                  "ocultar": "si"}).status_code, 404)

    def test_eliminar_un_mensaje_propio(self):
        self.web.post("/mensajes/crear", data=self.datos)
        nombre = "gusanito_fin_de_semana"
        # los que vienen con el programa no se eliminan
        self.assertEqual(self.web.post("/mensajes/borrar", data={"token": self.TOKEN,
                                                                 "nombre": "plantilla_oferta_gusanito"}).status_code, 404)
        cid = self.db.crear_campana("c", nombre, "2x1", "hoy")
        r = self.web.post("/mensajes/borrar", data={"token": self.TOKEN, "nombre": nombre})
        self.assertEqual(r.status_code, 409)                      # lo usa un envío sin terminar
        self.assertEqual(self.borradas, [])
        self.db.actualizar_estado_campana(cid, "COMPLETADA")
        self.assertEqual(self.web.post("/mensajes/borrar", data={"token": self.TOKEN, "nombre": nombre}).status_code, 303)
        self.assertEqual(self.borradas, [nombre])
        self.assertNotIn(nombre, templates.PLANTILLAS)
        self.assertNotIn(nombre, config.PLANTILLAS_PERMITIDAS)
        Database()                                                # otro proceso no lo vuelve a cargar
        self.assertNotIn(nombre, templates.PLANTILLAS)
        self.assertIn("eliminó el mensaje", self.db.leer_actividad()[0]["texto"])
        # el nombre queda bloqueado en Meta: uno nuevo con el mismo título usa otro
        self.web.post("/mensajes/crear", data=self.datos)
        self.assertNotEqual(self.creadas[-1]["name"], nombre)

    def test_editar_un_mensaje_cambia_texto_y_botones(self):
        self.web.post("/mensajes/crear", data=self.datos)
        nombre = "gusanito_fin_de_semana"
        pagina = self.web.get(f"/mensajes?editar={nombre}").get_data(as_text=True)
        self.assertIn("Editar «Fin de semana»", pagina)
        self.assertIn("Hola [nombre] 🐛 este fin de semana", pagina)        # el texto actual, con [nombre]
        cambio = {"token": self.TOKEN, "nombre": nombre, "flyer": "f.jpg",
                  "texto": "Hola [nombre] 🐛 vuelve el sorteo de Gusanito Lector con [oferta], "
                           "participa hasta [fecha]. ¡Suerte!",
                  "enlace_texto": "Participar", "enlace_url": "https://gusanitolector.pe/sorteo/"}  # sin baja
        r = self.web.post("/mensajes/editar", data=cambio)
        self.assertEqual(r.status_code, 400)                      # Meta aún lo revisa
        self.assertIn("todavía lo está revisando", r.get_data(as_text=True))
        self.assertEqual(templates.PLANTILLAS[nombre].enlace, ())  # quedó como estaba
        self.estado_meta = "APPROVED"
        self.assertEqual(self.web.post("/mensajes/editar", data=cambio).status_code, 303)
        plantilla_id, componentes = self.editadas[0]
        self.assertEqual(plantilla_id, "ID_" + nombre)
        self.assertEqual([c["type"] for c in componentes], ["HEADER", "BODY", "FOOTER", "BUTTONS"])
        self.assertEqual(componentes[-1]["buttons"], [{"type": "URL", "text": "Participar",
                                                       "url": "https://gusanitolector.pe/sorteo/"}])
        self.assertEqual(componentes[0]["example"]["header_handle"], ["HANDLE"])
        fila = self.db.plantilla_propia(nombre)
        self.assertEqual((fila["enlace_texto"], fila["con_baja"]), ("Participar", 0))
        templates.PLANTILLAS.pop(nombre)
        Database()                                                # recargado con el cambio
        self.assertIn("vuelve el sorteo", templates.renderizar_body(nombre, ["A", "B", "C"]))
        self.assertEqual(templates.PLANTILLAS[nombre].botones, ())
        self.assertIn("editó el mensaje «Fin de semana»", self.db.leer_actividad()[0]["texto"])
        # volver a poner la baja y quitar el enlace
        self.web.post("/mensajes/editar", data={**cambio, "enlace_texto": "", "enlace_url": "", "baja": "si"})
        self.assertEqual(self.editadas[1][1][-1]["buttons"], [{"type": "QUICK_REPLY", "text": "No recibir más"}])
        # los del programa no se editan
        self.assertEqual(self.web.post("/mensajes/editar", data={**cambio, "nombre": "plantilla_oferta_gusanito"}
                                       ).status_code, 404)

    def test_sin_app_id_avisa_que_hacer(self):
        with mock.patch.object(config, "APP_ID", ""):
            r = self.web.post("/mensajes/crear", data=self.datos)
        self.assertIn("agrega APP_ID", r.get_data(as_text=True))
        self.assertEqual(self.creadas, [])
        self.assertNotIn("gusanito_fin_de_semana", templates.PLANTILLAS)


class TestEntrar(Base):
    def setUp(self):
        super().setUp()
        usuarios.guardar(self.db, "Ana", "clave-larga-1")
        self.web = interfaz.app.test_client()

    def entrar(self, clave, usuario="ana", siguiente=""):
        self.web.get("/entrar")
        with self.web.session_transaction() as s:
            token = s["csrf"]
        return self.web.post("/entrar" + siguiente, data={"token": token, "usuario": usuario, "clave": clave})

    def test_sin_sesion_pide_entrar(self):
        r = self.web.get("/historial")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/entrar", r.headers["Location"])
        self.assertEqual(self.web.get("/api/estado").status_code, 401)
        self.assertEqual(self.web.post("/enviar", data={"token": ""}).status_code, 403)

    def test_entrar_y_salir(self):
        self.assertEqual(self.entrar("mala-clave").status_code, 401)
        r = self.entrar("clave-larga-1", siguiente="?siguiente=/historial")
        self.assertEqual((r.status_code, r.headers["Location"]), (303, "/historial"))
        self.assertEqual(self.web.get("/historial").status_code, 200)
        with self.web.session_transaction() as s:
            token = s["csrf"]
        self.web.post("/salir", data={"token": token})
        self.assertEqual(self.web.get("/historial").status_code, 302)

    def test_actividad_registra_quien_hizo_que(self):
        self.entrar("mala-clave")
        self.entrar("clave-larga-1")
        with self.web.session_transaction() as s:
            token = s["csrf"]
        self.web.post("/listas/crear", data={"token": token, "nombre": "Mamás del colegio"})
        self.web.post("/presupuesto", data={"token": token, "monto": "70"})
        textos = [f["texto"] for f in self.db.leer_actividad()]
        self.assertTrue(textos[-1].startswith("Intento fallido de entrar como «ana»"))
        self.assertIn("Ana entró a la página.", textos)
        self.assertIn("Ana creó la lista «Mamás del colegio».", textos)
        self.assertIn("Ana cambió presupuesto mensual S/ 70.00.", textos)
        self.assertEqual({f["usuario"] for f in self.db.leer_actividad("ana")}, {"Ana", "ana"})
        pagina = self.web.get("/actividad?persona=Ana").get_data(as_text=True)
        self.assertIn("Hoy", pagina)
        self.assertIn("Mamás del colegio", pagina)
        self.assertIn("Intento fallido", self.web.get("/actividad").get_data(as_text=True))
        self.web.post("/salir", data={"token": token})
        self.assertEqual(self.web.get("/actividad").status_code, 302)          # solo con sesión
        self.assertEqual(self.db.leer_actividad()[0]["texto"], "Ana salió.")

    def test_no_redirige_fuera_del_sitio(self):
        r = self.entrar("clave-larga-1", siguiente="?siguiente=//malo.example/x")
        self.assertEqual(r.headers["Location"], "/")

    def test_bloquea_tras_cinco_fallos(self):
        for _ in range(usuarios.MAX_INTENTOS):
            self.entrar("mala-clave")
        r = self.entrar("clave-larga-1")
        self.assertEqual(r.status_code, 401)
        self.assertIn("Demasiados intentos", r.get_data(as_text=True))

    def test_cambiar_contrasena(self):
        self.entrar("clave-larga-1")
        with self.web.session_transaction() as s:
            token = s["csrf"]
        datos = {"token": token, "actual": "clave-larga-1", "nueva": "otra-clave-2", "repetir": "otra-clave-2"}
        self.assertIn("no es correcta", self.web.post("/cuenta", data={**datos, "actual": "x"}).get_data(as_text=True))
        self.assertIn("no coinciden", self.web.post("/cuenta", data={**datos, "repetir": "y"}).get_data(as_text=True))
        self.assertIn("tu contraseña cambió", self.web.post("/cuenta", data=datos).get_data(as_text=True))
        self.assertEqual(usuarios.comprobar(self.db, "ANA", "otra-clave-2")[0], "Ana")

    def test_agregar_y_quitar_personas(self):
        self.entrar("clave-larga-1")
        with self.web.session_transaction() as sesion:
            token = sesion["csrf"]
        self.web.post("/usuarios/agregar", data={"token": token, "usuario": "marlyn", "clave": "otra-clave-9",
                                                 "repetir": "otra-clave-9"})
        self.assertEqual(usuarios.comprobar(self.db, "marlyn", "otra-clave-9")[0], "marlyn")
        r = self.web.post("/usuarios/agregar", data={"token": token, "usuario": "MARLYN", "clave": "x" * 9, "repetir": "x" * 9})
        self.assertIn("Ya existe", self.web.get(r.headers["Location"]).get_data(as_text=True))
        r = self.web.post("/usuarios/borrar", data={"token": token, "usuario": "Ana"})
        self.assertIn("a ti mismo", self.web.get(r.headers["Location"]).get_data(as_text=True))
        self.web.post("/usuarios/borrar", data={"token": token, "usuario": "marlyn"})
        self.assertIsNone(usuarios.comprobar(self.db, "marlyn", "otra-clave-9")[0])

    def test_primera_cuenta_solo_con_codigo_y_sin_usuarios(self):
        def post(**datos):
            self.web.get("/entrar")
            with self.web.session_transaction() as sesion:
                token = sesion["csrf"]
            return self.web.post("/primera-cuenta", data={"token": token, "usuario": "jose", "clave": "clave-nueva-1",
                                                          "repetir": "clave-nueva-1", "codigo": "codigo-secreto-123", **datos})
        with mock.patch.object(config, "CODIGO_INSTALACION", "codigo-secreto-123"):
            self.assertEqual(post().status_code, 403)                  # ya hay usuarios (Ana)
            usuarios.borrar(self.db, "Ana")
            self.assertIn("Crear la primera cuenta", self.web.get("/entrar").get_data(as_text=True))
            self.assertIn("no es correcto", post(codigo="otro").get_data(as_text=True))
            r = post()
            self.assertEqual(r.status_code, 303)
            self.assertEqual(self.web.get("/historial").status_code, 200)        # quedó dentro
            self.assertEqual(post(usuario="intruso").status_code, 403)          # ya no se puede repetir
        usuarios.borrar(self.db, "jose")
        with mock.patch.object(config, "CODIGO_INSTALACION", ""):
            self.assertEqual(post().status_code, 403)                  # sin código en .env, nadie puede
            self.assertIn("CODIGO_INSTALACION=", self.web.get("/entrar").get_data(as_text=True))

    def test_usuario_y_clave_validos(self):
        for usuario, clave in (("con espacio", "clave-larga-1"), ("", "clave-larga-1"), ("luis", "corta")):
            with self.assertRaises(usuarios.ClaveInvalida):
                usuarios.guardar(self.db, usuario, clave)
        self.assertNotIn("clave-larga-1", str(self.db.consultar("SELECT * FROM usuarios")))


class TestTrabajador(Base):
    def _autorizada(self):
        cid = self.db.crear_campana("c", "plantilla_oferta_gusanito", "2x1", "hoy", flyer_path="flyers/f.jpg",
                                    media_id="MEDIA")
        main.preparar_envio(self.db, self.db.obtener_campana(cid), True)
        trabajador.autorizar(self.db, cid)
        return cid

    def test_sin_autorizacion_de_hoy_no_hace_nada(self):
        self.assertEqual(self.trabajar(), "SIN_TRABAJO")
        self._autorizada()
        self.db.guardar_ajuste(trabajador.CLAVE_FECHA, 20261126)          # confirmado ayer
        self.assertEqual(self.trabajar(), "SIN_TRABAJO")
        self.assertEqual(ClienteFalso.enviados, [])

    def test_una_copia_de_la_base_por_dia(self):
        carpeta = config.BASE_DIR / "backups"
        self.trabajar()
        self.trabajar()
        self.assertEqual(len(list(carpeta.glob("*.db"))), 1)
        for i in range(70):
            (carpeta / f"gusanito_2026-01-01_00-00-{i:02d}.db").write_bytes(b"")
        self.db.guardar_ajuste(trabajador.CLAVE_RESPALDO, 0)
        self.trabajar()
        quedan = sorted(p.name for p in carpeta.glob("*.db"))
        self.assertEqual(len(quedan), main.RESPALDOS_A_CONSERVAR)
        self.assertFalse(quedan[-1].startswith("gusanito_2026-01-01"))     # la nueva no se borra

    def test_un_solo_trabajador_a_la_vez(self):
        self._autorizada()
        otro = trabajador.Bloqueo(trabajador.ruta_bloqueo())
        self.assertTrue(otro.tomar())
        try:
            self.assertEqual(self.trabajar(), "OCUPADO")
        finally:
            otro.soltar()
        self.assertEqual(ClienteFalso.enviados, [])

    def test_mensaje_cortado_no_se_repite(self):
        cid = self._autorizada()
        envio = self.db.listar_envios_pendientes(cid)[0]
        self.db.guardar_ajuste(trabajador.CLAVE_EN_VUELO, envio["id"])     # el proceso murió enviando
        self.trabajar()
        self.assertEqual(self.db.obtener_envio(envio["id"])["estado"], "FALLIDO")
        self.assertNotIn(envio["telefono_e164"], ClienteFalso.enviados)
        self.assertEqual(len(ClienteFalso.enviados), 2)

    def test_detener_antes_de_empezar(self):
        self._autorizada()
        trabajador.pedir_detener(self.db)
        self.assertEqual(self.trabajar(), "DETENIDO")
        self.assertEqual(ClienteFalso.enviados, [])
        self.assertIsNone(trabajador.campana_autorizada(self.db))


class TestPausa(Base):
    def _main(self, *args):
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(main, "confirmar", return_value=True), \
                mock.patch.object(main, "_silenciar_consola"), \
                mock.patch.object(main.SenderAgent, "_dormir", lambda *_: None), \
                mock.patch.object(config, "configurar_logging"):
            return main.main(list(args))

    def _campana(self, motivo=None):
        cid = self.db.crear_campana("c", "plantilla_oferta_gusanito", "2x1", "hoy", flyer_path="flyers/f.jpg")
        if motivo:
            self.db.actualizar_estado_campana(cid, "DETENIDA", motivo)

    def test_manana_continua_una_pausa(self):
        self._campana()
        self.assertEqual(self._main("pausa", "--campaña=c"), 0)
        self.assertEqual(self._main("mañana", "--campaña=c"), 0)
        self.assertEqual(len(ClienteFalso.enviados), 3)

    def test_manana_no_se_salta_un_freno(self):
        self._campana("Tasa de fallos alta")
        self.assertEqual(self._main("mañana", "--campaña=c"), 1)
        self.assertEqual(ClienteFalso.enviados, [])


class TestComponentes(unittest.TestCase):
    def _componentes(self, aprobada):
        cliente = WhatsAppClient(token="t", phone_number_id="1", waba_id="1")
        cliente._plantillas_ok["plantilla_recordatorio_oferta"] = {"components": aprobada}
        with mock.patch.object(cliente, "_request", return_value={"messages": [{"id": "w"}]}) as pedido:
            cliente.enviar_plantilla_marketing("+51987654321", "plantilla_recordatorio_oferta", ["a", "b", "c"],
                                               "M", payloads_botones=templates.payloads_botones())
        return [c["type"] for c in pedido.call_args.kwargs["json"]["template"]["components"]]

    def test_el_mensaje_copia_la_estructura_aprobada(self):
        botones = {"type": "BUTTONS", "buttons": [{"type": "QUICK_REPLY"}] * 2}
        self.assertEqual(self._componentes([{"type": "BODY"}]), ["body"])
        self.assertEqual(self._componentes([{"type": "HEADER", "format": "IMAGE"}, {"type": "BODY"}]),
                         ["header", "body"])
        self.assertEqual(self._componentes([{"type": "HEADER", "format": "IMAGE"}, {"type": "BODY"}, botones]),
                         ["header", "body", "button", "button"])

    def test_con_boton_de_enlace_la_baja_usa_su_posicion_real(self):
        cliente = WhatsAppClient(token="t", phone_number_id="1", waba_id="1")
        cliente._plantillas_ok["plantilla_recordatorio_oferta"] = {"components": [
            {"type": "BODY"}, {"type": "BUTTONS", "buttons": [{"type": "URL"}, {"type": "QUICK_REPLY"}]}]}
        with mock.patch.object(cliente, "_request", return_value={"messages": [{"id": "w"}]}) as pedido:
            cliente.enviar_plantilla_marketing("+51987654321", "plantilla_recordatorio_oferta", ["a", "b", "c"],
                                               "M", payloads_botones=[config.PAYLOAD_NO_RECIBIR])
        boton = pedido.call_args.kwargs["json"]["template"]["components"][-1]
        self.assertEqual((boton["sub_type"], boton["index"]), ("quick_reply", "1"))   # el enlace es el 0

    def test_132018_detiene_la_campana(self):
        self.assertEqual(clasificar_error(132018)["accion"], "DETENER_CAMPANA")


if __name__ == "__main__":
    unittest.main()
