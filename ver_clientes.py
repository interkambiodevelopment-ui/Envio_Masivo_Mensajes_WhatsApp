import sqlite3, os
ruta = os.path.join(os.path.dirname(__file__), "gusanito.db")
con = sqlite3.connect(ruta)
cur = con.cursor()
print("Tablas:", cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall())
try:
    print("Columnas clientes:", cur.execute("PRAGMA table_info(clientes)").fetchall())
except Exception as e:
    print("Error columnas:", e)
try:
    filas = cur.execute("SELECT * FROM clientes LIMIT 10").fetchall()
    for f in filas:
        print(f)
    print("Total clientes:", cur.execute("SELECT COUNT(*) FROM clientes").fetchone())
    print("Con segmento prueba_real:", cur.execute("SELECT COUNT(*) FROM clientes WHERE segmento LIKE '%prueba_real%'").fetchall())
    print("Con opt_in=1:", cur.execute("SELECT COUNT(*) FROM clientes WHERE opt_in=1").fetchall())
    print("Con opt_in TRUE:", cur.execute("SELECT COUNT(*) FROM clientes WHERE opt_in='TRUE'").fetchall())
except Exception as e:
    print("Error leyendo:", e)
con.close()