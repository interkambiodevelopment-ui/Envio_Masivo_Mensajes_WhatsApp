# Gusanito Lector – Envío de ofertas por WhatsApp (Cloud API oficial de Meta)

Sistema para enviar tu flyer + oferta a tus clientes **sin spam y sin arriesgar tu número**:
solo la API oficial, solo plantillas MARKETING aprobadas, solo clientes con consentimiento,
máximo 180 personas por día, solo de 09:00 a 19:00 (hora de Lima), con dry-run y confirmación S/N.

> **Para usarlo desde varias PCs, instálalo en el hosting: sigue [INSTALAR_CPANEL.md](INSTALAR_CPANEL.md).**
> Ahí la página queda en internet con usuario y contraseña, el servidor envía solo y recibe los avisos de Meta
> las 24 horas. Los pasos de Meta de este README (3 a 8 y 10) siguen valiendo igual.

> **Manuales:** [Manual de uso (PDF, con capturas)](docs/manual_de_uso/Manual_de_uso.pdf) para quienes usan la
> página, y [Manual técnico](docs/MANUAL_TECNICO.md) para quien la instala o mantiene.

> Los nombres de los menús de Meta cambian de vez en cuando. Si no encuentras uno, busca el
> equivalente. Lo importante son los datos que anotas en cada paso.

## Estructura

```text
gusanito/
├── config.py  database.py  whatsapp_client.py  templates.py  importer.py
├── guardian_agent.py  scheduler_agent.py  sender_agent.py
├── webhook_server.py  dashboard.py  main.py  interfaz.py
├── trabajador.py      <- el que envía (lo lanza la página; en el hosting, también el cron)
├── usuarios.py        <- cuentas para entrar a la página
├── passenger_wsgi.py  <- arranque en el hosting (cPanel)
├── empaquetar.py      <- arma el zip para subir al hosting
├── web/               <- las pantallas de la página
├── requirements.txt  .env.example  .gitignore  clientes_ejemplo.csv
├── flyers/        <- aquí pones tus flyers (JPG o PNG, máximo 5 MB)
├── tests/         <- _comun.py y test_*.py
├── logs/  datos/  <- se crean solos
└── gusanito.db    <- se crea solo (tu base de datos: haz copias)
```

## 1. Instalación en Windows

Necesitas Python 3.9 o superior (python.org; marca "Add Python to PATH").

```text
cd C:\ruta\a\gusanito
py -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
```

Abre `.env` con el Bloc de notas. Lo irás completando en los pasos siguientes.

## 2. Lo que necesitas antes de empezar

- Una cuenta de Facebook personal (administrará el negocio en Meta).
- Un **número peruano dedicado** que reciba SMS o llamada. Recomendado: una línea nueva.
  Si ese número ya está en la app de WhatsApp o WhatsApp Business, tendrás que eliminar esa cuenta
  antes de registrarlo en la API. Un mismo número no puede estar en la app y en la API a la vez.
- Una tarjeta de crédito o débito internacional para pagar los mensajes.
- Tu lista de clientes con su consentimiento (paso 11).

## 3. Crear la App en Meta for Developers

1. Entra a https://developers.facebook.com con tu cuenta de Facebook. Si es tu primera vez,
   completa el registro como desarrollador.
2. **Mis apps → Crear app**.
3. Elige el caso de uso **"Conectarte con clientes por WhatsApp"** (Connect with customers through
   WhatsApp). El tipo de app debe ser **Business**.
4. Nombre sugerido: `Gusanito Lector Envios`. Selecciona tu **portafolio comercial** (Business Portfolio)
   o crea uno con el nombre de tu negocio.
5. En el panel de la app ve a **WhatsApp → Configuración de la API (API Setup)**. Ahí aparecen:
   - **Phone number ID** → `PHONE_NUMBER_ID` (más adelante usarás el de tu número real)
   - **WhatsApp Business Account ID** → `WABA_ID`
6. **Configuración de la app → Básica**:
   - **ID de la app** → `APP_ID`
   - **Clave secreta de la app** (botón Mostrar) → `APP_SECRET`
7. Inventa un texto largo y aleatorio para `WEBHOOK_VERIFY_TOKEN` (letras y números, sin espacios).

## 4. Agregar y verificar tu número

1. En **WhatsApp → Configuración de la API**, pulsa **Agregar número de teléfono**.
2. Nombre para mostrar: `Gusanito Lector` (debe coincidir con tu marca real; Meta lo revisa).
3. Elige la categoría del negocio y recibe el código por SMS o llamada. Ingrésalo.
4. Anota el **Phone number ID de TU número** (no el del número de prueba) y ponlo en `.env`.
   La revisión del nombre puede tardar; mientras tanto puedes avanzar con los demás pasos.

## 5. Método de pago

