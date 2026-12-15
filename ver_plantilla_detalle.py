import config, requests, json
config.configurar_logging()
url = f"{config.GRAPH_BASE_URL}/{config.WABA_ID}/message_templates"
params = {"fields": "name,language,status,category,components", "limit": 50}
headers = {"Authorization": f"Bearer {config.WHATSAPP_TOKEN}"}
r = requests.get(url, params=params, headers=headers, timeout=30)
data = r.json()
for t in data.get("data", []):
    if t["name"] == "oferta_gusanito_cuentos":
        print(json.dumps(t, indent=2, ensure_ascii=False))