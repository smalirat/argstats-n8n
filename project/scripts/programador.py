"""
Actualización automática de ArgStats según el calendario de cada torneo.

Lo corre cada hora argstats-programador.timer en la VM (servidor/), o en la PC el
Programador de tareas de Windows (programar_tarea.ps1), pero casi siempre termina enseguida: solo trabaja cuando llega la hora guardada
en .runtime/programador.json. En ese momento:

  1. Baja el fixture de FotMob de las ligas (una página por liga).
  2. Corre el workflow de n8n de cada competición que tenga partidos terminados
     que todavía no están en la base. Las demás no se tocan.
  3. Si se cargó algo: perfiles de los jugadores nuevos (y en la PC, publicar la base).
  4. Calcula el próximo chequeo con los partidos que faltan jugar:
     - un rato después del último partido de la próxima jornada (los partidos
       separados por menos de 4 horas cuentan como la misma tanda);
     - si la tanda está a más de 2 días, antes de eso igual se mira el fixture,
       por si FotMob reprogramó algo;
     - si una liga ya no tiene partidos por jugar (torneo terminado), no se
       la vuelve a mirar hasta dentro de una semana, por si se publica la
       temporada siguiente.

    python scripts/programador.py              # respeta la hora del próximo chequeo
    python scripts/programador.py --ahora      # chequea ya
    python scripts/programador.py --sin-publicar
"""
import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg2
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
N8N_ROOT = PROJECT_ROOT.parent
RUNTIME = PROJECT_ROOT / ".runtime"
ESTADO = RUNTIME / "programador.json"
CANDADO = RUNTIME / "programador.lock"
LOG = RUNTIME / "logs" / "programador.log"
WINDOWS = os.name == "nt"
# Los scripts hijos con python.exe (en Windows la tarea programada corre esto con pythonw.exe)
PY = str(Path(sys.executable).with_name("python.exe")) if WINDOWS else sys.executable
# Sin ventanas de consola para los procesos hijos (Chrome sí abre la suya)
SIN_VENTANA = {"creationflags": subprocess.CREATE_NO_WINDOW} if WINDOWS else {}
load_dotenv(PROJECT_ROOT / ".env")

# En el servidor la base de las cargas es la misma que lee el sitio: no se publica,
# y Postgres no corre en Docker
EN_SERVIDOR = not WINDOWS
N8N = os.getenv("ARGSTATS_N8N") or (str(Path(os.environ.get("APPDATA", "")) / "npm" / "n8n.cmd") if WINDOWS else "n8n")
N8N_DATA = Path(os.getenv("N8N_USER_FOLDER") or N8N_ROOT / "data")

# Rutas de la PC (se pueden cambiar con variables de entorno)
DOCKER_DESKTOP = os.getenv("ARGSTATS_DOCKER_DESKTOP", r"D:\Docker\DockerDesktop\Docker Desktop.exe")
BASE_LOCAL = Path(os.getenv("ARGSTATS_BASE_LOCAL", r"D:\Santiago\proyectos\argstats\base-local"))
REPO_WEB = Path(os.getenv("ARGSTATS_REPO_WEB", r"D:\Santiago\proyectos\Argstats-lib\arg-stats"))
GIT_BASH = os.getenv("ARGSTATS_GIT_BASH", r"C:\Program Files\Git\bin\bash.exe")

# Workflow de n8n por competición. B Metro y Federal A comparten la liga 9213 de
# FotMob: se separan por las tablas de los equipos, igual que en los workflows.
COMPETICIONES = [
    {"nombre": "Liga Profesional", "workflow": "ILNEmRK7WEHnn5Lk", "liga": 112, "detalle": True},
    {"nombre": "Primera Nacional", "workflow": "Q7mPnV2xK9cR4tLw", "liga": 8965},
    {"nombre": "Copa Argentina", "workflow": "B9eLx4CwP1hS6nYd", "liga": 9305, "detalle": True},
    {"nombre": "Primera B Metropolitana", "workflow": "H3sJd8YbN6fA1qZe", "liga": 9213, "incluir": "Primera B Metropolitana"},
    {"nombre": "Federal A", "workflow": "W5gTk2RvM8uE7oXc", "liga": 9213, "excluir": "Primera B Metropolitana"},
]

