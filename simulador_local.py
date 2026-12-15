# -*- coding: utf-8 -*-
"""
simulador_local.py - Bloque 8A: Simula el envío SIN Meta.

Uso:
    py simulador_local.py --campaña=oferta_gusanito_cuentos
    py simulador_local.py --campaña=oferta_gusanito_cuentos --segmento=padres_compraron --flyer=flyers/oferta_2x1_cuentos.jpg --oferta="2x1 en cuentos infantiles" --vigencia="el domingo 29 de noviembre"

Qué hace:
    - No pide WHATSAPP_TOKEN, no llama a Meta.
    - No marca nada como ENVIADO en la base, solo muestra qué pasaría.
    - Respeta: opt_in, 7 días, cupo 180/día, horario 09:00-19:00 Lima, freno del Guardián.
    - Muestra barra de progreso (Bloque 6) y resumen final.
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime

import config
import progreso
import scheduler_agent as scheduler
import templates
from database import Database, normalizar_segmentos
from guardian_agent import ENVIAR, Guardian

# ----------------------------------------------------------------------------
# Cliente falso: hace lo mismo que WhatsAppClient pero sin llamar a Meta
# ----------------------------------------------------------------------------
class ClienteFalso:
    """Imita a WhatsAppClient para pruebas. No hace llamadas reales."""

    def verificar_plantilla_aprobada(self, plantilla: str) -> None:
        # En simulación siempre asumimos APPROVED + MARKETING
        print(f"[SIMULADOR] Plantilla {plantilla} asumida como APPROVED + MARKETING.")
        return None

    def subir_media(self, ruta) -> str:
        print(f"[SIMULADOR] Flyer {ruta} asumido como subido (media_id falso).")
        return "SIM_media_id_falso"

    def consultar_numero(self) -> dict:
        return {
            "display_phone_number": "+51 9XX SIMULADO",
            "quality_rating": "GREEN",
            "messaging_limit_tier": "TIER_1000",
        }

    def enviar_plantilla_marketing(self, telefono, plantilla, variables, media_id, payloads_botones=None):
        # No envía nada, solo registra en el log
        return {"message_id": f"SIM_{telefono[-4:]}_falso"}

def _norm(texto) -> str:
    return " ".join(str(texto or "").split()).lower()

def _resolver_campana(db: Database, args):
    nombre = (args.campana or "").strip()
    if not nombre:
        print("Indica la campaña: py simulador_local.py --campaña=oferta_gusanito_cuentos")
        sys.exit(2)

    existente = db.obtener_ultima_campana_por_nombre(nombre)
    if existente and existente["estado"] != "COMPLETADA":
        return existente, True

    # Campaña nueva: hay que dar oferta, vigencia y flyer como en simular
    if not (args.oferta and args.vigencia and args.flyer):
        print(f"La campaña '{nombre}' no existe todavía.")
        print("Para simular una campaña nueva, indica los 3 datos:")
        print(f"  py simulador_local.py --campaña={nombre} --segmento=padres_compraron --flyer=flyers/oferta_2x1_cuentos.jpg --oferta=\"2x1 en cuentos infantiles\" --vigencia=\"el domingo 29 de noviembre\"")
        sys.exit(2)

    try:
        seg = normalizar_segmentos(args.segmento) if args.segmento else None
    except ValueError as e:
        print(f"ERROR: {e}")
        sys.exit(2)

    # Inferir plantilla igual que main.py
    n = _norm(nombre).replace(" ", "_")
    plantilla = None
    for cand in (n, f"plantilla_{n}"):
        if cand in templates.PLANTILLAS:
            plantilla = cand
            break
    if plantilla is None:
        for p in templates.PLANTILLAS:
            suf = p.removeprefix("plantilla_")
            if n == suf or n.startswith(suf + "_"):
                plantilla = p
                break
    if plantilla is None:
        print(f"ERROR: No sé qué plantilla usar para {nombre!r}. Usa oferta_gusanito, nuevo_ingreso o recordatorio_oferta.")
        sys.exit(2)

    _, guardado = scheduler.resolver_ruta_flyer(args.flyer), None
    try:
        ruta_abs = scheduler.resolver_ruta_flyer(args.flyer)
        guardado = ruta_abs.relative_to(config.BASE_DIR).as_posix()
    except ValueError:
        guardado = args.flyer

    campana_falsa = {
        "id": None, "nombre": nombre, "plantilla": plantilla, "media_id": None,
        "media_fecha": None, "flyer_path": guardado, "oferta": args.oferta,
        "vigencia": args.vigencia, "segmento": seg, "estado": "BORRADOR",
        "motivo_detencion": None,
    }
    return campana_falsa, False

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="simulador_local.py", description="Simula el envío de hoy SIN Meta")
    parser.add_argument("--campaña", "--campana", dest="campana", help="Nombre de la campaña")
    parser.add_argument("--segmento", help="Solo para campaña nueva")
    parser.add_argument("--flyer", help="Solo para campaña nueva")
    parser.add_argument("--oferta", help="Solo para campaña nueva")
    parser.add_argument("--vigencia", help="Solo para campaña nueva")
    args = parser.parse_args(argv)

    db = Database()
    ahora = config.ahora_utc()
    hoy = config.fecha_local_str(ahora)

    campana, existe = _resolver_campana(db, args)

    print("=" * 72)
    print("SIMULADOR LOCAL - NO SE ENVÍA NADA, NO SE LLAMA A META, NO SE GUARDA NADA")
    print("=" * 72)
    print(f"Campaña   : {campana['nombre']} (estado {campana['estado']})")
    print(f"Plantilla : {campana['plantilla']}")
    print(f"Oferta    : {campana['oferta']} (vigencia: {campana['vigencia']})")
    print(f"Hora Lima : {config.ahora_lima():%H:%M} - Horario permitido: {config.HORARIO_INICIO:%H:%M}-{config.HORARIO_FIN:%H:%M}")

    if not config.en_horario_permitido(ahora):
        print(f"AVISO: Fuera de horario. En modo real no se enviaría. En simulación sigo mostrando qué pasaría.")
        print()

    # Cliente falso: verifica plantilla y flyer sin Meta
    falso = ClienteFalso()
    falso.verificar_plantilla_aprobada(campana["plantilla"])
    print()

    guardian = Guardian(db)

    # Si ya existe y tiene envíos, simular los pendientes de hoy
    if existe and campana.get("id"):
        cid = campana["id"]
        stats = db.estadisticas_campana(cid)
        total_pendiente = stats["PENDIENTE"]
        total_campana = stats["total"]
        ya_enviados = stats["ENVIADO"] + stats["NO_ENTREGADO"]

        # Pendientes de hoy
        pendientes = db.listar_envios_pendientes(cid, fecha_programada=hoy)
        # Si hoy no hay programados pero hay pendientes atrasados, mostrar los primeros 180
        if not pendientes and total_pendiente > 0:
            pendientes = db.listar_envios_pendientes(cid, limite=min(total_pendiente, config.MAX_POR_DIA))
            print(f"AVISO: Hoy no hay lote programado, muestro los primeros {len(pendientes)} pendientes (como haría el real reprogramando).")

        total_hoy = len(pendientes)
        total_dias = (total_campana + config.MAX_POR_DIA - 1) // config.MAX_POR_DIA if total_campana else 1
        # Día actual aproximado
        dia_actual = 1
        if total_campana:
            dia_actual = (ya_enviados // config.MAX_POR_DIA) + 1

        print(f"Avance real en base: {ya_enviados} enviados | {total_pendiente} pendientes | {stats['FALLIDO']} fallidos")
        print(f"A simular hoy: {total_hoy} mensajes")
        print()

        # Barra inicial
        progreso.mostrar_progreso(0, total_hoy, ya_enviados, total_campana, dia_actual, total_dias)

        enviables = 0
        bloqueados = {}
        ejemplos = []

        for e in pendientes:
            cliente = {"id": e["cliente_id"], "nombre": e["cliente_nombre"],
                       "opt_in": e["cliente_opt_in"], "estado": e["cliente_estado"]}
            veredicto = guardian.verificar_cliente(cliente, campana, ahora)
            if veredicto.accion == ENVIAR:
                enviables += 1
                # Simular envío con cliente falso
                variables = templates.armar_variables(e["cliente_nombre"], campana["oferta"], campana["vigencia"])
                resp = falso.enviar_plantilla_marketing(e["telefono_e164"], campana["plantilla"], variables, "SIM_media_id_falso")
                if len(ejemplos) < 3:
                    ejemplos.append((e["cliente_nombre"], templates.renderizar_body(campana["plantilla"], variables), resp["message_id"]))
            else:
                bloqueados[veredicto.codigo] = bloqueados.get(veredicto.codigo, 0) + 1

            # Actualizar barra cada 20 para no saturar
            if (enviables + sum(bloqueados.values())) % 20 == 0:
                progreso.mostrar_progreso(enviables, total_hoy, ya_enviados + enviables, total_campana, dia_actual, total_dias)

        # Barra final
        progreso.mostrar_progreso(enviables, total_hoy, ya_enviados + enviables, total_campana, dia_actual, total_dias)
        print()
        print("-" * 72)
        print("RESULTADO SIMULADO DE HOY")
        print(f"  Se enviarían ....... {enviables}")
        print(f"  El Guardián frenaría: {bloqueados if bloqueados else 'ninguno'}")
        print(f"  Quedarían pendientes: {total_pendiente - enviables} (en simulación no se descuentan de verdad)")
        print()
        if ejemplos:
            print("Ejemplos de cómo se vería el mensaje (más el flyer):")
            for nombre, texto, mid in ejemplos:
                print(f"  > Para {nombre}: {texto} [message_id simulado: {mid}]")
        print()
        print("Esto fue SOLO simulación. No se llamó a Meta, no se guardó nada.")
        return 0

    # Campaña nueva: usar el plan del scheduler sin guardar
    print("Campaña nueva: construyo el plan sin guardar nada...")
    plan = scheduler.construir_plan(db, campana, campana.get("segmento"), ahora)
    scheduler.imprimir_plan(plan)
    if plan.errores:
        print(f"Errores en el plan: {plan.errores}")
        return 1
    print()
    print("Si este plan te gusta, el envío real haría lo mismo pero con Meta.")
    return 0

if __name__ == "__main__":
    sys.exit(main())