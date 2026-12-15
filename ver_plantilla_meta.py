from whatsapp_client import WhatsAppClient
import json, config
config.configurar_logging()
c = WhatsAppClient()
t = c.obtener_plantilla("oferta_gusanito_cuentos")
print(json.dumps(t, indent=2, ensure_ascii=False))