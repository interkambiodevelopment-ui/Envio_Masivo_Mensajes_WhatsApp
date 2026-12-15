#!/bin/sh
# Lo ejecuta el cron de cPanel cada minuto: sh envios/tarea.sh
cd "$(dirname "$0")" || exit 1
PY="$HOME/virtualenv/$(basename "$(pwd)")/3.9/bin/python"
"$PY" trabajador.py >> cron.log 2>&1
