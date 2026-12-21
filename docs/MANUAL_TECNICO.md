# Manual técnico: envíos por WhatsApp de Gusanito Lector

Este manual es para quien instala, actualiza o repara el sistema. El uso diario de la página está en el
[Manual de uso](manual_de_uso/Manual_de_uso.pdf). La instalación desde cero está en
[INSTALAR_CPANEL.md](../INSTALAR_CPANEL.md).

Estado a diciembre de 2026: en producción en `https://envios.agentedepaz.com`.

## 1. Qué es

Es una aplicación web en Python (Flask y SQLite) que envía ofertas por WhatsApp a clientes que dieron su permiso.
Usa la **API oficial de Meta** (WhatsApp Cloud API, versión `v26.0`), con plantillas de categoría MARKETING.

- Los envíos son siempre **manuales**: una persona los confirma en la página escribiendo `ENVIAR`.
- El servidor envía de a uno, con esperas al azar, y respeta un límite diario y un horario.
- Meta avisa por el webhook de entregas, lecturas, bajas (`STOP` o el botón «No recibir más») y alertas de calidad.

## 2. Arquitectura

```text
 Navegador (3 PCs)                     Hosting cPanel (Passenger, Python 3.9)              Meta
 ─────────────────                     ──────────────────────────────────────              ────
 https://envios.agentedepaz.com ──►  passenger_wsgi.py
                                      └─ interfaz.aplicacion_completa()
                                          ├─ /            página (interfaz.py + web/)
                                          └─ /meta/...    webhook (webhook_server.py) ◄── avisos
                                                │
                                                ▼
                                          gusanito.db (SQLite)  ◄──── trabajador.py ────► Cloud API
                                                                      ▲    (envía)
                                          cron cada minuto: tarea.sh ─┘
                                          (y la página lo lanza al confirmar)
```

| Pieza | Archivo | Qué hace |
|---|---|---|
| Entrada en el hosting | `passenger_wsgi.py` | Crea `application` = página + webhook en `/meta`, con `DispatcherMiddleware`. |
| Página web | `interfaz.py`, `web/*.html`, `web/static/estilo.css` | Sesiones, CSRF, todas las secciones y `/api/estado`. |
| Enviador | `trabajador.py` | Envía la campaña autorizada hoy. Un solo proceso a la vez (archivo de bloqueo). |
| Cron | `tarea.sh` | Ejecuta `trabajador.py` cada minuto como respaldo y escribe en `cron.log`. |
| Webhook | `webhook_server.py` | Verifica la firma HMAC, registra estados, bajas y alertas, y detiene campañas en riesgo. |
| Guardián | `guardian_agent.py` | Última revisión antes de **cada** mensaje: opt-in, baja, horario, cupo, regla de 7 días y freno. |
| Programador | `scheduler_agent.py` | Reparte la lista en días según `MAX_POR_DIA`. |
| Envío a Meta | `sender_agent.py`, `whatsapp_client.py` | Arma el mensaje, sube el flyer, reintenta y clasifica errores. |
| Plantillas | `templates.py` | Textos permitidos, botones de respuesta y botón con enlace (`enlace`); crea plantillas en Meta. |
| Importación | `importer.py` | Lee CSV o Excel, normaliza celulares peruanos y genera la plantilla Excel. |
| Datos | `database.py` | Esquema SQLite y todas las consultas. |
| Usuarios | `usuarios.py` | Contraseñas (hash pbkdf2 de werkzeug) y bloqueo tras 5 intentos durante 15 minutos. |
| Configuración | `config.py`, `.env` | Lee `.env` y fija límites, horarios y carpetas. |
| Terminal | `main.py` | Comandos de mantenimiento (ver sección 10). |

## 3. Cómo funciona un envío

1. **Nuevo envío** (`/`) → **Revisar envío** (`POST /plan`). Se arma el plan con `main.definir_campana` y
   `vista_previa`, y se comprueba en Meta el número y la plantilla. No se envía nada.
