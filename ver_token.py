# -*- coding: utf-8 -*-
"""ver_token.py - Verifica token y número sin enviar mensajes."""
import config
from whatsapp_client import WhatsAppClient, ErrorMeta

def main():
    config.configurar_logging()
    try:
        config.validar(requiere_api=True)
        c = WhatsAppClient()
        info = c.consultar_numero()
        print("Token válido ✅")
        print(f"Número: {info.get('display_phone_number')}")
        print(f"Nombre verificado: {info.get('verified_name')}")
        print(f"Calidad: {info.get('quality_rating')}")
        print(f"Tier: {info.get('code_verification_status')}")
        print(f"Estado: {info.get('account_mode')}")
    except (config.ConfigError, ErrorMeta) as e:
        print(f"ERROR: {e}")
        print("Esto es normal si WHATSAPP_TOKEN todavía está vacío en .env")

if __name__ == "__main__":
    main()