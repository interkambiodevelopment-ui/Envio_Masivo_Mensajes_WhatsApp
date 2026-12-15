# Instalar Gusanito Lector en el hosting (cPanel)

Con esto la página queda en internet, por ejemplo en `https://envios.agentedepaz.com`, y se usa desde cualquier
PC con usuario y contraseña. Los envíos siguen siendo manuales: alguien revisa el plan y escribe ENVIAR. Después
el servidor envía solo, aunque se cierre el navegador o se apague la PC.

Ya no hacen falta Cloudflare ni ventanas de terminal abiertas.

En esta guía:
- Tu usuario de cPanel es `agentedepa`. Si es otro, cámbialo en todos los comandos.
- El subdominio es `envios.agentedepaz.com`. Puedes elegir otro nombre.
- El programa va en la carpeta `/home/agentedepa/envios`, **fuera** de `public_html`. Así nadie puede descargar
  la base de clientes desde internet.

Tiempo aproximado: 45 minutos la primera vez.

---

## Paso 1. Preparar el paquete en tu PC

1. Cierra la página de Gusanito Lector si está abierta.
2. Abre una terminal en la carpeta del proyecto y ejecuta:

   ```
   .venv\Scripts\python empaquetar.py --con-datos
   ```

   Se crea `gusanito_para_hosting.zip` con el programa, los flyers y tu base de clientes e historial
   (`gusanito.db`). **No** incluye `.env`, porque ese archivo tiene las claves de Meta. Lo crearás a mano en el paso 5.

> Desde ahora la base de datos que vale es la del hosting. No vuelvas a enviar desde la copia de tu PC: habría
> dos listas distintas y podrías escribirle dos veces a la misma persona.

## Paso 2. Crear el subdominio

1. En cPanel abre **Domains** y pulsa **Create A New Domain**.
2. Escribe `envios.agentedepaz.com`. Deja la carpeta (Document Root) que propone cPanel y pulsa **Submit**.
3. En **SSL/TLS Status**, marca el subdominio y pulsa **Run AutoSSL**. La página necesita `https`: sin él no se
   puede entrar, porque la sesión solo funciona con conexión segura.

## Paso 3. Subir el programa

1. En **File Manager**, entra a tu carpeta principal (`/home/agentedepa`) y crea la carpeta `envios`.
2. Entra a `gusanito`, pulsa **Upload** y sube `gusanito_para_hosting.zip`.
3. Selecciona el zip, pulsa **Extract** y extráelo en `/home/agentedepa/envios`.
4. Borra el zip del servidor.

## Paso 4. Crear la aplicación Python

1. En cPanel abre **Setup Python App** y pulsa **Create Application**.
2. Llena así:

   | Campo | Valor |
   |---|---|
   | Python version | **3.9.23** |
   | Application root | `envios` |
   | Application URL | `envios.agentedepaz.com` |
   | Application startup file | `passenger_wsgi.py` |
   | Application Entry point | `application` |

3. Pulsa **Create**.
4. Arriba aparece un comando que empieza con `source /home/agentedepa/virtualenv/envios/3.9/bin/activate`.
   Cópialo, porque lo usarás en el paso 6.
**Importante:** al pulsar Create, cPanel reemplaza `passenger_wsgi.py` con uno suyo que no funciona (da error
«RecursionError»). Ábrelo con **Edit** en File Manager y vuelve a dejarle el contenido original del paquete:
las líneas que terminan en `application = interfaz.aplicacion_completa()`.
5. Más abajo, en **Configuration files**, escribe `requirements.txt`, pulsa **Add** y luego **Run Pip Install**.
   Espera a que termine.

## Paso 5. Crear el archivo `.env` en el servidor

1. En **File Manager**, dentro de `/home/agentedepa/envios`, pulsa **+ File** y crea `.env`.
   Si no lo ves después, activa **Settings → Show Hidden Files**.
2. Ábrelo con **Edit**. Copia ahí todo el contenido del `.env` de tu PC y agrega al final esta línea:

   ```
   MODO_SERVIDOR=1
   ```

3. Guarda el archivo. Después haz clic derecho sobre él, elige **Change Permissions** y pon `600`.

> No envíes el contenido del `.env` por chat ni por correo. Cópialo directamente de tu PC al editor de cPanel.

## Paso 6. Las cuentas para entrar a la página

No hace falta terminal:

- **Si subiste la base de tu PC** (`--con-datos`) y ya habías creado tu usuario allí, entra con ese mismo usuario
  y contraseña.
- **Si no hay ninguna cuenta**, agrega al `.env` del servidor una línea `CODIGO_INSTALACION=` con un código secreto
  de al menos 12 caracteres y reinicia la aplicación. La página de entrada pedirá ese código para crear la primera
  cuenta. Después de crearla, ese formulario ya no aparece.
