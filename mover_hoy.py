import sqlite3
con = sqlite3.connect("gusanito.db")
cur = con.cursor()
# Mueve los 4 de la campaña 3 (oferta_gusanito_cuentos) de mañana a hoy
cur.execute("UPDATE envios SET fecha_programada='2026-11-27' WHERE campaña_id=3 AND estado='PENDIENTE'")
con.commit()
print("Movidos:", cur.rowcount)
print(cur.execute("SELECT id, cliente_id, campaña_id, estado, fecha_programada FROM envios WHERE campaña_id=3").fetchall())
con.close()