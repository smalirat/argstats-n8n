"""
Fusiona un equipo duplicado en otro: pasa todas sus referencias al ID que queda
y borra el duplicado. Cuando la misma fila existe para los dos IDs (por ejemplo,
la posición del equipo en una edición), se queda la del ID que se conserva.

Todo en una transacción: si algo falla no se cambia nada. Sin --aplicar solo
cuenta las filas que tocaría.

    python scripts/fusionar_equipos.py 25 10088            # Colón (Kaggle -> FotMob)
    python scripts/fusionar_equipos.py 25 10088 --aplicar
"""
import argparse
import os
from pathlib import Path

import psycopg2
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

COLUMNAS_SQL = """
SELECT c.table_name, c.column_name
FROM information_schema.columns c
JOIN information_schema.tables t USING (table_schema, table_name)
WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE'
  AND c.column_name ~ 'equipo' AND c.data_type IN ('bigint', 'integer')
  AND NOT (c.table_name = 'equipos' AND c.column_name = 'equipo_id')
ORDER BY 1, 2
"""

# Columnas de cada clave única/primaria que incluye la columna del equipo
CLAVES_SQL = """
SELECT array_agg(a.attname ORDER BY a.attnum)
FROM pg_constraint k
JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = ANY(k.conkey)
WHERE k.conrelid = %s::regclass AND k.contype IN ('p', 'u')
  AND (SELECT attnum FROM pg_attribute WHERE attrelid = k.conrelid AND attname = %s) = ANY(k.conkey)
GROUP BY k.oid
"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("duplicado", type=int)
    ap.add_argument("queda", type=int)
    ap.add_argument("--aplicar", action="store_true")
    args = ap.parse_args()
    dup, queda = args.duplicado, args.queda

    con = psycopg2.connect(os.environ["ARGSTATS_DB_URL"], connect_timeout=30)
    cur = con.cursor()
    cur.execute("SELECT equipo_id, nombre_fuente FROM equipos WHERE equipo_id IN (%s, %s)", (dup, queda))
    print("equipos:", cur.fetchall())

    cur.execute(COLUMNAS_SQL)
    for tabla, col in cur.fetchall():
        cur.execute(f'SELECT count(*) FROM public."{tabla}" WHERE "{col}" = %s', (dup,))
        filas = cur.fetchone()[0]
        if not filas:
            continue
        repetidas = 0
        cur.execute(CLAVES_SQL, (f'public."{tabla}"', col))
        for (clave,) in cur.fetchall():
            otras = [c for c in clave if c != col]
            igual = " AND ".join(f'b."{c}" IS NOT DISTINCT FROM a."{c}"' for c in otras) or "true"
            cur.execute(f'''DELETE FROM public."{tabla}" a WHERE a."{col}" = %s
                            AND EXISTS (SELECT 1 FROM public."{tabla}" b WHERE b."{col}" = %s AND {igual})''', (dup, queda))
            repetidas += cur.rowcount
        cur.execute(f'UPDATE public."{tabla}" SET "{col}" = %s WHERE "{col}" = %s', (queda, dup))
        print(f"{tabla}.{col}: {filas} filas ({repetidas} repetidas, se queda la de {queda}; {cur.rowcount} pasadas)")

    cur.execute("DELETE FROM equipos WHERE equipo_id = %s", (dup,))
    print(f"equipo {dup} borrado: {cur.rowcount}")
    if args.aplicar:
        con.commit()
        print("APLICADO")
    else:
        con.rollback()
        print("(sin --aplicar no se toca nada)")


if __name__ == "__main__":
    main()
