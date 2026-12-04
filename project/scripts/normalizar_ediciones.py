"""
Pone cada partido de FotMob en la edición con el nombre que usa la base.

Los partidos viejos traen en el detalle el nombre que tenía el torneo en ese
momento ("Superliga", "Primera Division", "Primera Torneo de Transicion"...) o
ninguno ("Desconocido"). El inventario del backfill sabe de qué liga y
temporada de FotMob es cada partido, y con eso se elige la edición correcta.

Solo toca partidos que estén en el inventario y ligas que tengan regla
(por ahora, la Liga Profesional). Las ediciones que quedan vacías y sin
posiciones se borran.

Sin --aplicar solo muestra qué haría.

    python scripts/normalizar_ediciones.py
    python scripts/normalizar_ediciones.py --aplicar
"""
import argparse
import json
import os
import re
from collections import Counter
from pathlib import Path

import psycopg2
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")
INVENTARIO = PROJECT_ROOT / ".runtime" / "backfill" / "inventario.json"

ETAPAS = {"Apertura": "Apertura", "Clausura": "Clausura", "Inicial": "Inicial", "Final": "Final"}


def liga_profesional(season, nombre_crudo, partido=None):
    """(nombre_torneo, temporada) para un partido de la liga 112 de FotMob."""
    crudo = nombre_crudo or ""
    m = re.fullmatch(r"(\d{4}(?:/\d{4})?) - (\w+)", season)
    if m:
        base, etapa = m.groups()
        if base == "2016":  # FotMob solo tiene la final del torneo 2016: va con el resto del torneo
            return "Liga Profesional", "2016"
        if "Championship Final" in crudo or "Superfinal" in crudo:  # la final entre los campeones del Inicial y el Final
            return "Liga Profesional Superfinal", base
        return f"Liga Profesional {ETAPAS[etapa]}", base
    if "Libertadores" in crudo:
        return "Liga Profesional Liguilla Libertadores", season
    if "Sudamericana" in crudo:
        return "Liga Profesional Liguilla Sudamericana", season
    return "Liga Profesional", season


def copa_de_la_liga(season, nombre_crudo, partido=None):
    """(nombre_torneo, temporada) para un partido de la liga 10007 de FotMob (Copa de la Superliga,
    Copa Diego Maradona y Copa de la Liga son la misma competición)."""
    crudo = nombre_crudo or ""
    base = "Copa de la Liga Profesional"
    if crudo == f"{base} Playoff":
        return base, season  # el playoff va en la misma edición que la fase de grupos
    if crudo in {f"{base} {s}" for s in ("Fase Complementacion", "Fase Campeonato", "Final", "Desempate Descenso")}:
        return crudo, season  # ya normalizado
    if "Diego Armando Maradona" in crudo:  # 2020/2021: zonas, después fase Campeonato y fase Complementación
        if "Sudamericana" in crudo:
            return f"{base} Fase Complementacion", season
        if "Championship Group" in crudo:
            return f"{base} Fase Campeonato", season
        if "Championship Playoff" in crudo:
            return f"{base} Final", season
        return base, season
    if "Relegation" in crudo:
        return f"{base} Desempate Descenso", season
    return base, season  # el playoff ("... Playoff") va en la misma edición


def primera_nacional(season, nombre_crudo, partido=None):
    """(nombre_torneo, temporada) para un partido de la liga 8965 de FotMob. Se usan los nombres de
    2024 en adelante: "Primera Nacional" y sus etapas ("Zona A", "Promotion Playoff"...)."""
    crudo = (nombre_crudo or "").replace("Primera B Nacional", "Primera Nacional")
    crudo = crudo.replace(" Torneo de Transicion", "")
    if not crudo.startswith("Primera Nacional"):  # "Desconocido" u otro nombre suelto
        return "Primera Nacional", season
    return crudo, season


CIRILICAS = str.maketrans({"А": "A", "Е": "E", "о": "o"})  # FotMob escribe así algunas zonas