2. **Confirmar** (`POST /enviar`) con el texto `ENVIAR`:
   - Toma un candado (`datos/confirmar.lock`) para que dos PCs no confirmen a la vez.
   - Respalda la base y crea los envíos `PENDIENTE`.
   - Escribe en `ajustes` la campaña autorizada hoy (`envio_autorizado_campana` y `envio_autorizado_fecha`) y lanza
     `trabajador.py` en segundo plano.
3. **`trabajador.py`** sale sin hacer nada si no hay campaña autorizada hoy. Si la hay, por cada mensaje:
   - El Guardián decide `ENVIAR`, `BLOQUEAR`, `DIFERIR`, `ESPERAR_CUPO`, `DETENER_DIA` o `DETENER_CAMPANA`.
   - Si decide enviar, se envía y se espera entre `DELAY_MIN_SEG` y `DELAY_MAX_SEG`. Cada `PAUSA_CADA_N` mensajes
     hace una pausa de `PAUSA_MINUTOS`.
   - Escribe un latido (`trabajador_latido`) cada 5 s.
   - «Detener por hoy» se lee de la base (`envio_detener`), así que funciona desde cualquier PC.
   - Si el hosting corta el proceso, el siguiente retoma el mismo día. Un mensaje que estaba en vuelo queda como
     FALLIDO incierto y **nunca se repite**.
4. **Respaldo del cron:** si no hay latido desde hace más de 60 s, el cron (o la página Progreso) vuelve a lanzar el
   enviador.
5. **Webhook:** Meta avisa `sent`, `delivered`, `read` o `failed` y la base se actualiza. Progreso consulta
   `/api/estado` cada pocos segundos.
6. **Listas de más de 180 personas:** se reparten en días, y **cada día hay que confirmar de nuevo**. El envío no sigue
   solo.

### Botones de los mensajes

| Tipo en Meta | Botón | Al enviar |
|---|---|---|
| `URL` (opcional, va primero) | Por ejemplo «Participar en el sorteo» → `https://gusanitolector.pe/sorteo/` | No lleva parámetros: la dirección es fija y forma parte de la plantilla aprobada. |
| `QUICK_REPLY` | «No recibir más» (por defecto; en Mensajes se puede desmarcar) | Lleva el payload `BTN_NO_RECIBIR` en su **posición real** dentro de los botones. Con enlace, es el índice `1`. |

- Sin botón de baja (columna `con_baja = 0`), la plantilla solo lleva el pie «Responde STOP…», que el webhook
  también reconoce como baja. Si no hay ningún botón, no se manda el bloque `BUTTONS`, porque Meta rechaza uno vacío.
- `WhatsAppClient.indices_botones_respuesta()` lee esas posiciones de la plantilla aprobada. Así el botón de baja
  sigue funcionando aunque haya un botón con enlace antes.
- `templates.validar_enlace()` exige un texto de 25 caracteres como máximo y una dirección `https://` sin espacios.
- Meta no informa los clics en un botón con enlace: se miden con las estadísticas de la web de destino.
- Si la dirección cambia, se edita la plantilla o se crea otra.

### Corregir filas al importar

- `importer.sin_invisibles()` quita los caracteres Unicode de formato (categoría Cf, como U+202A o U+200E) de todas
  las celdas. Aparecen al copiar números desde WhatsApp.
- `importer.importar(..., correcciones=)` recibe `{fila: {nombre, telefono, opt_in}}` y lo aplica sobre lo leído del
  archivo antes de validar. El Excel original no se modifica.
- `ResultadoImport.revisar` lista las filas para corregir: celular u opt_in rechazados, nombres dudosos
  (`importer.revisar_nombre`: palabras genéricas como «cliente», símbolos, nombres de empresa pegados) y opt_in vacío.
- La página guarda lo corregido en `datos/revisiones/<id>.json`, junto a la copia del archivo (`<id>.bin`). Las dos
  se borran al guardar. El historial de actividad indica cuántas filas se corrigieron.