En **WhatsApp Manager → Configuración de pago (Payment settings)** agrega tu tarjeta.
Sin método de pago los envíos fallan con el error 131042.

## 6. Token permanente (usuario del sistema)

El token temporal del panel dura 24 horas y **no sirve** para este proyecto.

1. Entra a https://business.facebook.com/settings (Configuración del negocio).
2. **Usuarios → Usuarios del sistema → Agregar**. Nombre: `gusanito-bot`. Rol: **Administrador**.
3. Selecciona ese usuario → **Agregar activos**:
   - **Apps** → tu app → control total.
   - **Cuentas de WhatsApp** → tu cuenta (WABA) → control total.
4. **Generar token**: elige tu app, caducidad **Nunca**, y marca los permisos
   `whatsapp_business_messaging` y `whatsapp_business_management`.
5. Copia el token (solo se muestra una vez) y pégalo en `.env` como `WHATSAPP_TOKEN`.

Ese token equivale a la llave de tu número: no lo compartas, no lo subas a internet ni lo pegues en chats.
Si se filtra, revócalo desde el mismo usuario del sistema.

## 7. Probar la conexión

```text
py config.py              # muestra tu configuración (el token sale oculto)
py whatsapp_client.py     # consulta Meta: nombre, calidad y nivel de tu número
```

Si falla con 190, el token está mal copiado o vencido. Si falla con 10 o 131005, falta asignar
activos al usuario del sistema (paso 6.3).

## 8. Verificar tu negocio (recomendado)

**Configuración del negocio → Centro de seguridad → Verificación de la empresa.**
Necesitarás documentos que acrediten tu negocio (por ejemplo, tu ficha RUC de SUNAT y un recibo
de servicios con la misma dirección). Puede tardar varios días. Es gratis.

Un negocio sin verificar parte con un límite de 250 personas únicas cada 24 horas, suficiente para tu
tope de 180. La verificación sube ese límite a 2.000 y además influye en la revisión del nombre y en
el número de plantillas permitidas. Mira el checklist al final de esta guía.

## 9. Webhook (para recibir STOP, entregas y avisos de Meta)

**Forma recomendada: en tu hosting.** Con [INSTALAR_CPANEL.md](INSTALAR_CPANEL.md) el webhook queda dentro de la
misma página, en `https://TU-SUBDOMINIO/meta/webhook`, y recibe los avisos las 24 horas sin túnel ni ventanas
abiertas. Después solo haz los puntos 4 a 6 de abajo.

La forma de abajo, con un túnel en esta PC, sirve solo para pruebas.

Meta necesita una dirección pública HTTPS. Si trabajas desde tu PC, usa un túnel gratuito
(ngrok o Cloudflare Tunnel).

1. **Ventana A** – enciende el servidor:
   ```text
   py main.py webhook
   ```
   Comprueba en el navegador: http://127.0.0.1:5000/salud debe decir `ok`.
2. **Ventana B** – abre el túnel (elige uno):
   ```text
   ngrok http 5000
   cloudflared tunnel --url http://127.0.0.1:5000
   ```
   Copia la dirección `https://....` que te muestra.
3. En Meta: tu app → **WhatsApp → Configuración (Configuration) → Webhook → Editar**:
   - URL de devolución de llamada: `https://TU-DIRECCION/webhook`
   - Token de verificación: el mismo `WEBHOOK_VERIFY_TOKEN` de tu `.env`
   - **Verificar y guardar**
4. Suscribe estos campos: `messages`, `message_template_status_update`,
   `message_template_quality_update`, `phone_number_quality_update`, `account_update`,
   `account_review_update`.
5. Suscribe tu app a tu cuenta de WhatsApp (una sola vez; reemplaza WABA_ID y TOKEN):
   ```text
   curl -X POST "https://graph.facebook.com/v26.0/WABA_ID/subscribed_apps" -H "Authorization: Bearer TOKEN"
   ```
6. Normalmente, para recibir los mensajes de clientes reales la app debe estar en modo **Live**
   (Configuración de la app → Básica: URL de política de privacidad y categoría, y luego el
   interruptor de modo de la app). En modo desarrollo solo llegan eventos de números de prueba.

El servidor del webhook **debe estar encendido mientras envías** (y un rato después). Sin él, un STOP
no se registra y el freno de emergencia no ve los fallos de entrega. Con el túnel gratuito la dirección
puede cambiar cada vez que lo reinicias: si cambia, actualízala en Meta.

## 10. Crear las plantillas y esperar la aprobación

```text
py templates.py --mostrar                           # ver textos y vista previa
py templates.py --json                              # JSON exacto que se envía a Meta
py templates.py --crear --flyer flyers/ejemplo.jpg  # crea las 3 plantillas (requiere APP_ID)
py templates.py --estado                            # ¿ya están APPROVED?
```