DURACION_PARTIDO = timedelta(hours=2, minutes=15)  # del comienzo a que FotMob lo da por terminado, con margen
MISMA_TANDA = timedelta(hours=4)
MAX_SIN_MIRAR = timedelta(days=2)       # con partidos por jugar, igual se mira el fixture cada 2 días
SIN_PARTIDOS = timedelta(days=7)        # torneo terminado: una vez por semana
REINTENTO = timedelta(hours=1)          # partido empezado y no terminado, o carga fallida
DETALLE_DIAS = 3                        # días en que se reintenta el detalle de jugadores (Liga, Copa)


def log(*a):
    linea = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] " + " ".join(str(x) for x in a)
    print(linea, flush=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(linea + "\n")


def ahora():
    return datetime.now(timezone.utc)


def leer_estado():
    try:
        return json.loads(ESTADO.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def guardar_estado(estado):
    ESTADO.write_text(json.dumps(estado, indent=2, ensure_ascii=False), encoding="utf-8")


def fecha(valor):
    return datetime.fromisoformat(str(valor).replace("Z", "+00:00"))


# --- Base local (Docker) ----------------------------------------------------------

def docker_ok():
    return subprocess.run(["docker", "info"], capture_output=True, **SIN_VENTANA).returncode == 0


def esperar(condicion, segundos):
    fin = time.time() + segundos
    while time.time() < fin:
        if condicion():
            return True
        time.sleep(5)
    return False


def base_ok():
    try:
        psycopg2.connect(os.environ["ARGSTATS_DB_URL"], connect_timeout=5).close()
        return True
    except psycopg2.OperationalError:
        return False


def asegurar_base():
    """Prende Docker Desktop y la base si están apagados (pasa seguido tras suspender la PC)."""
    if base_ok():
        return
    if EN_SERVIDOR:
        # Postgres es un servicio del sistema: solo se espera que responda
        if not esperar(base_ok, 120):
            raise RuntimeError("La base no responde")
        return
    if not docker_ok():
        log("Docker apagado: lo prendo")
        subprocess.Popen([DOCKER_DESKTOP])
        if not esperar(docker_ok, 180):
            # Arreglo conocido cuando Docker Desktop no arranca: apagar WSL y reintentar
            log("Docker no arranca: reinicio WSL y Docker Desktop")
            subprocess.run(["taskkill", "/F", "/IM", "Docker Desktop.exe"], capture_output=True, **SIN_VENTANA)
            subprocess.run(["taskkill", "/F", "/IM", "com.docker.backend.exe"], capture_output=True, **SIN_VENTANA)
            subprocess.run(["wsl", "--shutdown"], capture_output=True, **SIN_VENTANA)
            time.sleep(5)
            subprocess.Popen([DOCKER_DESKTOP])
            if not esperar(docker_ok, 240):
                raise RuntimeError("Docker Desktop no arranca")
    subprocess.run(["docker", "compose", "up", "-d"], cwd=BASE_LOCAL, capture_output=True, **SIN_VENTANA)
    # Tras un apagado brusco Postgres tarda en recuperarse
    if not esperar(base_ok, 180):
        raise RuntimeError("La base local no responde")


# --- Qué hay que actualizar --------------------------------------------------------

def correr_json(script, *args):
    r = subprocess.run([PY, str(PROJECT_ROOT / "scripts" / script), *args],
                       capture_output=True, text=True, encoding="utf-8", cwd=PROJECT_ROOT, **SIN_VENTANA)
    if r.returncode != 0:
        raise RuntimeError(f"{script} falló ({r.returncode}): {r.stderr[-1500:]}")
    return json.loads(r.stdout)


def es_de(comp, partido):
    if partido["leagueId"] != comp["liga"]:
        return False
    tablas = " ".join(partido.get("tables") or [])
    if comp.get("incluir") and comp["incluir"] not in tablas:
        return False
    if comp.get("excluir") and comp["excluir"] in tablas:
        return False
    return True


def pendientes_de_carga(con, comp, partidos):
    """Partidos terminados en FotMob que faltan en la base (o, en Liga y Copa, recientes sin detalle)."""
    terminados = [p for p in partidos if p["finished"] and not p["cancelled"]]
    if not terminados:
        return []
    ids = [int(p["matchId"]) for p in terminados]
    with con.cursor() as cur:
        cur.execute("SELECT partido_id FROM partidos WHERE partido_id = ANY(%s) AND goles_local IS NOT NULL", (ids,))
        con_resultado = {r[0] for r in cur.fetchall()}
        con_detalle = set()
        if comp.get("detalle"):
            cur.execute("SELECT DISTINCT partido_id FROM stats_jugador_partido WHERE partido_id = ANY(%s)", (ids,))
            con_detalle = {r[0] for r in cur.fetchall()}
    limite_detalle = ahora() - timedelta(days=DETALLE_DIAS)
    faltan = []
    for p in terminados:
        pid = int(p["matchId"])
        if pid not in con_resultado:
            faltan.append(pid)
        elif comp.get("detalle") and pid not in con_detalle and p.get("utcTime") and fecha(p["utcTime"]) > limite_detalle:
            faltan.append(pid)
    return faltan


def proximo_chequeo(partidos_por_comp, hubo_fallas):
    """Cuándo volver a mirar, según los partidos que faltan jugar."""
    t = ahora()
    por_jugar = sorted(
        fecha(p["utcTime"]) for ps in partidos_por_comp.values() for p in ps
        if not p["finished"] and not p["cancelled"] and p.get("utcTime"))
    if hubo_fallas or any(p["started"] and not p["finished"] and not p["cancelled"]
                          for ps in partidos_por_comp.values() for p in ps):
        return t + REINTENTO, "reintento (partido en juego o carga fallida)"
    # Partidos que ya deberían haber empezado y FotMob no da por empezados (demorados)
    atrasados = [k for k in por_jugar if k + DURACION_PARTIDO < t]
    if atrasados:
        por_jugar = [k for k in por_jugar if k + DURACION_PARTIDO >= t]
    if not por_jugar:
        return t + SIN_PARTIDOS, "no quedan partidos por jugar"
    # La próxima tanda: partidos encadenados con menos de 4 h entre comienzos
    ultimo = por_jugar[0]
    for k in por_jugar[1:]:
        if k - ultimo > MISMA_TANDA:
            break
        ultimo = k
    cuando = ultimo + DURACION_PARTIDO
    if cuando - t > MAX_SIN_MIRAR:
        return t + MAX_SIN_MIRAR, f"próxima tanda el {por_jugar[0].astimezone():%d/%m %H:%M}: miro antes el fixture"
    return max(cuando, t + timedelta(minutes=10)), f"tanda desde el {por_jugar[0].astimezone():%d/%m %H:%M}"


# --- Acciones ------------------------------------------------------------------------

def correr_workflow(comp):
    env = {**os.environ,
           "N8N_USER_FOLDER": str(N8N_DATA),
           "ARGSTATS_INGEST_DIR": str(PROJECT_ROOT),
           "GENERIC_TIMEZONE": "America/Argentina/Buenos_Aires",
           "NODES_EXCLUDE": "[]"}
    r = subprocess.run([N8N, "execute", "--id", comp["workflow"]], cwd=N8N_ROOT, env=env,
                       capture_output=True, text=True, encoding="utf-8", errors="replace", **SIN_VENTANA)
    salida = (r.stdout or "") + (r.stderr or "")
    (RUNTIME / "logs" / f"wf-{comp['workflow']}.log").write_text(salida, encoding="utf-8")
    # Al final n8n imprime la ejecución en JSON con "status": "success" si anduvo
    ok = r.returncode == 0 and '"status": "success"' in salida[-1500:]
    log(f"   {comp['nombre']}: {'ok' if ok else 'FALLÓ'} (exit {r.returncode})")
    return ok


def cargar_perfiles_nuevos():
    env = {**os.environ, "ARGSTATS_PAUSA_TANDAS": "30", "PYTHONIOENCODING": "utf-8"}
    r = subprocess.run([PY, str(PROJECT_ROOT / "scripts" / "profiles_catch_up.py"), "team", "player", "faltantes"],
                       cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", **SIN_VENTANA)
    for linea in r.stdout.splitlines():
        if "RESUMEN" in linea or "ERROR" in linea:
            log("  ", linea.split("]", 1)[-1].strip())


def publicar_base():
    env = {**os.environ, "MSYS_NO_PATHCONV": "1"}
    for linea in (BASE_LOCAL / "credenciales.env").read_text(encoding="utf-8").splitlines():
        if "=" in linea and not linea.lstrip().startswith("#"):
            k, v = linea.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    r = subprocess.run([GIT_BASH, "deploy/publicar-base.sh"], cwd=REPO_WEB, env=env,
                       capture_output=True, text=True, encoding="utf-8", errors="replace", **SIN_VENTANA)
    ultima = [l for l in (r.stdout + r.stderr).splitlines() if l.strip()][-1:] or [""]
    log(f"   publicar base: {'ok' if r.returncode == 0 else 'FALLÓ'} {ultima[0][:200]}")
    return r.returncode == 0


# --- Principal -----------------------------------------------------------------------

def ciclo(publicar):
    asegurar_base()
    ligas = sorted({c["liga"] for c in COMPETICIONES})
    fixture = correr_json("fotmob_sync.py", "fixtures", "--leagues", ",".join(f"{l}:auto" for l in ligas))
    partidos_por_comp = {c["nombre"]: [p for p in fixture["matches"] if es_de(c, p)] for c in COMPETICIONES}

    con = psycopg2.connect(os.environ["ARGSTATS_DB_URL"])
    try:
        a_correr = []
        for c in COMPETICIONES:
            faltan = pendientes_de_carga(con, c, partidos_por_comp[c["nombre"]])
            por_jugar = sum(1 for p in partidos_por_comp[c["nombre"]] if not p["finished"] and not p["cancelled"])
            log(f"   {c['nombre']}: {len(faltan)} por cargar, {por_jugar} por jugar")
            if faltan:
                a_correr.append((c, faltan))

        problemas = []  # los lee servidor/vigia.py para avisar si se repiten
        for c, _ in a_correr:
            if not correr_workflow(c):
                problemas.append(f"el workflow de {c['nombre']} falló")

        # Lo que siguió sin cargar después de correr el workflow
        for c, _ in a_correr:
            siguen = pendientes_de_carga(con, c, partidos_por_comp[c["nombre"]])
            if siguen:
                # En el ascenso FotMob a veces no publica nada más: se reintenta, no es grave
                problemas.append(f"{c['nombre']}: {len(siguen)} partidos terminados siguen sin cargar")
    finally:
        con.close()

    if a_correr:
        cargar_perfiles_nuevos()
        if publicar and not publicar_base():
            problemas.append("no se pudo publicar la base")
    return partidos_por_comp, problemas


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--ahora", action="store_true", help="chequear ya, sin esperar la hora guardada")
    parser.add_argument("--sin-publicar", action="store_true", help="no publicar la base en la VM")
    args = parser.parse_args()

    estado = leer_estado()
    if not args.ahora and estado.get("proximo") and fecha(estado["proximo"]) > ahora():
        return

    # Un solo programador a la vez (y no pisarse con cargas manuales que lo usen)
    if CANDADO.exists() and time.time() - CANDADO.stat().st_mtime < 6 * 3600:
        log("Ya hay un programador corriendo: salgo")
        return
    CANDADO.write_text(str(os.getpid()))
    try:
        log("== Chequeo")
        try:
            partidos, problemas = ciclo(not args.sin_publicar and not EN_SERVIDOR)
            cuando, motivo = proximo_chequeo(partidos, bool(problemas))
        except Exception as e:  # noqa: BLE001 - se reintenta en una hora
            log(f"   ERROR: {e}")
            problemas = [f"error: {str(e)[:300]}"]
            cuando, motivo = ahora() + REINTENTO, "reintento por error"
        seguidas = estado.get("fallas_seguidas", 0) + 1 if problemas else 0
        estado = {"ultimo": ahora().isoformat(), "proximo": cuando.isoformat(), "motivo": motivo,
                  "problemas": problemas, "fallas_seguidas": seguidas,
                  "fallas_desde": (estado.get("fallas_desde") or ahora().isoformat()) if problemas else None}
        guardar_estado(estado)
        log(f"   próximo chequeo: {cuando.astimezone():%d/%m %H:%M} ({motivo})")
    finally:
        CANDADO.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
