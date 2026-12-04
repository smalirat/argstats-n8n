"""
Carga los partidos terminados que FotMob no tiene en detalle ("Data not found") con lo que
sí trae el fixture de la liga: equipos, fecha, fecha del torneo y resultado. Quedan sin
alineaciones, eventos ni estadísticas, y con metadata {"fuente": "fotmob_fixture"}.

La edición se elige con las mismas reglas que normalizar_ediciones.py; para las ligas sin
regla, la edición donde ya están los demás partidos de esa liga y temporada.

Solo inserta partidos que no estén en la base (no pisa nada). Sin --aplicar solo muestra
qué haría.

    python scripts/cargar_sin_detalle.py
    python scripts/cargar_sin_detalle.py --aplicar
    python scripts/cargar_sin_detalle.py --excluir 8965:2021   # temporadas que se reintentan bajando el detalle
"""
import argparse
import glob
import json
import os
from collections import Counter
from pathlib import Path

import psycopg2
from psycopg2.extras import Json

from normalizar_ediciones import INVENTARIO, PROJECT_ROOT, REGLAS

LIGAS_DIR = PROJECT_ROOT / ".runtime" / "leagues"


def partidos_del_fixture(ids):
    """{matchId: partido del fixture} para los ids pedidos, buscando en los JSON de ligas."""
    hallados = {}

    def recorrer(x):
        if isinstance(x, dict):
            if x.get("id") in ids and isinstance(x.get("status"), dict) and x["status"].get("scoreStr"):
                hallados.setdefault(x["id"], x)
            for v in x.values():
                recorrer(v)
        elif isinstance(x, list):
            for v in x:
                recorrer(v)

    for f in glob.glob(str(LIGAS_DIR / "*.json")):
        recorrer(json.loads(Path(f).read_text(encoding="utf-8")))
    return hallados


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--aplicar", action="store_true")
    ap.add_argument("--excluir", default="", help="liga:temporada separadas por coma")
    args = ap.parse_args()
    excluir = {tuple(x.split(":", 1)) for x in args.excluir.split(",") if x}

    inventario = json.loads(INVENTARIO.read_text(encoding="utf-8"))
    terminados = {m["matchId"]: m for m in inventario["matches"]
                  if m["finished"] and not m.get("cancelled") and (str(m["leagueId"]), m["season"]) not in excluir}

    con = psycopg2.connect(os.environ["ARGSTATS_DB_URL"], connect_timeout=30)
    cur = con.cursor()
    cur.execute("SELECT partido_id FROM partidos WHERE partido_id = ANY(%s)", ([int(x) for x in terminados],))
    en_base = {str(r[0]) for r in cur.fetchall()}
    faltan = {k: m for k, m in terminados.items() if k not in en_base}
    fixture = partidos_del_fixture(set(faltan))

    cur.execute("SELECT equipo_id FROM equipos WHERE equipo_id = ANY(%s)",
                ([int(m[l]["id"]) for m in faltan.values() for l in ("home", "away")],))
    equipos = {r[0] for r in cur.fetchall()}

    filas, saltados, resumen = [], Counter(), Counter()
    for k, m in faltan.items():
        f = fixture.get(k)
        if not f:
            saltados["sin resultado en el fixture"] += 1
            continue
        local, visita = int(m["home"]["id"]), int(m["away"]["id"])
        if local not in equipos or visita not in equipos:
            saltados["equipo que no está en la base"] += 1
            continue
        liga, season = m["leagueId"], m["season"]
        if liga in REGLAS:
            edicion = REGLAS[liga](season, None, m)
        else:  # misma edición que el resto de la temporada
            cur.execute("""SELECT e.nombre_torneo, e.temporada FROM partidos p JOIN ediciones e USING (edicion_id)
                           WHERE p.partido_id = ANY(%s) GROUP BY 1, 2 ORDER BY count(*) DESC LIMIT 1""",
                        ([int(x["matchId"]) for x in inventario["matches"]
                          if x["leagueId"] == liga and x["season"] == season],))
            edicion = cur.fetchone()
            if not edicion:
                saltados["liga sin regla ni partidos de referencia"] += 1
                continue
        goles_l, goles_v = (int(x) for x in f["status"]["scoreStr"].split(" - "))
        estado = (f["status"].get("reason") or {}).get("short") or "FT"
        filas.append((int(k), edicion, local, visita, f["status"]["utcTime"], m.get("round"), goles_l, goles_v, estado))
        resumen[(liga, *edicion)] += 1

    print("liga | edición | partidos")
    for (liga, n, t), c in sorted(resumen.items(), key=lambda x: (x[0][0], x[0][2])):
        print(f"{liga} | {n} {t} | {c}")
    print(f"\nA cargar: {len(filas)}. Saltados: {dict(saltados) or 0}")
    if not args.aplicar or not filas:
        print("(sin --aplicar no se toca nada)")
        return

    ids = {}
    for edicion in {f[1] for f in filas}:
        cur.execute("""INSERT INTO ediciones (nombre_torneo, temporada) VALUES (%s, %s)
                       ON CONFLICT (nombre_torneo, temporada) DO UPDATE SET nombre_torneo = EXCLUDED.nombre_torneo
                       RETURNING edicion_id""", edicion)
        ids[edicion] = cur.fetchone()[0]
    for pid, edicion, local, visita, fecha, ronda, gl, gv, estado in filas:
        cur.execute("""INSERT INTO partidos (partido_id, edicion_id, equipo_local_id, equipo_visitante_id, fecha_utc,
                                             ronda, goles_local, goles_visitante, estado, metadata)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (partido_id) DO NOTHING""",
                    (pid, ids[edicion], local, visita, fecha, ronda, gl, gv, estado, Json({"fuente": "fotmob_fixture"})))
    con.commit()
    print(f"Cargados {len(filas)} partidos sin detalle.")


if __name__ == "__main__":
    main()