El flyer de `--crear` es solo el **ejemplo** que Meta exige para revisar la plantilla; en cada campaña
usarás el flyer real. **Meta puede tardar hasta 24 horas en aprobar cada plantilla.** Hasta que
`--estado` muestre **APPROVED** y **MARKETING**, el sistema se niega a enviar.

El idioma se define con `IDIOMA_PLANTILLA` en `.env` (por defecto `es`) y debe coincidir con el de las
plantillas aprobadas. El mensaje usa la estructura aprobada en Meta: si una plantilla se aprobó sin imagen,
sale solo con texto y `enviar` te avisa antes de confirmar.
Si Meta cambia la categoría de una plantilla (por ejemplo a UTILITY), no se podrá usar: reescribe el texto
de forma más clara como oferta comercial y crea una nueva.

## 11. Preparar clientes y flyer

Plantilla lista para llenar: en la interfaz web, **Clientes → Descargar plantilla de Excel**. Trae una hoja
`Clientes` para llenar y otra con instrucciones y ejemplos.

Columnas del CSV o Excel (el orden no importa):

| columna | obligatoria | ejemplo |
|---|---|---|
| nombre | sí | María Fernanda Quispe |
| telefono | sí | 912345678, +51 912 345 678 |
| opt_in | sí | TRUE o FALSE |
| fecha_optin | no (muy recomendada) | 2026-10-18 o 18/10/2026 |

La lista no va en el Excel: en la página, **Clientes → ¿A qué lista van estos clientes?** se elige al subir el
archivo y todos entran a esa lista. Si el archivo trae una columna `segmento` antigua, la página la ignora; solo la
usa la línea de comandos (`main.py importar`), con la clave de la lista (por ejemplo `clientes_nuevos`).

**`opt_in = TRUE` solo para quienes te dieron su número aceptando recibir ofertas tuyas**
(por ejemplo, en la feria o la tienda). Si lo dejas vacío, el cliente se guarda pero no recibe nada.
No marques TRUE a todos para "terminar rápido": los reportes de spam son lo que baja la calidad del número.
Guarda evidencia del consentimiento (fecha, dónde y cómo lo dieron). La Ley N.º 29733 de protección de
datos personales aplica a tu lista; para dudas legales consulta con un abogado, porque este sistema no
reemplaza esa asesoría.

```text
py main.py importar clientes.csv --validar-solo   # revisa sin guardar
py main.py importar clientes.csv                  # importa
```

Los rechazos y duplicados quedan en `datos/importacion_AAAAMMDD_HHMMSS.csv`.
Un cliente que ya pidió baja **no se reactiva** aunque tu archivo diga TRUE.

Flyer: pon tu imagen (JPG o PNG, máximo 5 MB) en `flyers/`, con texto grande y legible; pruébala en tu celular.
Usa **un nombre de campaña nuevo** para el flyer real (por ejemplo `oferta_gusanito_cuentos`).

## 12. Envío de tus 600 clientes: 4 días

Reglas: máximo 45 por lote, pausa de 15 minutos entre lotes, 45 a 120 segundos al azar entre mensajes,
09:00 a 19:00. El día 1 y siguientes duran unas 5 horas: **mantén la PC encendida y sin suspenderse**.

Antes de cada día: webhook encendido (paso 9) y plantilla APPROVED.

