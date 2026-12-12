"""
Vigía de la VM de ArgStats: revisa que todo ande y avisa al celular cuando algo se rompe.

Lo corre argstats-vigia.timer cada 30 minutos. Revisa:
  - servicios caídos (Postgres, PostgREST, Caddy, n8n, pantalla virtual, timers);
  - la API (PostgREST) y el sitio público responden;
  - disco lleno;
  - el respaldo diario: que exista uno de las últimas 30 horas y no haya fallado;
  - el programador: que corra cuando le toca y que sus cargas no fallen varias veces seguidas.

Avisa una vez cuando aparece un problema, lo recuerda cada 24 h si sigue, y avisa cuando
se resuelve. Los lunes manda un resumen corto (así se sabe que los avisos funcionan).

Canales (en /etc/argstats/avisos.env, se usan los que estén configurados):
  NTFY_TEMA, NTFY_SERVIDOR (default https://ntfy.sh)   -> app ntfy en el celular
  TELEGRAM_TOKEN, TELEGRAM_CHAT                        -> bot de Telegram

    python3 vigia.py            # revisa y avisa lo nuevo
    python3 vigia.py --probar   # manda un aviso de prueba
    python3 vigia.py --resumen  # manda el resumen ya
    python3 vigia.py --seco     # muestra lo que encuentra, sin avisar ni guardar estado
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ESTADO = Path(os.getenv("STATE_DIRECTORY", "/var/lib/argstats-vigia")) / "estado.json"
PROGRAMADOR = Path("/opt/argstats-n8n/project/.runtime/programador.json")
CANDADO = PROGRAMADOR.with_name("programador.lock")
RESPALDO = Path("/var/backups/argstats/estado.json")
API = "http://127.0.0.1:3001/equipos?select=equipo_id&limit=1"
SITIO = os.getenv("ARGSTATS_SITIO", "https://arg-stats.duckdns.org/")
SERVICIOS = ["postgresql", "postgrest", "caddy", "argstats-n8n", "argstats-xvfb",
             "argstats-programador.timer", "argstats-respaldo.timer"]

DISCO_MAX = 85                       # % usado
RESPALDO_MAX = timedelta(hours=30)
PROGRAMADOR_ATRASO = timedelta(hours=2)
FALLAS_PARA_AVISAR = 3               # chequeos seguidos con problemas (uno por hora)
RECORDAR = timedelta(hours=24)


def ahora():
    return datetime.now(timezone.utc)


def fecha(valor):
    return datetime.fromisoformat(str(valor).replace("Z", "+00:00"))


def leer_json(ruta):
    try:
        return json.loads(Path(ruta).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def http_codigo(url, timeout=20):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "argstats-vigia"}),
                                    timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:  # noqa: BLE001 - timeout, DNS, conexión rechazada
        return None


def hace(t):
    horas = (ahora() - t).total_seconds() / 3600
    return f"hace {horas:.0f} h" if horas < 48 else f"hace {horas / 24:.0f} días"


# --- Chequeos: cada uno devuelve {clave: descripción} de los problemas que encuentra ---

def chequear_servicios():
    problemas = {}
    for s in SERVICIOS:
        r = subprocess.run(["systemctl", "is-active", s], capture_output=True, text=True)
        if r.stdout.strip() != "active":
            problemas[f"servicio:{s}"] = f"El servicio {s} está {r.stdout.strip() or 'caído'}"
    return problemas


def chequear_web():
    problemas = {}
    codigo = http_codigo(API)
    if codigo != 200:
        problemas["api"] = f"La API (PostgREST) no responde bien: {codigo or 'sin respuesta'}"
    codigo = http_codigo(SITIO, timeout=30)
    if codigo != 200:
        problemas["sitio"] = f"El sitio no responde bien: {codigo or 'sin respuesta'}"
    return problemas


def chequear_disco():
    uso = shutil.disk_usage("/")
    pct = round(uso.used * 100 / uso.total)
    if pct >= DISCO_MAX:
        return {"disco": f"El disco está al {pct}% (quedan {uso.free // 2**30} GB)"}
    return {}


def chequear_respaldo():
    e = leer_json(RESPALDO)
    if not e:
        return {"respaldo": "No hay ningún respaldo de la base todavía"}
    if e.get("resultado") != "ok":
        return {"respaldo": f"El último respaldo falló ({e.get('detalle') or 'sin detalle'}). "
                            "Ver: journalctl -u argstats-respaldo"}
    if ahora() - fecha(e["fecha"]) > RESPALDO_MAX:
        return {"respaldo": f"El último respaldo es de {hace(fecha(e['fecha']))}"}
    return {}


def chequear_programador():
    e = leer_json(PROGRAMADOR)
    if not e or not e.get("proximo"):
        return {"programador": "El programador nunca terminó un chequeo"}
    problemas = {}
    corriendo = CANDADO.exists() and ahora().timestamp() - CANDADO.stat().st_mtime < 6 * 3600
    if not corriendo and ahora() - fecha(e["proximo"]) > PROGRAMADOR_ATRASO:
        problemas["programador:atrasado"] = (
            f"El programador no corre: le tocaba {hace(fecha(e['proximo']))}. "
            "Ver: systemctl status argstats-programador.timer")
    if CANDADO.exists() and not corriendo:
        problemas["programador:trabado"] = "El programador dejó el candado hace más de 6 h (¿se colgó?)"
    if e.get("fallas_seguidas", 0) >= FALLAS_PARA_AVISAR:
        detalle = "; ".join(e.get("problemas") or []) or "sin detalle"
        desde = f" desde {hace(fecha(e['fallas_desde']))}" if e.get("fallas_desde") else ""
        problemas["programador:fallas"] = (
            f"Las cargas fallan{desde} ({e['fallas_seguidas']} intentos): {detalle}. "
            "Log: /opt/argstats-n8n/project/.runtime/logs/programador.log")
    return problemas


def revisar():
    problemas = {}
    for chequeo in (chequear_servicios, chequear_web, chequear_disco, chequear_respaldo, chequear_programador):
        try:
            problemas.update(chequeo())
        except Exception as e:  # noqa: BLE001 - que un chequeo roto no tape a los demás
            problemas[f"vigia:{chequeo.__name__}"] = f"El chequeo {chequeo.__name__} se rompió: {e}"
    return problemas


# --- Avisos ------------------------------------------------------------------------------

def avisar(titulo, texto, urgente=False):
    """Manda el aviso por cada canal configurado. Devuelve True si al menos uno anduvo."""
    enviados = 0
    tema = os.getenv("NTFY_TEMA")
    if tema:
        cuerpo = {"topic": tema, "title": titulo, "message": texto,
                  "priority": 4 if urgente else 3, "tags": ["warning" if urgente else "white_check_mark"]}
        enviados += _post(os.getenv("NTFY_SERVIDOR", "https://ntfy.sh").rstrip("/") + "/", cuerpo, "ntfy")
    token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT")
    if token and chat:
        cuerpo = {"chat_id": chat, "text": f"{titulo}\n\n{texto}", "disable_web_page_preview": True}
        enviados += _post(f"https://api.telegram.org/bot{token}/sendMessage", cuerpo, "telegram")
    if not tema and not (token and chat):
        print("No hay canales de aviso configurados (/etc/argstats/avisos.env)", file=sys.stderr)
    return enviados > 0


def _post(url, cuerpo, canal):
    datos = json.dumps(cuerpo).encode("utf-8")
    req = urllib.request.Request(url, data=datos, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20):
            return 1
    except Exception as e:  # noqa: BLE001
        print(f"No pude avisar por {canal}: {e}", file=sys.stderr)  # sin la URL: lleva el token
        return 0


def resumen():
    lineas = []
    e = leer_json(RESPALDO) or {}
    if e.get("resultado") == "ok":
        lineas.append(f"Respaldo: {hace(fecha(e['fecha']))}, {e.get('bytes', 0) // 2**20} MB")
    p = leer_json(PROGRAMADOR) or {}
    if p.get("ultimo"):
        lineas.append(f"Último chequeo de partidos: {hace(fecha(p['ultimo']))}")
    try:
        r = subprocess.run(["psql", os.environ["ARGSTATS_DB_URL"], "-tAc",
                            "SELECT count(*) FROM partidos WHERE fecha_utc::timestamptz >= now() - interval '7 days' "
                            "AND goles_local IS NOT NULL"], capture_output=True, text=True, timeout=30)
        if r.returncode == 0:
            lineas.append(f"Partidos jugados en la semana: {r.stdout.strip()}")
    except Exception:  # noqa: BLE001
        pass
    uso = shutil.disk_usage("/")
    lineas.append(f"Disco: {round(uso.used * 100 / uso.total)}% usado")
    return "\n".join(lineas)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--probar", action="store_true")
    parser.add_argument("--resumen", action="store_true")
    parser.add_argument("--seco", action="store_true")
    args = parser.parse_args()

    if args.probar:
        ok = avisar("ArgStats: prueba", "Los avisos del servidor funcionan.")
        sys.exit(0 if ok else 1)

    problemas = revisar()
    if args.seco:
        print(json.dumps(problemas, indent=2, ensure_ascii=False) if problemas else "Todo bien")
        return

    estado = leer_json(ESTADO) or {}
    activos = estado.get("activos", {})  # clave -> {"desde", "avisado", "texto"}
    t = ahora()

    nuevos = [k for k in problemas if k not in activos]
    recordar = [k for k in problemas if k in activos and t - fecha(activos[k]["avisado"]) > RECORDAR]
    resueltos = [k for k in activos if k not in problemas]

    if nuevos or recordar:
        partes = [problemas[k] for k in nuevos]
        partes += [f"Sigue: {problemas[k]}" for k in recordar]
        titulo = "ArgStats: problema" if len(partes) == 1 else f"ArgStats: {len(partes)} problemas"
        if avisar(titulo, "\n\n".join(partes), urgente=True):
            for k in nuevos + recordar:
                activos.setdefault(k, {"desde": t.isoformat()})["avisado"] = t.isoformat()
    if resueltos:
        texto = "\n".join(f"Resuelto: {activos[k].get('texto', k)}" for k in resueltos)
        if avisar("ArgStats: resuelto", texto):
            for k in resueltos:
                activos.pop(k)
    for k, v in activos.items():
        if k in problemas:
            v["texto"] = problemas[k]

    # Resumen semanal: lunes desde las 10 de Argentina (13 UTC)
    semana = t.strftime("%G-%V")
    if args.resumen or (t.weekday() == 0 and t.hour >= 13 and estado.get("resumen") != semana):
        cuerpo = resumen()
        if activos:
            cuerpo += f"\nProblemas abiertos: {len(activos)}"
        if avisar("ArgStats: resumen semanal", cuerpo):
            estado["resumen"] = semana

    estado["activos"] = activos
    estado["ultimo"] = t.isoformat()
    ESTADO.parent.mkdir(parents=True, exist_ok=True)
    ESTADO.write_text(json.dumps(estado, indent=2, ensure_ascii=False), encoding="utf-8")
    if problemas:
        print("Problemas:", "; ".join(problemas.values()))


if __name__ == "__main__":
    main()