### Ocultar, editar y eliminar mensajes

| Acción | Ruta | Qué hace |
|---|---|---|
| Ocultar / mostrar | `POST /mensajes/ocultar` | Solo local: tabla `plantillas_ocultas`. El mensaje deja de ofrecerse en Nuevo envío. Sirve también para las plantillas del código. |
| Editar | `GET /mensajes?editar=<nombre>`, `POST /mensajes/editar` | Solo mensajes de `plantillas_propias`. Envía `POST /{id_plantilla}` con todos los componentes (`templates.construir_componentes`). Si Meta falla, la definición en memoria vuelve a la anterior. |
| Eliminar | `POST /mensajes/borrar` | Solo mensajes de `plantillas_propias`. `DELETE /{WABA_ID}/message_templates?name=…`, luego marca `eliminada = 1` (la fila se conserva). |

Reglas de Meta que se respetan:

- Solo se edita una plantilla en estado `APPROVED`, `REJECTED` o `PAUSED`. Con `PENDING`, la página pide esperar.
- Meta revisa de nuevo la plantilla editada; mientras tanto no se puede usar. Una aprobada se edita como máximo 1 vez
  cada 24 h y 10 veces cada 30 días. No se cambian el nombre ni la categoría; la página tampoco deja cambiar si lleva flyer.
- Un nombre borrado no se puede reutilizar en 30 días. Por eso `crear_mensaje` evita también los nombres de filas con
  `eliminada = 1`.
- No se edita ni se borra un mensaje que usa una campaña sin terminar (`campanas_abiertas_con_plantilla`).

### Motivos de «No entregado»

- `/api/estado` devuelve `no_entregados`: los envíos `FALLIDO` o `NO_ENTREGADO` agrupados por `error_code`, con el
  texto de `interfaz.MOTIVOS_NO_ENTREGADO`. Si un código no está ahí, usa la descripción de
  `whatsapp_client.clasificar_error`. Progreso lo muestra en «¿Por qué no se entregaron?».
- Reanudar el mismo día: la revisión (`main.vista_previa(..., continuar_corte=True)`) usa la misma regla que el
  trabajador del servidor, que continúa lo que quedó pendiente ese día. Antes la revisión calculaba 0 y no
  autorizaba el envío.

### Protecciones

| Regla | Dónde |
|---|---|
| Solo `opt_in = 1` y estado `ACTIVO` | `database.listar_clientes_elegibles`, Guardián |
| Horario `HORARIO_INICIO`–`HORARIO_FIN` (Lima) | Guardián |
| Máximo `MAX_POR_DIA` mensajes en una ventana móvil de 24 h | Guardián, programador |
| La misma oferta no se repite a un cliente en `DIAS_SIN_REPETIR_OFERTA` días (mínimo 7) | Guardián |
| Freno de emergencia: 3 errores con códigos `131047, 132000, 130429, 131048, 368, 80007`, o más del 10 % de fallos con al menos 10 envíos | `config.py`, webhook, sender |
| Alerta de calidad del número o de la plantilla → la campaña queda `DETENIDA` | `webhook_server.py` |
| Una baja nunca se revierte sola, ni al reimportar un Excel | `upsert_cliente`, `reactivar_cliente` (exige confirmación) |
| Una baja sin teléfono (usuarios con nombre de usuario en WhatsApp) se guarda y se aplica cuando Meta informa el número | tabla `usuarios_meta` |
| «No», «No gracias» o «Cancelar» solo son baja si la persona recibió una campaña en las últimas `VENTANA_BAJA_AMPLIA_HORAS` (72). Fuera de ese plazo solo cuentan las bajas explícitas («STOP», «no quiero recibir mensajes», «sáquenme de la lista») y el botón «No recibir más», porque quien escribe suele estar hablando con el chatbot | `webhook_server._pide_baja`, `es_baja_explicita` |

### Mensajes para el chatbot

