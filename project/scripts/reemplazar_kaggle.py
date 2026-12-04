"""
Reemplaza los partidos de Primera que vinieron de Kaggle (IDs desde 9000000000,
sin fecha ni detalle) por los mismos partidos de FotMob, una vez que FotMob
está cargado.

Cada partido de Kaggle se busca por local, visitante y resultado en las
ediciones de FotMob equivalentes (EQUIVALENCIAS). Si aparece una sola vez, se borra el de
Kaggle. Si el resultado no coincide pero el cruce es único en esas ediciones,
también se reemplaza (FotMob es la fuente con detalle) y queda anotado. Lo que
no se encuentra se deja.

Una edición de Kaggle que queda vacía se borra (con sus posiciones), salvo que
tenga partidos de FotMob.

Sin --aplicar solo muestra qué haría. Con --aplicar guarda antes un backup en
CSV de todo lo que va a borrar.

    python scripts/reemplazar_kaggle.py
    python scripts/reemplazar_kaggle.py --aplicar
"""
import argparse
import csv
import os
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import psycopg2
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")
# Respaldo de las filas que se reemplazan (por defecto en .runtime/backups, fuera de git)
BACKUPS = Path(os.getenv("ARGSTATS_BACKUPS_DIR", Path(__file__).resolve().parent.parent / ".runtime" / "backups"))

# Cada edición de Kaggle y dónde están esos mismos partidos en FotMob: (regex del nombre, temporadas).
# De 'Liga Profesional' 2016 FotMob solo tiene la final: el resto queda de Kaggle.
# Los nombres de FotMob son los que deja normalizar_ediciones.py.
EQUIVALENCIAS = {
    ("Torneo Apertura", "2010"): (r"^Liga Profesional Apertura", ["2010/2011"]),
    ("Torneo Clausura", "2011"): (r"^Liga Profesional Clausura", ["2010/2011"]),
    ("Torneo Apertura", "2011"): (r"^Liga Profesional Apertura", ["2011/2012"]),
    **{("Liga Profesional", t): (r"^Liga Profesional (Inicial|Final|Superfinal)$", [t]) for t in ("2012/2013", "2013/2014")},
    **{("Liga Profesional", t): (r"^Liga Profesional( Playoff| Liguilla .*)?$", [t])
       for t in ("2014", "2015", "2016", "2016/2017", "2017/2018", "2018/2019", "2019/2020", "2021", "2022", "2023")},
    # Copa de la Liga: Kaggle la numera por año; FotMob, por temporada (2020 fue la Copa Diego Maradona)
    ("Copa de la Liga Profesional", "2020"): (r"^Copa (Diego|de la Liga)", ["2020/2021"]),
    ("Copa de la Liga Profesional", "2021"): (r"^Copa de la Liga", ["2021/2022"]),
    ("Copa de la Liga Profesional", "2022"): (r"^Copa de la Liga", ["2022"]),
    ("Copa de la Liga Profesional", "2023"): (r"^Copa de la Liga", ["2023"]),
}

