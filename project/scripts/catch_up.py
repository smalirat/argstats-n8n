"""
Pone al día categorías completas desde la línea de comandos, con los mismos
pasos que los workflows de n8n (fixtures -> posiciones -> partidos) y el mismo
tope de partidos por tanda. Sirve para recuperar atrasos o cargar temporadas
viejas sin abrir n8n.

Además de los partidos terminados, carga los próximos que FotMob ya tiene
programados (también playoffs y copa, si ya tienen los dos equipos) y
actualiza la fecha de los programados si cambió.

    python scripts/catch_up.py                                   # todas, temporada 2026
    python scripts/catch_up.py "Liga Profesional" "Copa Argentina" --season 2026
    python scripts/catch_up.py "Primera Nacional" --season 2025 --sin-proximos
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
load_dotenv(PROJECT_ROOT / ".env")

# Igual que el nodo "Category Config" de cada workflow
CATEGORIAS = {
    "Liga Profesional": dict(league=112, incluir="", excluir=""),
    "Primera Nacional": dict(league=8965, incluir="", excluir=""),
    "Primera B Metro": dict(league=9213, incluir="Primera B Metropolitana", excluir=""),
    "Federal A": dict(league=9213, incluir="", excluir="Primera B Metropolitana"),
    "Copa Argentina": dict(league=9305, incluir="", excluir=""),
}
MAX_POR_TANDA = 150
PAUSA_ENTRE_TANDAS = 90  # segundos, para no pedirle todo de corrido a FotMob

# Mismo criterio que el nodo "Check Sync State": terminado, con resultado y con detalle de jugadores
PENDIENTES_SQL = """
SELECT f.id FROM unnest(%s::BIGINT[]) AS f(id)
WHERE NOT EXISTS (
    SELECT 1 FROM public.partidos p
    WHERE p.partido_id = f.id AND p.estado IN ('FT', 'AET', 'Pen')
      AND p.goles_local IS NOT NULL AND p.goles_visitante IS NOT NULL
      AND (EXISTS (SELECT 1 FROM public.alineaciones a WHERE a.partido_id = p.partido_id)
           OR EXISTS (SELECT 1 FROM public.stats_jugador_partido s WHERE s.partido_id = p.partido_id)))