**Día 1** (crea, programa y envía):
```text
py main.py simular --dry-run --campaña=oferta_gusanito_cuentos --segmento=padres_compraron ^
   --flyer=flyers/oferta_2x1_cuentos.jpg --oferta="2x1 en cuentos infantiles" ^
   --vigencia="el domingo 29 de noviembre"

py main.py enviar --campaña=oferta_gusanito_cuentos --segmento=padres_compraron ^
   --flyer=flyers/oferta_2x1_cuentos.jpg --oferta="2x1 en cuentos infantiles" ^
   --vigencia="el domingo 29 de noviembre"
```
(En PowerShell, el salto de línea es `` ` `` en vez de `^`.) `enviar` muestra el dry-run, revisa Meta
y te pide confirmación **S/N**. Sin S, no se envía nada.

**Días 2, 3 y 4** (arranca a la misma hora del día 1 o más tarde):
```text
py main.py enviar --campaña=oferta_gusanito_cuentos
```

Calendario con 600 clientes: 180 / 180 / 180 / 60. Para enviar a todos tus segmentos, omite `--segmento`.

Recordatorio de una oferta (campaña aparte, 1 vez por cliente). Usa la **misma oferta escrita
idéntica** y solo cambia la vigencia si hace falta:
```text
py main.py enviar --campaña=recordatorio_oferta_cuentos --flyer=flyers/oferta_2x1_cuentos.jpg ^
   --oferta="2x1 en cuentos infantiles" --vigencia="este domingo 29 de noviembre"
```

Estado en cualquier momento:
```text
py main.py estado
py main.py estado --campaña=oferta_gusanito_cuentos --calidad
```

### Desde el navegador (opcional)

```text
py interfaz.py            # abre http://127.0.0.1:5001 (puerto: INTERFAZ_PORT en .env)
```

Usa el mismo motor y las mismas reglas. **Revisar envío** solo simula: muestra quiénes lo recibirán y cómo se verá.
Para enviar de verdad hay que escribir `ENVIAR`. Las pantallas están en la carpeta `web/`. No cierres la aplicación mientras envía. **Detener por hoy** o Ctrl+C pasan lo pendiente
a mañana. El webhook (paso 9) se enciende aparte y usa otro puerto.

## 13. Si algo se detiene

- **Quieres pausar:** `py main.py pausa --campaña=...`. Para seguir: `py main.py mañana --campaña=...`.
- **Se cortó la PC o cerraste la ventana:** lo pendiente pasa al día siguiente (nunca se recupera el mismo día).
- **Freno de emergencia** (más de 10 % de fallos o 3 errores de protección de Meta): la campaña queda DETENIDA y
  no se envía nada más. Revisa `py main.py estado --calidad`, el motivo en pantalla y `logs/gusanito.log`.
  Cuando el problema esté resuelto, en la página ve a **Historial**, abre «Se detuvo por seguridad. ¿Reanudar?»,
  escribe `REANUDAR` y vuelve a revisar el plan y confirmar con ENVIAR. Por consola:
  ```text
  py main.py enviar --campaña=oferta_gusanito_cuentos --reanudar
  ```
- **Calidad del número en RED:** `enviar` se niega a funcionar. Espera a que se recupere.

## 14. Bajas (STOP)

Si un cliente responde STOP, NO, BAJA, "no quiero más" y similares, o pulsa **No recibir más**, queda con
`opt_in = FALSE` al instante, se bloquean sus envíos pendientes y nunca más recibe marketing. El sistema
no le responde automáticamente (eso requiere texto libre dentro de la ventana de 24 h).

**Si Meta no envía el teléfono.** Cuando la persona usa nombre de usuario en WhatsApp y no ha tenido contacto
reciente con el negocio, Meta manda solo un ID. El programa aprende a qué teléfono pertenece cada ID con los
avisos de entrega y los mensajes anteriores, y así reconoce su STOP. Si todavía no lo conoce, el webhook
muestra `BAJA SIN TELÉFONO` y la baja se aplica en cuanto Meta informe el número. Como eso puede ocurrir
recién al enviarle un mensaje, dale de baja a mano antes.

En la página, la sección **Clientes** muestra las bajas sin teléfono con su hora, y tiene el botón
**Dar de baja** (por fila o escribiendo el número). Si alguien pide volver a recibir ofertas, usa
**Volver a activar** en su fila. Por consola:

```text
py main.py baja                  lista las bajas sin teléfono, con su hora
py main.py baja 987654321        da de baja ese número (pide S/N)
```

## 15. Pruebas automáticas

```text
py -m unittest discover -s tests -v
```

## 16. Problemas frecuentes

| Error | Qué significa | Qué hacer |
|---|---|---|
| 190 | Token inválido o vencido | Genera el token permanente (paso 6) |
| 10 / 131005 | Sin permisos | Asigna la app y la WABA al usuario del sistema |
| 131030 | Número fuera de la lista de prueba | La app o el número siguen en modo prueba; completa los pasos 4 y 9.6 |
| 131042 | Problema de pago | Agrega o corrige la tarjeta (paso 5) |
| 132001 | La plantilla no existe en ese idioma | Revisa `py templates.py --estado` e `IDIOMA_PLANTILLA` |
| 132000 | Variables no coinciden | Revisa la oferta y la vigencia de la campaña |
| 131047 | Fuera de la ventana de 24 h | Solo se envían plantillas; avisa si ves este error |
| 130429 | Ritmo de envío superado | El sistema reintenta con espera; si se repite, se detiene |
| 131048 | Límite por spam | Se detiene la campaña; revisa calidad y lista |
| 131050 | El cliente ya no acepta marketing | Se le da de baja automáticamente |
| 131026 | Mensaje no entregable (no usa WhatsApp, etc.) | Se marca fallido; limpia tu lista |

## 17. Seguridad y respaldo

- `.env` y `gusanito.db` no se suben a GitHub (`.gitignore` ya los excluye). En el hosting viven fuera de
  `public_html` y el servidor hace una copia diaria en `backups/` (guarda las últimas 60).
- Para entrar a la página hace falta usuario y contraseña (`py main.py usuario NOMBRE`). Tras 5 intentos fallidos
  el usuario queda bloqueado 15 minutos.
- El token no se imprime en pantalla ni en los logs.
- Si cambias el nombre del negocio, el número o el flyer, usa campaña nueva.