# Equipos que Kaggle tiene con otro ID que FotMob (solo para buscar el gemelo; no se fusionan acá)
MISMO_EQUIPO = {25: 10088}  # Colón


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--aplicar", action="store_true")
    args = ap.parse_args()

    con = psycopg2.connect(os.environ["ARGSTATS_DB_URL"], connect_timeout=30)
    cur = con.cursor()

    def fotmob_de(regex, temporadas):
        cur.execute("""
            SELECT p.partido_id, p.equipo_local_id, p.equipo_visitante_id, p.goles_local, p.goles_visitante
            FROM partidos p JOIN ediciones e USING (edicion_id)
            WHERE p.partido_id < 9000000000 AND p.goles_local IS NOT NULL
              AND e.nombre_torneo ~ %s AND e.temporada = ANY(%s)
        """, (regex, temporadas))
        por_cruce = defaultdict(list)
        for f in cur.fetchall():
            por_cruce[(f[1], f[2])].append(f)
        return por_cruce

    usados = set()
    a_borrar, corregidos, resumen = [], [], []
    for (nombre, temporada), (regex, temporadas_fotmob) in EQUIVALENCIAS.items():
        cur.execute("SELECT edicion_id FROM ediciones WHERE nombre_torneo = %s AND temporada = %s", (nombre, temporada))
        fila = cur.fetchone()
        if not fila:
            continue
        edicion_id = fila[0]
        cur.execute("""SELECT partido_id, equipo_local_id, equipo_visitante_id, goles_local, goles_visitante
                       FROM partidos WHERE edicion_id = %s AND partido_id >= 9000000000""", (edicion_id,))
        kaggle = cur.fetchall()
        if not kaggle:
            continue
        por_cruce = fotmob_de(regex, temporadas_fotmob)
        iguales = distintos = sin_par = 0
        for k_id, loc, vis, gl, gv in kaggle:
            cruce = (MISMO_EQUIPO.get(loc, loc), MISMO_EQUIPO.get(vis, vis))
            candidatos = [f for f in por_cruce[cruce] if f[0] not in usados]
            exactos = [f for f in candidatos if (f[3], f[4]) == (gl, gv)]
            if len(exactos) >= 1:
                elegido = exactos[0]
                iguales += 1
            elif len(candidatos) == 1:
                elegido = candidatos[0]
                distintos += 1
                corregidos.append((nombre, temporada, k_id, loc, vis, f"{gl}-{gv}", elegido[0], f"{elegido[3]}-{elegido[4]}"))
            else:
                sin_par += 1
                continue
            usados.add(elegido[0])
            a_borrar.append(k_id)
        resumen.append((edicion_id, nombre, temporada, len(kaggle), iguales, distintos, sin_par))

    print("edición | temporada | Kaggle | mismo resultado | resultado distinto | sin par en FotMob")
    for r in resumen:
        print(f"{r[0]} {r[1]} | {r[2]} | {r[3]} | {r[4]} | {r[5]} | {r[6]}")
    print(f"\nA borrar: {len(a_borrar)} partidos de Kaggle. Resultado distinto (gana FotMob): {len(corregidos)}")
    for c in corregidos[:15]:
        print("   ", c)

    if not args.aplicar or not a_borrar:
        print("\n(sin --aplicar no se toca nada)")
        return

    carpeta = BACKUPS / f"{datetime.now():%Y-%m-%d_%H%M}_reemplazo-kaggle"
    carpeta.mkdir(parents=True, exist_ok=True)
    ediciones = [r[0] for r in resumen]

    def volcar(nombre, sql, params):
        with open(carpeta / nombre, "w", newline="", encoding="utf-8") as f:
            cur.copy_expert(cur.mogrify(f"COPY ({sql}) TO STDOUT WITH CSV HEADER", params).decode(), f)

    volcar("partidos.csv", "SELECT * FROM partidos WHERE partido_id = ANY(%s)", (a_borrar,))
    volcar("ediciones.csv", "SELECT * FROM ediciones WHERE edicion_id = ANY(%s)", (ediciones,))
    volcar("posiciones.csv", "SELECT * FROM posiciones WHERE edicion_id = ANY(%s)", (ediciones,))
    with open(carpeta / "resultados_distintos.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["edicion", "temporada", "kaggle_id", "local", "visitante", "kaggle", "fotmob_id", "fotmob"])
        w.writerows(corregidos)

    # Los de Kaggle no tienen alineaciones, stats ni eventos: no hay filas hijas que borrar
    cur.execute("DELETE FROM partidos WHERE partido_id = ANY(%s) AND partido_id >= 9000000000", (a_borrar,))
    borrados = cur.rowcount
    # Ediciones de Kaggle que quedaron sin partidos: afuera, con sus posiciones viejas
    cur.execute("""
        SELECT edicion_id FROM ediciones e
        WHERE edicion_id = ANY(%s) AND NOT EXISTS (SELECT 1 FROM partidos p WHERE p.edicion_id = e.edicion_id)
    """, (ediciones,))
    vacias = [r[0] for r in cur.fetchall()]
    cur.execute("DELETE FROM posiciones WHERE edicion_id = ANY(%s)", (vacias,))
    cur.execute("DELETE FROM ediciones WHERE edicion_id = ANY(%s)", (vacias,))
    con.commit()
    print(f"\nBorrados {borrados} partidos y {len(vacias)} ediciones vacías. Backup en {carpeta}")


if __name__ == "__main__":
    main()