"""


def log(*a):
    print(f"[{datetime.now():%H:%M:%S}]", *a, flush=True)


def correr(script, *args):
    r = subprocess.run([PY, str(PROJECT_ROOT / "scripts" / script), *args],
                       capture_output=True, text=True, encoding="utf-8", cwd=PROJECT_ROOT)
    if r.returncode != 0:
        raise RuntimeError(f"{script} {args[:1]} falló ({r.returncode}): {r.stderr[-1500:]}")
    return json.loads(r.stdout)


def pertenece(partido, cfg):
    tablas = partido.get("tables") or []
    if cfg["incluir"]:
        return any(t.startswith(cfg["incluir"]) for t in tablas)
    if cfg["excluir"]:
        return not any(t.startswith(cfg["excluir"]) for t in tablas)
    return True


def instante(texto):
    return datetime.fromisoformat(str(texto).replace("Z", "+00:00")) if texto else None


def bajar_y_cargar(ids, season):
    """Baja (si hace falta) y carga una tanda de partidos. Devuelve (cargados, fallidos)."""
    bajada = correr("fotmob_sync.py", "download", "--match-ids", ",".join(map(str, ids)))
    a_cargar = [*bajada.get("downloaded", []), *bajada.get("cached", [])]
    carga = correr("load_matches.py", "--match-ids", ",".join(map(str, a_cargar)), "--season", season) if a_cargar else {"failed": []}
    fallidos = [*bajada.get("failed", []), *carga.get("failed", [])]
    log(f"   bajados {len(bajada.get('downloaded', []))}, ya guardados {len(bajada.get('cached', []))}, "
        f"cargados {len(a_cargar) - len(carga.get('failed', []))}, fallidos {len(fallidos)}")
    if any("verification" in str(f.get("error", "")).lower() for f in bajada.get("failed", [])):
        raise RuntimeError("FotMob pidió verificación: se corta")
    return len(a_cargar) - len(carga.get("failed", [])), fallidos


def en_tandas(ids):
    for i in range(0, len(ids), MAX_POR_TANDA):
        if i:
            time.sleep(PAUSA_ENTRE_TANDAS)
        yield ids[i:i + MAX_POR_TANDA]


def poner_al_dia(nombre, cfg, season, con, proximos):
    log(f"== {nombre} {season}: fixtures y tablas")
    fixtures = correr("fotmob_sync.py", "fixtures", "--leagues", f"{cfg['league']}:{season}")
    tabla = correr("load_standings.py", "--league-id", str(cfg["league"]), "--season", season,
                   "--include-table-prefix", cfg["incluir"], "--exclude-table-prefix", cfg["excluir"])
    log(f"   posiciones: {tabla.get('rows', tabla)}")

    propios = [m for m in fixtures["matches"] if pertenece(m, cfg) and m.get("cancelled") is not True]
    terminados = {int(m["matchId"]): m for m in propios if m.get("finished") is True}
    log(f"   partidos del fixture: {len(propios)} | terminados: {len(terminados)}")
    resumen = {"cargados": 0, "fallidos": []}

    # 1. Terminados que faltan (sin resultado primero; después, los que no tienen detalle de jugadores)
    procesados = set()
    while True:
        with con.cursor() as cur:
            cur.execute(PENDIENTES_SQL, (list(terminados),))
            todos = [r[0] for r in cur.fetchall()]
            cur.execute("SELECT partido_id FROM partidos WHERE partido_id = ANY(%s) AND estado IN ('FT','AET','Pen') AND goles_local IS NOT NULL", (todos,))
            con_resultado = {r[0] for r in cur.fetchall()}
        # En el ascenso FotMob no publica jugadores: esos quedan "pendientes" aunque ya estén cargados.
        # En una misma corrida no se vuelven a pedir.
        pendientes = sorted((i for i in todos if i not in procesados), key=lambda i: str(terminados[i].get("utcTime") or ""), reverse=True)
        pendientes.sort(key=lambda i: i in con_resultado)
        sin_resultado = sum(i not in con_resultado for i in todos)
        if not pendientes:
            log(f"   terminados al día (sin resultado: {sin_resultado}; sin detalle de jugadores porque la fuente no lo publica: {len(todos) - sin_resultado})")
            break
        tanda = pendientes[:MAX_POR_TANDA]
        procesados.update(tanda)
        log(f"   tanda: {len(tanda)} de {len(pendientes)} pendientes ({sin_resultado} sin resultado en la base)")
        cargados, fallidos = bajar_y_cargar(tanda, season)
        resumen["cargados"] += cargados
        resumen["fallidos"] += fallidos
        if len(pendientes) > MAX_POR_TANDA:
            time.sleep(PAUSA_ENTRE_TANDAS)

    if not proximos:
        return resumen

    # 2. Próximos: los programados con los dos equipos definidos (los cruces de playoff sin definir no se cargan)
    programados = {int(m["matchId"]): m for m in propios
                   if m.get("finished") is not True and m.get("utcTime") and m["home"].get("id") and m["away"].get("id")}
    with con.cursor() as cur:
        cur.execute("SELECT partido_id, fecha_utc FROM partidos WHERE partido_id = ANY(%s)", (list(programados),))
        en_base = dict(cur.fetchall())
        cambiadas = [(m["utcTime"], i) for i, m in programados.items()
                     if i in en_base and instante(en_base[i]) != instante(m["utcTime"])]
        if cambiadas:
            cur.executemany("UPDATE partidos SET fecha_utc = %s WHERE partido_id = %s", cambiadas)
    nuevos = [i for i in programados if i not in en_base]
    log(f"   próximos: {len(programados)} programados | {len(nuevos)} nuevos | {len(cambiadas)} con fecha actualizada")
    for tanda in en_tandas(sorted(nuevos, key=lambda i: str(programados[i]["utcTime"]))):
        cargados, fallidos = bajar_y_cargar(tanda, season)
        resumen["cargados"] += cargados
        resumen["fallidos"] += fallidos
    return resumen


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("categorias", nargs="*", help=f"Por defecto, todas: {', '.join(CATEGORIAS)}")
    ap.add_argument("--season", default="2026")
    ap.add_argument("--sin-proximos", action="store_true", help="Solo partidos terminados")
    args = ap.parse_args()

    con = psycopg2.connect(os.environ["ARGSTATS_DB_URL"])
    con.autocommit = True
    for nombre in args.categorias or list(CATEGORIAS):
        try:
            r = poner_al_dia(nombre, CATEGORIAS[nombre], args.season, con, proximos=not args.sin_proximos)
            log(f"   RESUMEN {nombre}: cargados {r['cargados']}, fallidos {len(r['fallidos'])} {r['fallidos'][:5]}")
        except Exception as e:
            log(f"   ERROR en {nombre}: {e}")
            if "verificación" in str(e):
                break
        time.sleep(30)
    log("FIN")


if __name__ == "__main__":
    main()