def tercera_categoria(season, nombre_crudo, partido=None):
    """(nombre_torneo, temporada) para un partido de la liga 9213 de FotMob, que junta dos torneos de
    tercera categoría: la Primera B Metropolitana y el Argentino A / Federal A. Se dejan los nombres
    históricos de cada uno y se emparejan las variantes de FotMob ("Zone 2", "- Promotion -"...)."""
    crudo = (nombre_crudo or "").translate(CIRILICAS)
    if crudo in ("", "Desconocido"):
        tablas = (partido or {}).get("tables") or []
        if any(t.startswith("Argentino A") for t in tablas):
            if len(tablas) == 1:  # una sola tabla: es la zona del partido
                return tablas[0].translate(CIRILICAS).replace(" Zone ", " Zona "), season
            return "Argentino A", season
        if (partido or {}).get("round") in ("1/4", "1/2", "final"):  # el reducido de la B Metro
            return "Primera B Metropolitana Promotion Playoff", season
        return "Primera B Metropolitana", season
    crudo = crudo.replace(" Torneo de Transicion", "").replace(" - ", " ").replace(" Zone ", " Zona ")
    crudo = crudo.replace("Primera B Metropolitana final stages", "Primera B Metropolitana Promotion Playoff")
    return crudo, season


REGLAS = {
    112: liga_profesional,
    9213: tercera_categoria,
    8965: primera_nacional,
    # Promoción entre la B Nacional y la tercera categoría (B Metro / Argentino A), 2010-2012. No es
    # el reducido ("Promotion Playoff"), por eso tiene nombre propio
    9170: lambda season, crudo, partido=None: ("Primera Nacional Promocion", season),
    10007: copa_de_la_liga,
    # Grupos, final y algún partido que FotMob anotó como amistoso: una edición por verano
    10075: lambda season, crudo, partido=None: ("Torneo de Verano", season),
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--aplicar", action="store_true")
    args = ap.parse_args()

    inventario = json.loads(INVENTARIO.read_text(encoding="utf-8"))
    origen = {int(m["matchId"]): (m["leagueId"], m["season"], m) for m in inventario["matches"] if m["leagueId"] in REGLAS}

    con = psycopg2.connect(os.environ["ARGSTATS_DB_URL"], connect_timeout=30)
    cur = con.cursor()
    cur.execute("""SELECT p.partido_id, e.edicion_id, e.nombre_torneo, e.temporada
                   FROM partidos p JOIN ediciones e USING (edicion_id)
                   WHERE p.partido_id = ANY(%s)""", (list(origen),))
    movidas = Counter()
    a_mover = []
    for partido_id, edicion_id, nombre, temporada in cur.fetchall():
        liga, season, partido = origen[partido_id]
        destino = REGLAS[liga](season, nombre, partido)
        if destino != (nombre, temporada):
            a_mover.append((partido_id, edicion_id, destino))
            movidas[(nombre, temporada, *destino)] += 1

    print("desde | hacia | partidos")
    for (n, t, dn, dt), c in sorted(movidas.items(), key=lambda x: x[0][1]):
        print(f"{n} {t} -> {dn} {dt} | {c}")
    print(f"\nTotal a mover: {len(a_mover)}")
    if not args.aplicar or not a_mover:
        print("(sin --aplicar no se toca nada)")
        return

    ids = {}
    for destino in {d for _, _, d in a_mover}:
        cur.execute("""INSERT INTO ediciones (nombre_torneo, temporada) VALUES (%s, %s)
                       ON CONFLICT (nombre_torneo, temporada) DO UPDATE SET nombre_torneo = EXCLUDED.nombre_torneo
                       RETURNING edicion_id""", destino)
        ids[destino] = cur.fetchone()[0]
    for partido_id, _, destino in a_mover:
        cur.execute("UPDATE partidos SET edicion_id = %s WHERE partido_id = %s", (ids[destino], partido_id))

    origenes = list({e for _, e, _ in a_mover})
    cur.execute("""DELETE FROM ediciones e WHERE edicion_id = ANY(%s)
                   AND NOT EXISTS (SELECT 1 FROM partidos p WHERE p.edicion_id = e.edicion_id)
                   AND NOT EXISTS (SELECT 1 FROM posiciones po WHERE po.edicion_id = e.edicion_id)
                   RETURNING nombre_torneo, temporada""", (origenes,))
    borradas = cur.fetchall()
    con.commit()
    print(f"Movidos {len(a_mover)} partidos. Ediciones vacías borradas: {borradas}")


if __name__ == "__main__":
    main()