El chatbot es **otro proyecto** (`ChatBot-Gusanito-Lector`), con su propia app en el hosting, su base y sus
usuarios. Usa el mismo número, y Meta manda todo lo del número a este webhook, así que este sistema le pasa lo
que le toca y nada más:

- Procesa todo como siempre: entregas, lecturas, bajas y alertas.
- Los mensajes de clientes que **no** son bajas se reenvían a `BOT_REENVIO_URL` (`reenvio_bot.py`), firmados con
  HMAC-SHA256 y `BOT_REENVIO_SECRETO` en la cabecera `X-Firma-Reenvio`. Las bajas no se reenvían.
- Si es el botón «Ver oferta», el mensaje lleva además `"oferta": {"oferta", "vigencia"}` de la campaña en que se
  pulsó (`oferta_de_envio`: por el `context.id` que manda Meta o, si no viene, la última campaña enviada a esa
  persona). Así el bot muestra esa oferta. Este sistema no responde nada: solo informa cuál era.
- Si el cliente escribe desde un anuncio de Facebook o Instagram, lleva `"anuncio": {"id", "titulo", "texto",
  "enlace"}`, tomado del `referral` que manda Meta (solo en el primer mensaje desde el anuncio). El bot muestra el
  libro de ese anuncio.
- Si Meta no manda el número (cliente con nombre de usuario que escribe por primera vez), el mensaje va igual al
  bot con `"telefono": ""` y `"usuario"`: el ID de usuario (`PE.…`). El bot le responde con ese ID. Antes se
  ignoraba y el cliente se quedaba sin respuesta. Estos mensajes no abren la ventana de 24 h de las campañas, que
  solo se envían a números. Los ecos a esos clientes llegan con `to_user_id` y se reenvían igual.
- Si el bot no responde, el mensaje queda en `reenvios_bot` y el cron lo reintenta cada minuto, en orden, durante
  20 horas. Un fallo del reenvío nunca afecta al webhook.
- Los avisos `smb_message_echoes` (mensajes que el negocio manda desde la app WhatsApp Business, en coexistencia)
  se reenvían al bot con `"eco": true` (`procesar_eco`), para que deje de contestar en ese chat. No abren la ventana
  de 24 h ni cuentan como baja. Hay que suscribir ese campo en la app de Meta.
- Los avisos de estado de los mensajes que manda el bot llegan aquí y se ignoran: no son de ninguna campaña y no
  cuentan para el freno de emergencia.

## 4. Datos (SQLite, `gusanito.db`)

| Tabla | Contenido |
|---|---|
| `clientes` | Nombre, `telefono_e164`, `opt_in`, `estado` (ACTIVO, BAJA, INVALIDO), `segmento` (listas separadas por `\|`) y fechas. |
| `campañas` | Nombre, plantilla, oferta, vigencia, flyer, lista y estado (BORRADOR, PROGRAMADA, EN_CURSO, DETENIDA, COMPLETADA). |
| `envios` | Un registro por cliente y campaña: estado, `message_id_meta` y fechas de envío, entrega y lectura. |
| `listas` | Clave y nombre visible de cada lista. |
| `plantillas_propias` | Mensajes creados desde la página (sección Mensajes), con su botón con enlace opcional (`enlace_texto`, `enlace_url`) y si llevan el botón de baja (`con_baja`). Los eliminados quedan con `eliminada = 1` y no se cargan. Las columnas se agregan solas en bases antiguas. |
| `plantillas_ocultas` | Nombres de mensajes que no se ofrecen en Nuevo envío. |
| `ajustes` | Clave → número: campaña autorizada, latidos, presupuesto, tipo de cambio, respaldo diario… |
| `actividad` | Quién hizo qué en la página: fecha, usuario, texto e IP. Guarda las últimas 50 000 filas. |
| `registro_envio` | Registro que muestra Progreso. Guarda las últimas 2000 filas. |
| `log_errores` | Errores de Meta por campaña y envío. |
| `reenvios_bot` | Mensajes de clientes para el chatbot que todavía no se le pudieron entregar. |
| `usuarios_meta` | ID de usuario de WhatsApp → teléfono, y bajas pendientes de aplicar. |
| `usuarios` | Cuentas de la página. Se crea desde `usuarios.py`. |

