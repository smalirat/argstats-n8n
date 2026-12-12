"""
Trae a la PC el último respaldo de la base de la VM (la maestra) y, si se pide, lo carga
en la base local de Docker para analizar (SQL, Power BI, dashboards).

Bajar el respaldo es además la copia fuera del servidor: la tarea "ArgStats - traer
respaldo" (programar_traer_base.ps1) lo hace todos los días. Quedan los últimos 14 en
base-local\\dumps\\vm.

    python servidor/traer_base.py                 # baja el último respaldo (si no lo tenía)
    python servidor/traer_base.py --restaurar     # además reemplaza la base local con él
    python servidor/traer_base.py --restaurar --base argstats_vm   # en otra base, sin tocar la local

Antes de reemplazar una base local la respalda en base-local\\dumps (…-antes-traer.dump).
Restaura en una base aparte y recién al final la intercambia: si algo falla, la local queda
como estaba.
"""
import argparse
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

HOST = os.getenv("VM_HOST", "ubuntu@152.67.58.41")
LLAVE = os.getenv("VM_LLAVE", str(Path.home() / ".ssh" / "oracle_argstats"))
REMOTO = "/var/backups/argstats/diario"
BASE_LOCAL = Path(os.getenv("ARGSTATS_BASE_LOCAL", r"D:\Santiago\proyectos\argstats\base-local"))
DESTINO = BASE_LOCAL / "dumps" / "vm"
CONTENEDOR = os.getenv("BASE_CONTENEDOR", "argstats-db")
QUEDAN = 14
SIN_VENTANA = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
SSH = ["ssh", "-i", LLAVE, "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", HOST]


def log(*a):
    linea = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] " + " ".join(str(x) for x in a)
    print(linea, flush=True)
    DESTINO.mkdir(parents=True, exist_ok=True)
    with (DESTINO / "traer_base.log").open("a", encoding="utf-8") as f:
        f.write(linea + "\n")


def correr(cmd, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", **SIN_VENTANA, **kw)
    if r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd[:4])}… falló: {(r.stderr or r.stdout).strip()[-800:]}")
    return r.stdout


def bajar_ultimo():
    salida = correr(SSH + [f"sudo find {REMOTO} -maxdepth 1 -name '*.dump' -printf '%T@ %s %f\\n' | sort -rn | head -1"])
    if not salida.strip():
        raise RuntimeError("La VM no tiene respaldos todavía")
    _, tamanio, nombre = salida.split(maxsplit=2)
    nombre, tamanio = nombre.strip(), int(tamanio)
    local = DESTINO / nombre
    if local.exists() and local.stat().st_size == tamanio:
        log(f"Ya tenía {nombre}")
        return local
    DESTINO.mkdir(parents=True, exist_ok=True)
    tmp = local.with_suffix(".tmp")
    with tmp.open("wb") as f:
        r = subprocess.run(SSH + [f"sudo cat {REMOTO}/{nombre}"], stdout=f, stderr=subprocess.PIPE, **SIN_VENTANA)
    if r.returncode != 0 or tmp.stat().st_size != tamanio:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"No pude bajar {nombre}: {r.stderr.decode(errors='replace')[-500:]}")
    tmp.replace(local)
    log(f"Bajé {nombre} ({tamanio // 2**20} MB)")
    # Rotación: quedan los más nuevos
    for viejo in sorted(DESTINO.glob("*.dump"), key=lambda p: p.stat().st_mtime, reverse=True)[QUEDAN:]:
        viejo.unlink()
    return local


def credenciales():
    env = {}
    for linea in (BASE_LOCAL / "credenciales.env").read_text(encoding="utf-8").splitlines():
        if "=" in linea and not linea.lstrip().startswith("#"):
            k, v = linea.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def restaurar(dump, base):
    cred = credenciales()
    usuario = cred["POSTGRES_USER"]
    try:
        correr(["docker", "info"])
    except (RuntimeError, FileNotFoundError):
        raise RuntimeError("Docker no está prendido: abrí Docker Desktop y volvé a correr con --restaurar") from None

    def psql(sql, db="postgres"):
        return correr(["docker", "exec", CONTENEDOR, "psql", "-U", usuario, "-d", db, "-v", "ON_ERROR_STOP=1",
                       "-tAc", sql]).strip()

    existe = psql(f"SELECT 1 FROM pg_database WHERE datname = '{base}'") == "1"
    if existe:
        respaldo = BASE_LOCAL / "dumps" / f"{base}-{datetime.now():%Y%m%d-%H%M}-antes-traer.dump"
        correr(["docker", "exec", CONTENEDOR, "pg_dump", "-U", usuario, "-d", base, "-Fc", "-Z", "6",
                "-f", "/tmp/antes.dump"])
        correr(["docker", "cp", f"{CONTENEDOR}:/tmp/antes.dump", str(respaldo)])
        correr(["docker", "exec", CONTENEDOR, "rm", "-f", "/tmp/antes.dump"])
        log(f"Respaldé la base local {base} en {respaldo.name}")

    nueva = f"{base}_nueva"
    correr(["docker", "cp", str(dump), f"{CONTENEDOR}:/tmp/vm.dump"])
    try:
        psql(f'DROP DATABASE IF EXISTS "{nueva}"')
        psql(f'CREATE DATABASE "{nueva}" OWNER "{usuario}"')
        correr(["docker", "exec", CONTENEDOR, "pg_restore", "-U", usuario, "-d", nueva,
                "--no-owner", "--no-acl", "--exit-on-error", "/tmp/vm.dump"])
        for t in ("partidos", "jugadores", "equipos"):
            n = int(psql(f"SELECT count(*) FROM public.{t}", nueva))
            if n == 0:
                raise RuntimeError(f"La tabla {t} quedó vacía: no reemplazo la base local")
        psql("ANALYZE", nueva)
    except Exception:
        psql(f'DROP DATABASE IF EXISTS "{nueva}"')
        raise
    finally:
        correr(["docker", "exec", CONTENEDOR, "rm", "-f", "/tmp/vm.dump"])

    # Intercambio (corta las conexiones abiertas a la base local: Power BI, DBeaver…)
    psql(f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname IN ('{base}', '{nueva}') "
         "AND pid <> pg_backend_pid()")
    if existe:
        psql(f'DROP DATABASE IF EXISTS "{base}_anterior"')
        psql(f'ALTER DATABASE "{base}" RENAME TO "{base}_anterior"')
    psql(f'ALTER DATABASE "{nueva}" RENAME TO "{base}"')
    if existe:
        psql(f'DROP DATABASE "{base}_anterior"')
    partidos = psql("SELECT count(*) FROM partidos", base)
    log(f"Base local {base} reemplazada con {dump.name} ({partidos} partidos)")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--restaurar", action="store_true", help="cargar el respaldo en la base local de Docker")
    parser.add_argument("--base", help="base local a reemplazar (default: la de credenciales.env)")
    args = parser.parse_args()
    try:
        dump = bajar_ultimo()
        if args.restaurar:
            restaurar(dump, args.base or credenciales()["POSTGRES_DB"])
    except Exception as e:  # noqa: BLE001
        log(f"ERROR: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