- **Para las demás personas**, entra a tu nombre de usuario (arriba a la derecha) → **Personas que pueden entrar →
  Agregar a una persona**. Ahí mismo puedes quitarle el acceso a alguien.

## Paso 7. La tarea automática

Es un respaldo: si el hosting corta un envío, esta tarea lo retoma en menos de un minuto. Elige **una** opción.

**Opción A: Cron Jobs de cPanel**
1. En cPanel abre **Cron Jobs**. En **Cron Email** deja el correo vacío.
2. En **Common Settings** elige **Once Per Minute (\* \* \* \* \*)**.
3. En **Command** escribe solo: `sh envios/tarea.sh`
4. Pulsa **Add New Cron Job**.

Si cPanel muestra «Your login session has expired» al guardar, es el filtro de seguridad del hosting
(ModSecurity) bloqueando el comando: usa la opción B.

**Opción B: un servicio gratuito externo (cron-job.org)**
1. En la página, entra a tu nombre de usuario → **Revisión automática del servidor → Dirección para un servicio
   de tareas externo** y copia la dirección. Es secreta: no la compartas.
2. Crea una cuenta gratis en [cron-job.org](https://cron-job.org) → **Create cronjob**.
3. En **URL** pega la dirección; en **Execution schedule** elige **Every minute**; pulsa **Create**.

**Comprobar:** espera 2 minutos. En tu nombre de usuario → **Revisión automática del servidor** debe decir
**«Funciona»**. Mientras no funcione, deja abierta la página **Progreso** durante los envíos: la página vuelve a
arrancar el envío si se detiene.

## Paso 8. Abrir la página

1. En **Setup Python App**, pulsa **Restart** en la aplicación.
2. Abre `https://envios.agentedepaz.com` y entra con tu usuario.
3. Revisa que estén tus clientes, tus flyers y el historial.

## Paso 9. Conectar el webhook de Meta al hosting

Así la página sabe quién recibió y leyó cada mensaje, y quién pidió la baja.

1. Entra a [developers.facebook.com](https://developers.facebook.com) → tu app → **WhatsApp → Configuration**.
2. En **Webhook** pulsa **Edit** y llena:
   - **Callback URL:** `https://envios.agentedepaz.com/meta/webhook`
   - **Verify token:** el valor de `WEBHOOK_VERIFY_TOKEN` de tu `.env`
3. Pulsa **Verify and save**. Si aparece un error, revisa que la página abra (paso 8) y que el token sea idéntico.
4. En **Webhook fields**, confirma que **messages** siga suscrito.

Desde ahora ya no necesitas Cloudflare ni el `webhook_server.py` de tu PC.

## Paso 10. Prueba con tu número

1. Crea un envío al grupo **Contactos de prueba** con solo tu número personal.
2. Confirma con ENVIAR y mira **Progreso**: debe pasar a «Entregado» y, al abrirlo en tu celular, a «Leído».
3. Responde **STOP** a ese mensaje. En **Clientes**, tu número debe aparecer «De baja».
4. Reactívalo desde **Clientes → Volver a activar**.

## Paso 11. En cada PC

1. Abre `https://envios.agentedepaz.com` en Chrome o Edge.
2. Guárdala en favoritos o, en el menú del navegador, usa **Instalar esta página como aplicación** para tener un
   ícono en el escritorio.
3. Borra el acceso directo antiguo «Gusanito Lector» del escritorio, que abría la copia local.

---

## Cómo actualizar el programa más adelante

1. En tu PC ejecuta `.venv\Scripts\python empaquetar.py`, **sin** `--con-datos`, para no pisar la base del hosting.
2. Sube el zip a `/home/agentedepa/envios`, extráelo y acepta reemplazar los archivos.
3. En **Setup Python App** pulsa **Restart**.

## Copias de seguridad

- El servidor hace una copia de la base cada día y otra antes de cada envío, en `/home/agentedepa/envios/backups`.
  Se guardan las últimas 60.
- De vez en cuando descarga una copia a tu PC desde File Manager, por si el hosting falla.

## Problemas comunes

| Qué ves | Qué hacer |
|---|---|
| «We're sorry, but something went wrong» | En Setup Python App pulsa **Restart**. Si sigue, mira `logs/gusanito.log` y el archivo `stderr.log` de la carpeta `envios`. |
| La página pide entrar a cada rato | Revisa que entres con `https://` y no con `http://`. |
| «Demasiados intentos» | Espera 15 minutos o cambia la contraseña por SSH (paso 6). |
| «El enviador todavía no arranca» | Mira **Revisión automática del servidor** (paso 7) y deja abierta la página Progreso. |
| «La página caducó» | Recarga la página y repite lo que estabas haciendo. |
| Meta no verifica el webhook | Comprueba que `https://envios.agentedepaz.com/entrar` abra y que el verify token sea igual al del `.env`. |