- Las fechas se guardan en ISO UTC y se muestran en hora de Lima.
- El esquema se crea solo, con `CREATE TABLE IF NOT EXISTS`, al abrir la base. Para agregar una tabla basta con
  actualizar el código.

Gasto estimado = mensajes con `fecha_entregado` o `fecha_leido` × `COSTO_MENSAJE_USD` × tipo de cambio. El tipo de
cambio sale del ajuste `tipo_cambio_milesimas` o, si no existe, de `TIPO_CAMBIO`. El monto exacto está en la
facturación de WhatsApp Manager.

## 5. Configuración (`.env`)

El archivo `.env` **nunca** se sube a git ni va dentro del zip. En el hosting está en `/home/agentedepa/envios/.env`.
La plantilla con todos los nombres es [.env.example](../.env.example).

| Variable | Para qué |
|---|---|
| `WHATSAPP_TOKEN` | Token permanente del usuario del sistema de Meta. **Secreto.** |
| `PHONE_NUMBER_ID`, `WABA_ID` | Número y cuenta de WhatsApp Business. |
| `APP_ID`, `APP_SECRET` | App de Meta. `APP_SECRET` firma el webhook (HMAC). **Secreto.** `APP_ID` hace falta para crear plantillas con imagen. |
| `WEBHOOK_VERIFY_TOKEN` | Clave que Meta usa al verificar el webhook. **Secreto.** |
| `MODO_SERVIDOR=1` | En el hosting: cookies seguras y acceso desde fuera de la PC. |
| `CODIGO_INSTALACION` | Permite crear la **primera** cuenta desde la página. Mínimo 12 caracteres. |
| `MAX_POR_DIA`, `DELAY_*`, `PAUSA_*` | Ritmo de envío (180 al día, 45–120 s entre mensajes, pausa de 15 min cada 45). |
| `HORARIO_INICIO`, `HORARIO_FIN`, `TIMEZONE` | 09:00–19:00, America/Lima. |
| `DIAS_SIN_REPETIR_OFERTA` | Días antes de repetir una oferta a la misma persona (no menos de 7). |
| `COSTO_MENSAJE_USD`, `TIPO_CAMBIO` | Valores para el cálculo de gastos. |
| `VENTANA_BAJA_AMPLIA_HORAS` | Horas tras una campaña en que «No» o «No gracias» cuentan como baja (72; `0` = nunca). |
| `BOT_REENVIO_URL`, `BOT_REENVIO_SECRETO` | A dónde reenviar al chatbot los mensajes de clientes, y el secreto que firma cada reenvío (**secreto**, el mismo en el bot). Vacíos = no se reenvía. |

Después de cambiar `.env` en el hosting, pulsa **Restart** en Setup Python App.

## 6. El hosting

| Dato | Valor |
|---|---|
| Panel | cPanel, usuario `agentedepa` |
| Carpeta | `/home/agentedepa/envios`, fuera de `public_html` |
| App | Setup Python App, Python 3.9, URL `envios.agentedepaz.com`, archivo de arranque `passenger_wsgi.py` |
| Entorno virtual | `/home/agentedepa/virtualenv/envios/3.9/` |
| Cron | `* * * * *  sh envios/tarea.sh` |
| Webhook en Meta | `https://envios.agentedepaz.com/meta/webhook` |
| Registros | `logs/gusanito.log` (rota a los 2 MB, guarda 5) y `cron.log` |
| Respaldos | `backups/gusanito_AAAA-MM-DD_HH-MM-SS.db`: uno antes de cada envío y otro diario; se guardan los últimos 60 |

Particularidades de este hosting:

- **cPanel reemplaza `passenger_wsgi.py`** al crear la app con una versión que causa `RecursionError`. Después de
  crear o recrear la app, hay que volver a poner el contenido del repositorio.
- **ModSecurity bloquea** en la pantalla de Cron los comandos con `>>` o `2>&1`, y muestra «Your login session has
  expired». Por eso la redirección está dentro de `tarea.sh`. `tarea.sh` debe tener saltos de línea de Linux; lo
  asegura `.gitattributes`.
- **Passenger no puede usar `send_file` con un `BytesIO`** (`io.UnsupportedOperation: fileno`). Las descargas
  generadas en memoria se responden con `Response(bytes)`.
- Si el cron dejara de funcionar, la ruta secreta `/tarea/<clave>` lanza el enviador. Sirve para un servicio externo
  como cron-job.org. La dirección completa está en **Mi cuenta** y la clave en `datos/.clave_tarea`. No hay que
  compartirla.

## 7. Actualizar el hosting

1. En la PC, con los cambios ya probados:

   ```powershell
   .venv\Scripts\python.exe -m unittest discover -s tests
   .venv\Scripts\python.exe empaquetar.py
   ```

   Esto crea `gusanito_para_hosting.zip`:
   - **Nunca** incluye `.env`.
   - Incluye `gusanito.db` **solo** si se usa `--con-datos`. No usar esa opción: la base real vive en el hosting.
2. En cPanel, abre File Manager → `envios`, sube el zip, elige **Extract** y acepta reemplazar. Luego borra el zip.
3. En Setup Python App, pulsa **Restart**.
4. Si cambió `requirements.txt`, en Setup Python App ejecuta **Run Pip Install** con `requirements.txt`.
5. Comprueba que la página abre, que **Mi cuenta** muestra «Revisión automática: Funciona» y que en `logs/gusanito.log`
   no aparecen errores nuevos.

## 8. Cuentas y seguridad

- **Primera cuenta:** solo existe mientras no hay usuarios, y pide el `CODIGO_INSTALACION`.
- **Más cuentas:** en Mi cuenta → Personas que pueden entrar, o desde la terminal con `main.py usuario`.
- **Sesión:** dura 12 horas, con cookie firmada; después hay que volver a entrar.
  - La clave secreta se genera sola en el primer uso.
  - Todas las acciones `POST` llevan un token CSRF.
  - El token se renueva al entrar.
- **Fuera del hosting** (`MODO_SERVIDOR` vacío), la página solo acepta conexiones desde la misma PC (`127.0.0.1`).
- **Actividad:** cada acción queda registrada con usuario e IP en la tabla `actividad`, y se ve en Mi cuenta → Ver qué
  hizo cada una.
- **Webhook:** se rechaza cualquier aviso sin firma `X-Hub-Signature-256` válida (`APP_SECRET`). La verificación
  `GET` exige `WEBHOOK_VERIFY_TOKEN`.
- **Datos personales:**
  - Los registros y la página muestran los teléfonos enmascarados (`+51******502`).
  - `.gitignore` excluye la base, los respaldos, los registros, `datos/` y los Excel de clientes.
  - La lista de clientes está sujeta a la Ley N.º 29733 de protección de datos personales.

## 9. Respaldo y recuperación

- **Bajar una copia:** en File Manager, descarga `envios/gusanito.db` o el respaldo más reciente de `envios/backups/`.
- **Restaurar:**
  1. Detén la app en Setup Python App.
  2. Renombra el `gusanito.db` actual (por ejemplo, `gusanito_roto.db`).
  3. Copia el respaldo elegido como `gusanito.db`.
  4. Inicia la app de nuevo.
- Los respaldos tienen teléfonos reales: no hay que compartirlos ni subirlos a git.

## 10. Herramientas de terminal

Funcionan en la PC (`.venv\Scripts\python.exe main.py …`). En el hosting se usan con la terminal de cPanel, si está
disponible.

