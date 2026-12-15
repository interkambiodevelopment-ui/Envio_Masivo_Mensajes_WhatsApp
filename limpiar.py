import sqlite3
c = sqlite3.connect('gusanito.db')
cur = c.cursor()
cur.execute("DELETE FROM clientes WHERE nombre LIKE 'Cliente Prueba %'")
print('Borrados:', cur.rowcount)
c.commit()
c.close()
print('Listo, ya quedaron solo tus 4 reales')