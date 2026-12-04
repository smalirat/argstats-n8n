"""
Deja el estado, el resultado y la fecha de los partidos con un solo criterio (el de
fotmob_etl.estado_partido). Arregla lo que cargaron versiones viejas del ETL:

- Partidos terminados que quedaron "N/A" porque FotMob no mandó reason.short.
- Partidos sin empezar guardados 0-0 en vez de sin resultado.
- Fechas en otro formato que el del ETL ("2026-05-04T21:00:00.000Z").

Recalcula a partir del JSON ya bajado de cada partido (.runtime/matches); no le pide nada a
FotMob. Solo actualiza estado, goles y fecha: no borra nada. Sin --aplicar solo muestra qué
cambiaría.

    python scripts/normalizar_partidos.py
    python scripts/normalizar_partidos.py --aplicar
"""
import argparse
import json
import os
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import psycopg2
from dotenv import load_dotenv

from fotmob_etl import TERMINADOS, resultado_partido

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MATCHES_DIR = PROJECT_ROOT / ".runtime" / "matches"
load_dotenv(PROJECT_ROOT / ".env")

FORMATO_FECHA = r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$"


def fecha_iso(fecha: str) -> str:
    """'2024-01-25 22:00:00' o '2024-01-25T22:00:00Z' (UTC) -> '2024-01-25T22:00:00.000Z'."""
    dt = datetime.fromisoformat(fecha.strip().replace(" ", "T").replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def segun_fotmob(partido_id: int):
    """(estado, goles_local, goles_visitante) según el JSON guardado, o None si no está."""
    path = MATCHES_DIR / f"match_{partido_id}.json"
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    head = data.get("header") or {}
    status = head.get("status") or {}
    teams = head.get("teams") or []
    if not status or len(teams) < 2:
        return None
    return resultado_partido(status, teams)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--aplicar", action="store_true", help="escribir los cambios (sin esto, solo muestra)")
    args = ap.parse_args()

    conn = psycopg2.connect(os.environ["ARGSTATS_DB_URL"])
    cur = conn.cursor()

    # Candidatos: todo lo que no está terminado y lo terminado sin resultado
    cur.execute("""
        SELECT partido_id, estado, goles_local, goles_visitante
        FROM partidos
        WHERE estado <> ALL(%s) OR goles_local IS NULL OR goles_visitante IS NULL
    """, (list(TERMINADOS),))
    cambios, motivos = [], Counter()

    for pid, estado, gl, gv in cur.fetchall():
        nuevo = segun_fotmob(pid)
        if nuevo is None:
            # Sin el JSON: solo la regla "sin empezar no tiene resultado"
            if estado == "N/A" and (gl is not None or gv is not None):
                nuevo = ("N/A", None, None)
            else:
                continue
        if nuevo != (estado, gl, gv):
            cambios.append((pid, *nuevo))
            motivos[f"{estado} {gl}-{gv} -> {nuevo[0]} {nuevo[1]}-{nuevo[2]}" if nuevo[0] != estado
                    else f"{estado}: resultado {gl}-{gv} -> {nuevo[1]}-{nuevo[2]}"] += 1

    cur.execute("SELECT partido_id, fecha_utc FROM partidos WHERE fecha_utc IS NOT NULL AND fecha_utc !~ %s",
                (FORMATO_FECHA,))
    fechas = [(pid, fecha_iso(f)) for pid, f in cur.fetchall()]

    print(f"Estado/resultado a corregir: {len(cambios)}")
    for motivo, n in motivos.most_common(25):
        print(f"  {n:5}  {motivo}")
    print(f"Fechas a pasar al formato del ETL: {len(fechas)}")

    if not args.aplicar:
        print("\nNo se escribió nada. Para aplicar: --aplicar")
        return

    cur.executemany("UPDATE partidos SET estado = %s, goles_local = %s, goles_visitante = %s WHERE partido_id = %s",
                    [(e, gl, gv, pid) for pid, e, gl, gv in cambios])
    cur.executemany("UPDATE partidos SET fecha_utc = %s WHERE partido_id = %s", [(f, pid) for pid, f in fechas])
    conn.commit()
    print("Aplicado.")


if __name__ == "__main__":
    main()
