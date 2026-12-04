"""
Baja y carga todas las temporadas viejas de FotMob que todavía no están en la
base, usando los fixtures que dejó guardados el inventario
(.runtime/backfill/inventario.json). Se puede cortar y volver a correr: solo pide
lo que falta.

Cuida la base y a FotMob:
- Tandas chicas con pausa, como los workflows de n8n.
- Antes de cargar mide cuánto tarda la base: si está lenta, espera (la web usa
  la misma base).
- Pasado LIMITE_MB deja de cargar pero sigue bajando: los JSON quedan en disco
  y se cargan después.

    python scripts/backfill_historico.py                    # todo, Primera primero
    python scripts/backfill_historico.py --ligas 9305,9381
"""
import argparse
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
BACKFILL = PROJECT_ROOT / ".runtime" / "backfill"
load_dotenv(PROJECT_ROOT / ".env")

# Primera y sus copas, después Copa Argentina, y por último el ascenso (lo más largo y con menos detalle)
ORDEN_LIGAS = [112, 10007, 9381, 10053, 10832, 10075, 9305, 8965, 9170, 9213]
TANDA = 150
PAUSA_ENTRE_TANDAS = int(os.getenv("ARGSTATS_PAUSA_TANDAS", "90"))  # segundos
# Espera mínima entre pedidos a FotMob (la real va de 1x a 2x); fotmob_sync usa 2 por defecto
DEMORA_PEDIDOS = os.getenv("ARGSTATS_DEMORA_PEDIDOS", "2")
LIMITE_MB = int(os.getenv("ARGSTATS_LIMITE_MB", "450"))  # el plan gratis de Supabase permite 500; en una base propia se sube
BASE_LENTA_SEGUNDOS = 8
ESPERA_BASE_LENTA = 300  # segundos

CON_RESULTADO_SQL = """
SELECT partido_id FROM public.partidos
WHERE partido_id = ANY(%s) AND estado IN ('FT', 'AET', 'Pen', 'AW') AND goles_local IS NOT NULL
"""


def log(*a):
    print(f"[{datetime.now():%m-%d %H:%M:%S}]", *a, flush=True)


def correr(script, *args):
    r = subprocess.run([PY, str(PROJECT_ROOT / "scripts" / script), *args],
                       capture_output=True, text=True, encoding="utf-8", cwd=PROJECT_ROOT)
    if r.returncode != 0:
        raise RuntimeError(f"{script} {args[:1]} falló ({r.returncode}): {r.stderr[-1000:]}")
    return json.loads(r.stdout)


def conectar():
    con = psycopg2.connect(os.environ["ARGSTATS_DB_URL"], connect_timeout=30)
    con.autocommit = True
    return con


class Base:
    """Conexión que se rehace sola y mide si la base está en condiciones de recibir una carga."""

    def __init__(self):
        self.con = None

    def consultar(self, sql, params=None):
        # Si la base se cae, se espera a que vuelva: saltear la temporada dejaría huecos
        while True:
            try:
                if self.con is None or self.con.closed:
                    self.con = conectar()
                with self.con.cursor() as cur:
                    cur.execute(sql, params)
                    return cur.fetchall() if cur.description else None
            except psycopg2.Error as e:
                log(f"   base: {str(e).strip()[:150]}; reintento en {ESPERA_BASE_LENTA} s")
                self.con = None
                time.sleep(ESPERA_BASE_LENTA)

    def esperar_que_ande(self):
        while True:
            inicio = time.time()
            self.consultar("SELECT count(*) FROM public.ediciones")
            demora = time.time() - inicio
            if demora < BASE_LENTA_SEGUNDOS:
                return
            log(f"   base lenta ({demora:.0f} s): espero {ESPERA_BASE_LENTA} s")
            time.sleep(ESPERA_BASE_LENTA)

    def megabytes(self):
        return self.consultar("SELECT pg_database_size(current_database()) / 1048576")[0][0]


def agregar_json(nombre, filas):
    if not filas:
        return
    with open(BACKFILL / nombre, "a", encoding="utf-8") as f:
        for fila in filas:
            f.write(json.dumps(fila, ensure_ascii=False) + "\n")


