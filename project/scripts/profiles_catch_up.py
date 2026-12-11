"""
Baja y carga las páginas de FotMob de todos los equipos y jugadores que hay en
la base (fotmob_sync.py profiles + load_profiles.py), en tandas con pausas.
Las páginas bajadas hace menos de 30 días no se vuelven a pedir, así que se
puede cortar y retomar.

    python scripts/profiles_catch_up.py                 # equipos y después jugadores
    python scripts/profiles_catch_up.py player
    python scripts/profiles_catch_up.py faltantes       # solo los que no tienen perfil
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import psycopg2
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
load_dotenv(PROJECT_ROOT / ".env")

TANDA = 150
PAUSA_ENTRE_TANDAS = int(os.getenv("ARGSTATS_PAUSA_TANDAS", "90"))  # segundos
# Espera mínima entre pedidos a FotMob (la real va de 1x a 2x); fotmob_sync usa 2 por defecto
DEMORA_PEDIDOS = os.getenv("ARGSTATS_DEMORA_PEDIDOS", "2")
LIMITE_MB = int(os.getenv("ARGSTATS_LIMITE_MB", "450"))  # el plan gratis de Supabase permite 500; en una base propia se sube
BASE_LENTA_SEGUNDOS = 8
ESPERA_BASE_LENTA = 300

# IDs de FotMob (los históricos de Kaggle usan 9000000000 + n y no tienen página)
IDS_SQL = {
    "team": """
        SELECT DISTINCT e FROM (
            SELECT equipo_local_id e FROM partidos WHERE partido_id < 9000000000
            UNION SELECT equipo_visitante_id FROM partidos WHERE partido_id < 9000000000) x
        ORDER BY 1""",
    # Primero los que jugaron más recientemente
    "player": """
        SELECT j FROM (
            SELECT a.jugador_id j, max(p.fecha_utc) f FROM alineaciones a JOIN partidos p USING (partido_id) GROUP BY 1
            UNION ALL SELECT s.jugador_id, max(p.fecha_utc) FROM stats_jugador_partido s JOIN partidos p USING (partido_id) GROUP BY 1
            UNION ALL SELECT b.jugador_id, max(p.fecha_utc) FROM bajas b JOIN partidos p USING (partido_id) GROUP BY 1) x
        WHERE j < 9000000000
        GROUP BY j ORDER BY max(f) DESC NULLS LAST""",
}


def log(*a):
    print(f"[{datetime.now():%H:%M:%S}]", *a, flush=True)


def correr(script, *args):
    r = subprocess.run([PY, str(PROJECT_ROOT / "scripts" / script), *args],
                       capture_output=True, text=True, encoding="utf-8", cwd=PROJECT_ROOT)
    if r.returncode != 0:
        raise RuntimeError(f"{script} falló ({r.returncode}): {r.stderr[-1500:]}")
    return json.loads(r.stdout)


def base_en_condiciones(con):
    """Espera si la base está lenta (la web usa la misma). False si ya se pasó del límite de espacio."""
    while True:
        inicio = time.time()
        with con.cursor() as cur:
            cur.execute("SELECT pg_database_size(current_database()) / 1048576")
            megas = cur.fetchone()[0]
        if time.time() - inicio < BASE_LENTA_SEGUNDOS:
            return megas < LIMITE_MB
        log(f"   base lenta: espero {ESPERA_BASE_LENTA} s")
        time.sleep(ESPERA_BASE_LENTA)


# Con "faltantes": solo los que todavía no tienen perfil cargado
SIN_PERFIL = {
    "team": "SELECT equipo_id FROM equipos WHERE perfil_actualizado IS NULL",
    "player": "SELECT jugador_id FROM jugadores WHERE perfil_actualizado IS NULL",
}


def bajar_y_cargar(kind, con, solo_faltantes=False):
    with con.cursor() as cur:
        cur.execute(IDS_SQL[kind])
        ids = [str(r[0]) for r in cur.fetchall()]
        if solo_faltantes:
            cur.execute(SIN_PERFIL[kind])
            faltan = {str(r[0]) for r in cur.fetchall()}
            ids = [i for i in ids if i in faltan]
    log(f"== {kind}: {len(ids)}")

    cargados, fallidos = 0, []
    for i in range(0, len(ids), TANDA):
        lote = ids[i:i + TANDA]
        bajada = correr("fotmob_sync.py", "profiles", "--kind", kind, "--ids", ",".join(lote), "--delay", DEMORA_PEDIDOS)
        ok = [*bajada.get("downloaded", []), *bajada.get("cached", [])]
        # Pasado el límite de espacio solo baja: las páginas quedan en disco y se cargan después
        carga = {"synced": [], "failed": []}
        if ok and base_en_condiciones(con):
            carga = correr("load_profiles.py", "--kind", kind, "--ids", ",".join(ok))
        cargados += len(carga["synced"])
        fallidos += [*bajada.get("failed", []), *carga.get("failed", [])]
        log(f"   tanda {i // TANDA + 1}: bajados {len(bajada.get('downloaded', []))}, ya guardados {len(bajada.get('cached', []))}, "
            f"fallidos al bajar {len(bajada.get('failed', []))}, cargados {len(carga['synced'])}, fallidos al cargar {len(carga.get('failed', []))}")

        if any("verification" in str(f.get("error", "")).lower() for f in bajada.get("failed", [])):
            log("   ERROR: FotMob pidió verificación, se corta")
            break
        if bajada.get("downloaded") and i + TANDA < len(ids):
            time.sleep(PAUSA_ENTRE_TANDAS)

    log(f"   RESUMEN {kind}: cargados {cargados}, fallidos {len(fallidos)} {fallidos[:5]}")


if __name__ == "__main__":
    con = psycopg2.connect(os.environ["ARGSTATS_DB_URL"])
    con.autocommit = True
    args = sys.argv[1:]
    faltantes = "faltantes" in args
    for kind in [a for a in args if a != "faltantes"] or ["team", "player"]:
        try:
            bajar_y_cargar(kind, con, faltantes)
        except Exception as e:
            log(f"   ERROR en {kind}: {e}")
            break
    log("FIN")