| Comando | Para qué |
|---|---|
| `main.py estado` | Resumen: enviados, pendientes, fallidos y tasa de entrega. |
| `main.py importar archivo.xlsx [--validar-solo]` | Importa clientes. Aquí sí se usa la columna `segmento`, con la clave de la lista. |
| `main.py baja [número]` | Da de baja un número. Sin número, lista las bajas que llegaron sin teléfono. |
| `main.py usuario [nombre]` | Crea un usuario o cambia su contraseña. Sin nombre, los lista. |
| `main.py pausa` / `main.py mañana` | Pausa el día o continúa una campaña. |
| `main.py plantillas` | Consulta, o crea en Meta, las plantillas de `templates.py`. |
| `templates.py --json NOMBRE` | Muestra el JSON exacto que se manda a Meta (en Windows, usar `PYTHONIOENCODING=utf-8`). |
| `ver_token.py` | Comprueba el token y el número sin enviar nada. |

## 11. Pruebas

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests
```

- Son 172 pruebas, con un reloj simulado y Meta simulado. **Nunca envían mensajes reales.**
- Pasan con Python 3.14 (la PC) y 3.9 (la versión del hosting). Antes de cada actualización, conviene correrlas
  también con 3.9.

| Archivo | Qué prueba |
|---|---|
| `test_interfaz.py` | Página: listas, importación, envío, gastos, flyers, cuentas, actividad, `/tarea`. |
| `test_guardian.py`, `test_scheduler.py`, `test_antiduplicados.py` | Reglas de envío, reparto por días y duplicados. |
| `test_webhook.py` | Firma, estados, bajas con y sin teléfono, freno de emergencia. |
| `test_reenvio_bot.py` | Bajas según haya campaña reciente; reenvío firmado al chatbot, cola y reintentos. Clientes sin número. |
| `test_templates.py`, `test_normalizacion.py` | Plantillas y teléfonos. |

## 12. Problemas frecuentes

| Síntoma | Causa probable | Qué hacer |
|---|---|---|
| Error 500 y `RecursionError` en el log | cPanel reemplazó `passenger_wsgi.py` | Volver a poner el contenido del repositorio y pulsar Restart. |
| «Revisión automática: no corre desde hace N min» | El cron no se ejecuta | Revisar Cron Jobs (`sh envios/tarea.sh`) y `cron.log`. Como alternativa, cron-job.org con `/tarea/<clave>`. |
| Progreso queda en «Por enviar» | El enviador está detenido | Con Progreso abierto, se relanza en ≤ 60 s. Si no, revisar el cron y `logs/gusanito.log`. |
| Campaña `DETENIDA` | Freno de emergencia o alerta de Meta | Leer el motivo en Historial o en el log. Corregir la causa y usar **Reanudar** (escribiendo REANUDAR). |
| No llegan entregados ni leídos | El webhook no llega | En Meta, revisar que el webhook apunte a `/meta/webhook` y esté suscrito a `messages`. Buscar «Webhook procesado» en el log. |
| «Plantilla no aprobada» | Meta aún no la aprueba o la pausó | Ver su estado en **Mensajes** o en WhatsApp Manager. |
| Tildes como `\xf3` en `gusanito.log` | La salida de error de Passenger no usa UTF-8 | Solo es estético; el archivo es UTF-8. |
| Error al crear un mensaje con flyer | Falta `APP_ID` en `.env` | Agregarlo y pulsar Restart. |
| Meta rechaza un mensaje con botón con enlace | La página no abre o Meta la considera engañosa | Comprobar que la dirección abre bien en el celular y que el texto del mensaje coincide con lo que muestra la página. |

## 13. Referencias

- [INSTALAR_CPANEL.md](../INSTALAR_CPANEL.md): instalación paso a paso.
- [README.md](../README.md): guía general, creación de la app de Meta y token permanente.
- [Avance del 15 de diciembre](avance_2026-12-15.md): qué se hizo en la puesta en producción.
- [Manual de uso](manual_de_uso/Manual_de_uso.pdf): para quienes usan la página.