def procesar_temporada(base, liga, season, partidos):
    terminados = {int(m["matchId"]): m for m in partidos if m.get("finished") is True and m.get("cancelled") is not True}
    if not terminados:
        return

    log(f"== liga {liga} {season}: {len(terminados)} terminados")
    base.esperar_que_ande()
    if base.megabytes() < LIMITE_MB:
        tabla = correr("load_standings.py", "--league-id", str(liga), "--season", season)
        log(f"   posiciones: {tabla.get('rows')}")

    ya_cargados = {r[0] for r in base.consultar(CON_RESULTADO_SQL, (list(terminados),))}
    pendientes = sorted(i for i in terminados if i not in ya_cargados)
    log(f"   en la base: {len(ya_cargados)} | faltan: {len(pendientes)}")

    for i in range(0, len(pendientes), TANDA):
        tanda = pendientes[i:i + TANDA]
        bajada = correr("fotmob_sync.py", "download", "--match-ids", ",".join(map(str, tanda)), "--delay", DEMORA_PEDIDOS)
        fallidos_bajada = bajada.get("failed", [])
        if any("verification" in str(f.get("error", "")).lower() for f in fallidos_bajada):
            raise RuntimeError("FotMob pidió verificación: se corta")
        agregar_json("fallidos.jsonl", [{"liga": liga, "season": season, "etapa": "bajar", **f} for f in fallidos_bajada])

        a_cargar = [*bajada.get("downloaded", []), *bajada.get("cached", [])]
        cargados = sin_cargar = 0
        base.esperar_que_ande()
        if base.megabytes() >= LIMITE_MB:
            sin_cargar = len(a_cargar)
            agregar_json("sin_cargar.jsonl", [{"liga": liga, "season": season, "matchId": x} for x in a_cargar])
        elif a_cargar:
            carga = correr("load_matches.py", "--match-ids", ",".join(map(str, a_cargar)), "--season", season)
            fallidos_carga = carga.get("failed", [])
            cargados = len(a_cargar) - len(fallidos_carga)
            agregar_json("fallidos.jsonl", [{"liga": liga, "season": season, "etapa": "cargar", **f} for f in fallidos_carga])
            # Algunos partidos viejos no traen la fecha en el detalle, pero sí en el fixture
            for x in a_cargar:
                ronda = terminados[int(x)].get("round")
                if ronda is not None:
                    base.consultar("UPDATE public.partidos SET ronda = %s WHERE partido_id = %s AND (ronda IS NULL OR ronda = 'N/A')",
                                   (str(ronda), int(x)))

        log(f"   tanda {i // TANDA + 1}: bajados {len(bajada.get('downloaded', []))}, guardados {len(bajada.get('cached', []))}, "
            f"fallidos {len(fallidos_bajada)}, cargados {cargados}, sin cargar por espacio {sin_cargar}, base {base.megabytes()} MB")
        if i + TANDA < len(pendientes):
            time.sleep(PAUSA_ENTRE_TANDAS)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ligas", help="IDs separados por coma (por defecto, todas)")
    args = ap.parse_args()
    ligas = [int(x) for x in args.ligas.split(",")] if args.ligas else ORDEN_LIGAS

    inventario = json.loads((BACKFILL / "inventario.json").read_text(encoding="utf-8"))
    por_temporada = {}
    for m in inventario["matches"]:
        por_temporada.setdefault((m["leagueId"], m["season"]), []).append(m)

    base = Base()
    for liga in ligas:
        # De la más nueva a la más vieja, en el orden en que FotMob las publica
        temporadas = sorted((s for l, s in por_temporada if l == liga), reverse=True)
        for season in temporadas:
            try:
                procesar_temporada(base, liga, season, por_temporada[(liga, season)])
            except Exception as e:
                log(f"   ERROR en {liga} {season}: {e}")
                if "verificación" in str(e):
                    log("FIN (cortado por verificación)")
                    return
        log(f"LIGA_LISTA {liga}")
    log("FIN")


if __name__ == "__main__":
    main()
