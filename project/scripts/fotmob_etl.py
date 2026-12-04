"""
ETL de partidos de FotMob para el sync de n8n.

Dos pasos separados:
- extraer_filas(data): convierte un JSON de matchDetails en filas por tabla
  (no toca la base).
- cargar_partidos(conn, payloads): junta las filas de todos los partidos y
  las escribe con un INSERT multi-fila por tabla. Así son unas pocas idas y
  vueltas a la base en vez de una por jugador/evento/tiro.

Todas las escrituras son upserts, así que cargar el mismo partido varias
veces no genera duplicados.
"""

import json
import re
from typing import Any

from psycopg2.extras import execute_values


# Margen para considerar que un partido sin jugar es el mismo que llega con
# otro ID (FotMob reprograma y le cambia el ID cuando confirma la fecha)
DIAS_REEMPLAZO = 21


# Columnas de stats_jugador_partido que salen de playerStats, en el orden del
# INSERT: (columna, clave de FotMob, "value" o "total" en las fracciones).
# Son las métricas que también publican otras fuentes; lo propio de FotMob va
# a la columna `fotmob` (ver stats_fotmob).
COLUMNAS_STATS = [
    ("tiros_al_arco", "ShotsOnTarget", "value"),
    ("tiros_bloqueados", "blocked_shots", "value"),
    ("tiros_al_palo", "shots_woodwork", "value"),
    ("xgot", "expected_goals_on_target_variant", "value"),
    ("npxg", "expected_goals_non_penalty", "value"),
    ("grandes_ocasiones_falladas", "big_chance_missed_title", "value"),
    ("pases_precisos", "accurate_passes", "value"),
    ("pases_intentados", "accurate_passes", "total"),
    ("pases_ultimo_tercio", "passes_into_final_third", "value"),
    ("pases_largos_precisos", "long_balls_accurate", "value"),
    ("pases_largos_intentados", "long_balls_accurate", "total"),
    ("centros_precisos", "accurate_crosses", "value"),
    ("centros_intentados", "accurate_crosses", "total"),
    ("ocasiones_creadas", "chances_created", "value"),
    ("grandes_ocasiones_creadas", "big_chance_created_team_title", "value"),
    ("toques", "touches", "value"),
    ("toques_area_rival", "touches_opp_box", "value"),
    ("regates_exitosos", "dribbles_succeeded", "value"),
    ("regates_intentados", "dribbles_succeeded", "total"),
    ("perdidas", "dispossessed", "value"),
    ("offsides", "Offsides", "value"),
    ("entradas", "matchstats.headers.tackles", "value"),
    ("intercepciones", "interceptions", "value"),
    ("despejes", "clearances", "value"),
    ("bloqueos", "shot_blocks", "value"),
    ("recuperaciones", "recoveries", "value"),
    ("regateado", "dribbled_past", "value"),
    ("duelos_ganados", "duel_won", "value"),
    ("duelos_perdidos", "duel_lost", "value"),
    ("duelos_terrestres_ganados", "ground_duels_won", "value"),
    ("duelos_terrestres_intentados", "ground_duels_won", "total"),
    ("duelos_aereos_ganados", "aerials_won", "value"),
    ("duelos_aereos_intentados", "aerials_won", "total"),
    ("faltas_cometidas", "fouls", "value"),
    ("faltas_recibidas", "was_fouled", "value"),
    ("penales_ganados", "penalties_won", "value"),
    ("penales_cometidos", "conceded_penalties", "value"),
    ("penales_errados", "missed_penalty", "value"),
    ("errores_gol", "errors_led_to_goal", "value"),
    ("goles_en_contra", "owngoal", "value"),
]

# Solo de arqueros: en el resto de los jugadores quedan en NULL (no aplica)
COLUMNAS_ARQUERO = [
    ("atajadas", "saves", "value"),
    ("goles_recibidos", "goals_conceded", "value"),
    ("xgot_recibido", "expected_goals_on_target_faced", "value"),
    ("penales_atajados", "saved_penalties", "value"),
]

# Claves que ya tienen columna propia o que se calculan con otras (no se
# repiten en `fotmob`)
CLAVES_CON_COLUMNA = {
    "minutes_played", "rating_title", "goals", "assists", "expected_goals", "expected_assists",
    "total_shots", "ShotsOffTarget",
    *(k for _, k, _ in COLUMNAS_STATS), *(k for _, k, _ in COLUMNAS_ARQUERO),
}
CLAVES_DERIVADAS = {"xg_and_xa", "shot_accuracy", "goals_prevented", None}


def stats_por_clave(player_data: dict[str, Any]) -> dict[str, dict]:
    """Todas las estadísticas de un jugador por su clave de FotMob (la primera vez que aparece)."""
    stats = {}

    for grupo in player_data.get("stats", []) or []:
        for stat_info in (grupo.get("stats") or {}).values() if isinstance(grupo, dict) else []:
            if isinstance(stat_info, dict):
                stats.setdefault(stat_info.get("key"), stat_info.get("stat") or {})

    return stats


def valor_stat(stats: dict[str, dict], clave: str, campo: str = "value", faltante=0):
    """
    FotMob no manda la estadística cuando vale 0 (un jugador que no pateó no
    trae ShotsOnTarget): si el jugador tiene estadísticas, lo que falta es 0.
    """
    stat = stats.get(clave)
    if stat is None:
        return faltante
    valor = stat.get(campo)
    return valor if valor is not None else faltante


def stats_fotmob(player_data: dict[str, Any], stats: dict[str, dict]) -> str | None:
    """JSON con lo propio de FotMob: lo que no tiene columna ni se calcula con otras."""
    propias = {}

    for clave, stat in stats.items():
        if clave in CLAVES_CON_COLUMNA or clave in CLAVES_DERIVADAS or "value" not in stat:
            continue
        propias[clave] = [stat["value"], stat["total"]] if "total" in stat else stat["value"]

    if player_data.get("isPotm"):
        propias["jugador_del_partido"] = True

    return json.dumps(propias) if propias else None


def tarjetas_por_jugador(eventos: list[dict]) -> dict[int, tuple[bool, bool]] | None:
    """
    (amarilla, roja) por jugador según los eventos del partido. La doble
    amarilla cuenta como amarilla y roja. None si el partido no tiene eventos:
    no se sabe quién fue amonestado.
    """
    if not eventos:
        return None

    tarjetas = {}

    for ev in eventos:
        if ev.get("type") != "Card":
            continue
        j_id = (ev.get("player") or {}).get("id") or ev.get("playerId")
        if not j_id:
            continue
        amarilla, roja = tarjetas.get(int(j_id), (False, False))
        carta = ev.get("card")
        tarjetas[int(j_id)] = (amarilla or carta in ("Yellow", "YellowRed"), roja or carta in ("Red", "YellowRed"))

    return tarjetas


# En algunas temporadas FotMob carga la competición como una sub-liga con un
# nombre genérico (Copa Argentina 2024 y 2025 llegan como "Cup", con
# parentLeagueId 9305): se usa el nombre de la liga madre.
NOMBRES_GENERICOS = {"Cup"}
NOMBRE_LIGA_MADRE = {9305: "Copa Argentina"}
# Ligas que FotMob nombra en inglés
NOMBRE_POR_LIGA = {9381: "Supercopa Argentina"}  # llega como "Super Cup"


def nombre_liga(gen: dict[str, Any]) -> str:
    if gen.get("leagueId") in NOMBRE_POR_LIGA:
        return NOMBRE_POR_LIGA[gen["leagueId"]]
    nombre = gen.get("leagueName") or "Desconocido"
    if nombre in NOMBRES_GENERICOS:
        return NOMBRE_LIGA_MADRE.get(gen.get("parentLeagueId"), nombre)
    return ALIAS_LIGA.get(nombre, nombre)


# Estados de un partido jugado (con resultado definitivo)
TERMINADOS = ("FT", "AET", "Pen")


def estado_partido(status: dict[str, Any]) -> str:
    """
    Estado normalizado a partir de header.status de FotMob. FotMob no siempre manda
    reason.short (pasa en partidos viejos y en algunos del ascenso): antes esos quedaban
    "N/A" aunque estuvieran terminados y nunca se volvían a revisar.
      terminado      -> FT, AET o Pen (o el código que mande FotMob: AW, Ab...)
      cancelado      -> el código de FotMob (PP, Ab, Canc) o "Canc"
      sin terminar   -> "N/A" (sin goles; también los empezados que nunca terminaron)
    """
    reason = status.get("reason") or {}
    corto = reason.get("short")

    if status.get("cancelled"):
        return corto or "Canc"

    if status.get("finished"):
        if corto:
            return corto
        return "Pen" if reason.get("penalties") else "FT"

    # Sin terminar: por jugar, en vivo o un partido viejo que FotMob dejó a medias.
    # Ninguno tiene resultado definitivo (ver resultado_partido).
    return corto or "N/A"


def resultado_partido(status: dict[str, Any], teams: list[dict[str, Any]]) -> tuple[str, Any, Any]:
    """(estado, goles_local, goles_visitante): sin resultado definitivo, goles NULL (no 0-0)."""
    estado = estado_partido(status)
    con_resultado = bool(status.get("finished")) or (bool(status.get("cancelled")) and bool(status.get("started")))
    if not con_resultado:
        return estado, None, None
    return estado, teams[0].get("score"), teams[1].get("score")


def temporada_de(season: str | None) -> str | None:
    """Temporada de FotMob sin la etapa: "2013/2014 - Inicial" -> "2013/2014"."""
    return str(season).split(" - ")[0].strip() if season else None


# Eventos que se guardan cuando FotMob no les manda ID (los demás, como cambios
# o fin del tiempo, nunca traían ID y no se guardan)
TIPOS_EVENTO = {"Goal", "Card", "MissedPenalty"}


def id_evento_sintetico(partido_id: int, n: int) -> int:
    """ID negativo para el n-ésimo evento sin ID de un partido."""
    return -(partido_id * 1000 + n)


def extraer_nombre(obj_name) -> str:
    # A veces viene como string y a veces como {"fullName": ...}
    if isinstance(obj_name, dict):
        return obj_name.get("fullName", "Desconocido")

    return str(obj_name) if obj_name else "Desconocido"


def ronda_playoff(texto: str) -> str | None:
    """'8th Finals' -> '1/8', 'Quarter-finals' -> '1/4', 'Semi-finals' -> '1/2', 'Final' -> 'final'."""
    texto = texto.strip().lower()
    match = re.fullmatch(r"(\d+)(st|nd|rd|th) finals", texto)

    if match:
        return f"1/{match.group(1)}"

    return {"quarter-finals": "1/4", "semi-finals": "1/2", "final": "final", "finals": "final"}.get(texto)


# Rondas que FotMob nombra sin decir el tamaño ("1st Round"): por torneo, su equivalente
RONDAS_POR_TORNEO = {
    ("Copa Argentina", "1st Round"): "1/32",  # 64 equipos en la primera ronda
}


def normalizar_ronda(ronda) -> tuple[str | None, str, bool]:
    """
    FotMob a veces manda la ronda con la etapa adelante. Devuelve
    (etapa, ronda, es_playoff), con la ronda en el formato que ya usa la base:
    "Clausura - Round 13"      -> ("Clausura", "13", False)
    "Apertura - 8th Finals"    -> ("Apertura", "1/8", True)
    "Clausura - Semi-finals"   -> ("Clausura", "1/2", True)
    Sin etapa adelante, las eliminatorias se pasan al mismo formato
    ("16th Finals" de la Copa -> "1/16") y el resto se deja como viene ("13", "1st Round").
    """
    ronda = str(ronda) if ronda is not None else "N/A"
    match = re.fullmatch(r"\s*(.+?)\s+-\s+(.+?)\s*", ronda)

    if not match:
        # Sin etapa (copas): las rondas eliminatorias en el mismo formato ("16th Finals" -> "1/16")
        return None, ronda_playoff(ronda) or ronda, False

    etapa, resto = match.group(1), match.group(2)
    numero = re.fullmatch(r"Round\s+(\d+)", resto)

    if numero:
        return etapa, numero.group(1), False

    playoff = ronda_playoff(resto)

    if playoff:
        return etapa, playoff, True

    return etapa, resto, False


def normalizar_torneo(nombre: str, etapa: str | None, es_playoff: bool = False) -> str:
    """
    Si la etapa viene en la ronda y no en el nombre, se la agrega, igual que
    como FotMob nombraba antes los torneos:
    "Liga Profesional Argentina" + "Clausura"          -> "Liga Profesional Clausura"
    "Liga Profesional Argentina" + "Clausura" (playoff) -> "Liga Profesional Clausura"
    En Primera (Apertura, Clausura y Copa de la Liga) el playoff es parte del mismo
    torneo: va a la misma edición y se distingue por la ronda (1/8, 1/4, 1/2, final).
    En el resto ("Primera Nacional" + playoff) el reducido sigue siendo su propia edición.
    """
    # La final de la Copa de la Liga (la Diego Maradona 2020/21 la tenía como etapa)
    # es parte de la copa. En la Liga Profesional, "Final" es un torneo (2013 y 2014).
    final_de_copa = nombre.startswith("Copa de la Liga Profesional") and (etapa or "").lower() == "final"
    if etapa and etapa.lower() not in nombre.lower() and not final_de_copa:
        nombre = f"{nombre.removesuffix(' Argentina')} {etapa}"

    if es_playoff and "playoff" not in nombre.lower() and not es_primera(nombre):
        nombre = f"{nombre} Playoff"

    return nombre


def es_primera(nombre: str) -> bool:
    """Torneos de Primera cuyo playoff va en la misma edición."""
    return nombre.startswith(("Liga Profesional", "Copa de la Liga Profesional"))


def minutos_cambio(jugador: dict[str, Any]) -> tuple[int | None, int | None]:
    """(minuto de entrada, minuto de salida) según performance.substitutionEvents de la alineación."""
    entrada = salida = None

    for ev in (jugador.get("performance") or {}).get("substitutionEvents") or []:
        if ev.get("type") == "subIn" and entrada is None:
            entrada = ev.get("time")
        elif ev.get("type") == "subOut" and salida is None:
            salida = ev.get("time")

    return entrada, salida


def entero(valor) -> int | None:
    try:
        return int(valor)
    except (TypeError, ValueError):
        return None


def perfil_jugador(p: dict[str, Any]) -> tuple:
    """Datos del jugador que vienen en la alineación, en el orden del INSERT de perfiles."""
    return (
        p["id"],
        extraer_nombre(p.get("name")),
        p.get("firstName") or None,
        p.get("lastName") or None,
        p.get("countryName") or None,
        p.get("countryCode") or None,
        p.get("usualPlayingPositionId"),  # 0 arquero, 1 defensor, 2 mediocampista, 3 delantero
        str(p["optaId"]) if p.get("optaId") else None,
        p.get("nationalTeamId") or None,
    )


def ciudad_y_provincia(texto) -> tuple[str | None, str | None]:
    """
    "Capital Federal, Ciudad de Buenos Aires" -> ("Capital Federal", "Ciudad de Buenos Aires").
    FotMob a veces corta el texto a 32 o 40 caracteres, pero la ciudad (antes
    de la coma) llega siempre entera: es la que identifica al estadio.
    """
    ciudad, _, provincia = str(texto or "").partition(",")
    return ciudad.strip() or None, provincia.strip() or None


def datos_info_box(info: dict[str, Any]) -> dict[str, Any]:
    """Árbitro, estadio, público e ida/vuelta del infoBox de matchFacts."""
    arbitro = info.get("Referee") or {}
    estadio = info.get("Stadium") or {}
    llave = info.get("legInfo") or {}
    # linkToOtherLeg: "/matches/a-vs-b/3wkloc4n#5062596"
    otro = str(llave.get("linkToOtherLeg") or "").rpartition("#")[2]
    ciudad, provincia = ciudad_y_provincia(estadio.get("city"))

    return {
        "arbitro": (arbitro["text"], arbitro.get("country") or None, arbitro.get("countryCode") or None)
        if arbitro.get("text") else None,
        "estadio": (
            estadio["name"],
            ciudad,
            provincia,
            estadio.get("country") or None,
            entero(estadio.get("capacity")),
            estadio.get("lat"),
            estadio.get("long"),
            estadio.get("surface") or None,
        ) if estadio.get("name") else None,
        "asistencia": entero(info.get("Attendance")),
        "llave_numero": entero(llave.get("bestOfNum")),
        "llave_partido_id": entero(otro),
    }


def extraer_lineup(lineups: dict[str, Any]) -> list[tuple[Any, dict, bool]]:
    """
    Devuelve (equipo_id, jugador, es_titular). FotMob tiene dos formatos:
    el viejo (lineup.lineup[].players/bench) y el actual
    (homeTeam/awayTeam con starters/subs).
    """
    jugadores = []

    for team in lineups.get("lineup", []) or []:
        t_id = team.get("teamId")

        for row in team.get("players", []) or []:
            jugadores += [(t_id, p, True) for p in row]

        jugadores += [(t_id, p, False) for p in team.get("bench", []) or []]

    for team_key in ("homeTeam", "awayTeam"):
        team = lineups.get(team_key) or {}
        t_id = team.get("id")

        jugadores += [(t_id, p, True) for p in team.get("starters") or []]
        jugadores += [(t_id, p, False) for p in team.get("subs") or []]

    return jugadores


def extraer_filas(data: dict[str, Any], temporada: str | None = None) -> dict[str, Any] | None:
    """
    Filas de un partido por tabla, o None si el payload no trae datos de partido.
    El matchDetails no dice la temporada: sin `temporada` (la del fixture) se usa
    el año de la fecha, que no sirve para las que cruzan dos años ("2016/2017").
    """
    gen = data.get("general") or {}
    head = data.get("header") or {}
    status = head.get("status") or {}
    reason = status.get("reason") or {}
    content = data.get("content") or {}
    match_facts = content.get("matchFacts") or {}

    if not gen or not head or "teams" not in head:
        return None

    partido_id = int(gen["matchId"])
    fecha = gen.get("matchTimeUTCDate")
    etapa, ronda, es_playoff = normalizar_ronda(gen.get("matchRound", "N/A"))
    torneo = normalizar_torneo(nombre_liga(gen), etapa, es_playoff)
    ronda = RONDAS_POR_TORNEO.get((torneo, ronda), ronda)
    edicion = (torneo, temporada_de(temporada) or (fecha[:4] if fecha else "Desc"))

    local, visitante = head["teams"][0], head["teams"][1]
    loc_id, vis_id = local["id"], visitante["id"]
    estado, goles_local, goles_visitante = resultado_partido(status, head["teams"])

    penales_loc, penales_vis = None, None
    if "penalties" in reason:
        pens = reason["penalties"]
        penales_loc = pens[0] if len(pens) > 0 else None
        penales_vis = pens[1] if len(pens) > 1 else None

    info = datos_info_box(match_facts.get("infoBox") or {})
    figura = match_facts.get("playerOfTheMatch") or {}
    clima = content.get("weather")

    filas = {
        "edicion": edicion,
        "equipos": [
            (loc_id, local["name"], local["name"]),
            (vis_id, visitante["name"], visitante["name"]),
        ],
        "jugadores": [],
        # edicion_id se completa en cargar_partidos, cuando ya existe la edición
        "partido": {
            "partido_id": partido_id,
            "equipo_local_id": loc_id,
            "equipo_visitante_id": vis_id,
            "fecha_utc": fecha,
            "ronda": ronda,
            # Sin resultado definitivo: NULL, no 0-0
            "goles_local": goles_local,
            "goles_visitante": goles_visitante,
            "penales_local": penales_loc,
            "penales_visitante": penales_vis,
            "estado": estado,
            "metadata": json.dumps(content.get("stats", {})),
            "jugador_del_partido_id": figura.get("id") or None,
            "llave_numero": info["llave_numero"],
            "llave_partido_id": info["llave_partido_id"],
            "asistencia": info["asistencia"],
            "clima": json.dumps(clima) if clima else None,
        },
        # arbitro_id y estadio_id también se completan en cargar_partidos
        "arbitro": info["arbitro"],
        "estadio": info["estadio"],
        "perfiles": [],
        "tecnicos": [],
        "partido_equipos": [],
        "bajas": [],
        "stats": [],
        "alineaciones": [],
        "eventos": [],
        "tiros": [],
        "momentum": [],
    }

    if figura.get("id"):
        filas["jugadores"].append((figura["id"], extraer_nombre(figura.get("name"))))

    # Un registro por equipo, con o sin alineación (el color siempre viene)
    lineup = content.get("lineup") or {}
    colores = (gen.get("teamColors") or {}).get("lightMode") or {}

    for lado, t_id, es_local in (("homeTeam", loc_id, True), ("awayTeam", vis_id, False)):
        team = lineup.get(lado) or {}
        tecnico = team.get("coach") if isinstance(team.get("coach"), dict) else {}

        if tecnico.get("id"):
            filas["tecnicos"].append((
                tecnico["id"],
                extraer_nombre(tecnico.get("name")),
                tecnico.get("firstName") or None,
                tecnico.get("lastName") or None,
                tecnico.get("countryName") or None,
                tecnico.get("countryCode") or None,
            ))

        filas["partido_equipos"].append((
            partido_id,
            t_id,
            es_local,
            tecnico.get("id") or None,
            team.get("formation") or None,
            team.get("rating"),
            team.get("averageStarterAge"),
            team.get("totalStarterMarketValue"),
            colores.get("home" if es_local else "away"),
        ))

        for baja in team.get("unavailable") or []:
            if not baja.get("id"):
                continue

            motivo = baja.get("unavailability") or {}
            filas["jugadores"].append((baja["id"], extraer_nombre(baja.get("name"))))
            filas["perfiles"].append(perfil_jugador(baja))
            filas["bajas"].append((
                partido_id,
                t_id,
                baja["id"],
                motivo.get("type"),
                entero(motivo.get("injuryId")),
                motivo.get("expectedReturn"),
            ))

    eventos_obj = match_facts.get("events")
    eventos = eventos_obj.get("events", []) if isinstance(eventos_obj, dict) else []
    tarjetas = tarjetas_por_jugador(eventos)

    for p_id_str, p_data in (content.get("playerStats") or {}).items():
        try:
            jugador_id = int(p_id_str)
        except ValueError:
            continue

        stats = stats_por_clave(p_data)
        arquero = bool(p_data.get("isGoalkeeper"))
        # Total de tiros: FotMob a veces no manda total_shots, pero siempre es al arco + afuera + bloqueados
        tiros = valor_stat(stats, "total_shots", faltante=None)
        if tiros is None:
            tiros = sum(valor_stat(stats, k) for k in ("ShotsOnTarget", "ShotsOffTarget", "blocked_shots"))
        amarilla, roja = (None, None) if tarjetas is None else tarjetas.get(jugador_id, (False, False))

        filas["jugadores"].append((jugador_id, extraer_nombre(p_data.get("name"))))
        filas["stats"].append((
            partido_id,
            jugador_id,
            p_data.get("teamId"),
            valor_stat(stats, "minutes_played"),
            valor_stat(stats, "rating_title", faltante=None),
            valor_stat(stats, "goals"),
            valor_stat(stats, "assists"),
            valor_stat(stats, "expected_goals", faltante=0.0),
            valor_stat(stats, "expected_assists", faltante=0.0),
            amarilla,
            roja,
            tiros,
            *(valor_stat(stats, clave, campo) for _, clave, campo in COLUMNAS_STATS),
            *(valor_stat(stats, clave, campo) if arquero else None for _, clave, campo in COLUMNAS_ARQUERO),
            stats_fotmob(p_data, stats),
        ))

    alineacion = extraer_lineup(lineup)
    # FotMob marca solo al capitán: en los equipos sin capitán marcado queda NULL, no False
    con_capitan = {t_id for t_id, p, _ in alineacion if p.get("isCaptain")}

    for t_id, p, es_titular in alineacion:
        j_id = p.get("id")
        if not j_id:
            continue

        posicion = p.get("role") or p.get("positionId")
        entrada, salida = minutos_cambio(p)
        filas["jugadores"].append((j_id, extraer_nombre(p.get("name"))))
        filas["perfiles"].append(perfil_jugador(p))
        filas["alineaciones"].append((
            partido_id,
            t_id,
            j_id,
            es_titular,
            p.get("shirtNumber"),
            str(posicion) if posicion is not None else None,
            entrada,
            salida,
            entero(p.get("age")),
            entero(p.get("marketValue")),
            bool(p.get("isCaptain")) if t_id in con_capitan else None,
        ))

    sinteticos = 0
    for ev in eventos:
        ev_id = ev.get("eventId")
        if not ev_id:
            # Desde el Clausura 2026 FotMob manda eventId 0 en goles y tarjetas:
            # se les da un ID negativo estable por partido (no choca con los de
            # FotMob) y se borran y reinsertan en cada carga (ver cargar_partidos)
            if ev.get("type") not in TIPOS_EVENTO:
                continue
            sinteticos += 1
            ev_id = id_evento_sintetico(partido_id, sinteticos)

        jugador = ev.get("player") or {}
        # FotMob manda id 0 cuando no sabe quién fue (pasa en el ascenso): queda en NULL
        j_id = jugador.get("id") or None
        if j_id:
            filas["jugadores"].append((j_id, extraer_nombre(jugador.get("name"))))

        filas["eventos"].append((
            ev_id,
            partido_id,
            loc_id if ev.get("isHome") else vis_id,
            j_id,
            ev.get("time"),
            ev.get("type"),
            # En el formato nuevo el gol en contra viene aparte (ownGoal), no en goalDescription
            ev.get("card") or ev.get("goalDescription") or ("Own goal" if ev.get("ownGoal") in (True, "True", "true") else None),
            int(ev["assistPlayerId"]) if ev.get("type") == "Goal" and ev.get("assistPlayerId") else None,
        ))

    for t in (content.get("shotmap") or {}).get("shots", []) or []:
        t_id = t.get("id")
        if not t_id:
            continue

        j_id = t.get("playerId") or None
        if j_id:
            filas["jugadores"].append((j_id, t.get("playerName", "Desc")))

        filas["tiros"].append((
            t_id,
            partido_id,
            t.get("teamId"),
            j_id,
            t.get("min"),
            t.get("x"),
            t.get("y"),
            t.get("expectedGoals"),
            t.get("expectedGoalsOnTarget"),
            t.get("shotType"),
            t.get("eventType"),
            t.get("situation"),
        ))

    momentum = ((match_facts.get("momentum") or {}).get("main") or {}).get("data") or []

    for m in momentum:
        filas["momentum"].append((partido_id, m.get("minute"), m.get("value")))

    return filas


def sin_duplicados(
    filas: list[tuple],
    clave=lambda fila: fila[0],
    ultimo_gana: bool = True,
) -> list[tuple]:
    """
    Un INSERT multi-fila con ON CONFLICT DO UPDATE falla si la misma clave
    aparece dos veces en el lote, así que se deduplica antes.
    """
    vistos = {}

    for fila in filas:
        k = clave(fila)
        if ultimo_gana or k not in vistos:
            vistos[k] = fila

    return list(vistos.values())


def primeras_dos(fila: tuple):
    return fila[:2]


def cargar_partidos(conn, payloads: list[dict[str, Any]], temporada: str | None = None) -> dict[str, list[int]]:
    """
    Carga varios matchDetails en una sola pasada (dentro de la transacción de
    conn). Devuelve los partido_id cargados y los de filas viejas que se
    reemplazaron; los payloads sin datos de partido se ignoran.
    """
    todas = [f for f in (extraer_filas(p, temporada) for p in payloads) if f]

    if not todas:
        return {"cargados": [], "reemplazados": []}

    cur = conn.connection.cursor()

    def insertar(sql: str, filas: list[tuple], fetch: bool = False):
        if not filas:
            return []

        return execute_values(cur, sql, filas, page_size=1000, fetch=fetch)

    ediciones = insertar("""
        INSERT INTO ediciones (nombre_torneo, temporada) VALUES %s
        ON CONFLICT (nombre_torneo, temporada) DO UPDATE
            SET nombre_torneo = EXCLUDED.nombre_torneo
        RETURNING nombre_torneo, temporada, edicion_id
    """, sin_duplicados([f["edicion"] for f in todas], clave=primeras_dos), fetch=True)

    edicion_ids = {(torneo, temporada): ed_id for torneo, temporada, ed_id in ediciones}

    insertar("""
        INSERT INTO equipos (equipo_id, nombre_fuente, nombre_corto) VALUES %s
        ON CONFLICT (equipo_id) DO UPDATE SET
            nombre_fuente = EXCLUDED.nombre_fuente,
            nombre_corto = EXCLUDED.nombre_corto
    """, sin_duplicados([e for f in todas for e in f["equipos"]]))

    insertar("""
        INSERT INTO jugadores (jugador_id, nombre_completo) VALUES %s
        ON CONFLICT (jugador_id) DO UPDATE SET
            nombre_completo = EXCLUDED.nombre_completo
    """, sin_duplicados([j for f in todas for j in f["jugadores"]]))

    # Lo que no viene (None) no pisa lo que ya estaba
    insertar("""
        INSERT INTO jugadores (jugador_id, nombre_completo, nombre, apellido, pais, pais_codigo,
                               posicion_habitual_id, opta_id, seleccion_id) VALUES %s
        ON CONFLICT (jugador_id) DO UPDATE SET
            nombre = COALESCE(EXCLUDED.nombre, jugadores.nombre),
            apellido = COALESCE(EXCLUDED.apellido, jugadores.apellido),
            pais = COALESCE(EXCLUDED.pais, jugadores.pais),
            pais_codigo = COALESCE(EXCLUDED.pais_codigo, jugadores.pais_codigo),
            posicion_habitual_id = COALESCE(EXCLUDED.posicion_habitual_id, jugadores.posicion_habitual_id),
            opta_id = COALESCE(EXCLUDED.opta_id, jugadores.opta_id),
            seleccion_id = COALESCE(EXCLUDED.seleccion_id, jugadores.seleccion_id)
    """, sin_duplicados([j for f in todas for j in f["perfiles"]]))

    insertar("""
        INSERT INTO tecnicos (tecnico_id, nombre_completo, nombre, apellido, pais, pais_codigo) VALUES %s
        ON CONFLICT (tecnico_id) DO UPDATE SET
            nombre_completo = EXCLUDED.nombre_completo,
            nombre = COALESCE(EXCLUDED.nombre, tecnicos.nombre),
            apellido = COALESCE(EXCLUDED.apellido, tecnicos.apellido),
            pais = COALESCE(EXCLUDED.pais, tecnicos.pais),
            pais_codigo = COALESCE(EXCLUDED.pais_codigo, tecnicos.pais_codigo)
    """, sin_duplicados([t for f in todas for t in f["tecnicos"]]))

    # Árbitros y estadios no tienen ID en FotMob: se identifican por nombre (y ciudad)
    arbitros = insertar("""
        INSERT INTO arbitros (nombre_completo, pais, pais_codigo) VALUES %s
        ON CONFLICT (nombre_completo) DO UPDATE SET
            pais = COALESCE(EXCLUDED.pais, arbitros.pais),
            pais_codigo = COALESCE(EXCLUDED.pais_codigo, arbitros.pais_codigo)
        RETURNING nombre_completo, arbitro_id
    """, sin_duplicados([f["arbitro"] for f in todas if f["arbitro"]]), fetch=True)
    arbitro_ids = dict(arbitros)

    estadios = insertar("""
        INSERT INTO estadios (nombre, ciudad, provincia, pais, capacidad, latitud, longitud, superficie) VALUES %s
        ON CONFLICT (nombre, ciudad) DO UPDATE SET
            -- La provincia puede venir cortada: se queda la más larga
            provincia = CASE WHEN length(EXCLUDED.provincia) > coalesce(length(estadios.provincia), 0)
                             THEN EXCLUDED.provincia ELSE estadios.provincia END,
            pais = COALESCE(EXCLUDED.pais, estadios.pais),
            capacidad = COALESCE(EXCLUDED.capacidad, estadios.capacidad),
            latitud = COALESCE(EXCLUDED.latitud, estadios.latitud),
            longitud = COALESCE(EXCLUDED.longitud, estadios.longitud),
            superficie = COALESCE(EXCLUDED.superficie, estadios.superficie)
        RETURNING nombre, ciudad, estadio_id
    """, sin_duplicados([f["estadio"] for f in todas if f["estadio"]], clave=primeras_dos), fetch=True)
    estadio_ids = {(nombre, ciudad): e_id for nombre, ciudad, e_id in estadios}

    # En el update la metadata se mergea (||) para no pisar datos de otras
    # fuentes (ej. odds), y se refrescan fecha/ronda por si el partido se
    # cargó antes de jugarse.
    partidos = [
        (
            f["partido"]["partido_id"],
            edicion_ids[f["edicion"]],
            f["partido"]["equipo_local_id"],
            f["partido"]["equipo_visitante_id"],
            f["partido"]["fecha_utc"],
            f["partido"]["ronda"],
            f["partido"]["goles_local"],
            f["partido"]["goles_visitante"],
            f["partido"]["penales_local"],
            f["partido"]["penales_visitante"],
            f["partido"]["estado"],
            f["partido"]["metadata"],
            arbitro_ids.get(f["arbitro"][0]) if f["arbitro"] else None,
            estadio_ids.get(f["estadio"][:2]) if f["estadio"] else None,
            f["partido"]["jugador_del_partido_id"],
            f["partido"]["llave_numero"],
            f["partido"]["llave_partido_id"],
            f["partido"]["asistencia"],
            f["partido"]["clima"],
        )
        for f in todas
    ]

    partidos = sin_duplicados(partidos)

    # Si FotMob le cambió el ID a un partido (pasa con los reprogramados),
    # el viejo queda como una fila sin jugar del mismo cruce y edición.
    # Se borra antes de insertar el nuevo para no tener el partido dos veces.
    # Solo se borran filas sin jugar, así que nunca se pierde un resultado.
    reemplazados = insertar(f"""
        DELETE FROM partidos o
        USING (VALUES %s) AS n(partido_id, edicion_id, equipo_local_id, equipo_visitante_id, fecha_utc)
        WHERE o.edicion_id = n.edicion_id
          AND o.equipo_local_id = n.equipo_local_id
          AND o.equipo_visitante_id = n.equipo_visitante_id
          AND o.partido_id <> n.partido_id
          AND (o.goles_local IS NULL OR o.estado = 'N/A')
          AND ABS(EXTRACT(EPOCH FROM (o.fecha_utc::text::timestamptz - n.fecha_utc::timestamptz)))
              <= {DIAS_REEMPLAZO} * 86400
        RETURNING o.partido_id
    """, [(p[0], p[1], p[2], p[3], p[4]) for p in partidos if p[4]], fetch=True)

    insertar("""
        INSERT INTO partidos (
            partido_id, edicion_id, equipo_local_id, equipo_visitante_id,
            fecha_utc, ronda, goles_local, goles_visitante,
            penales_local, penales_visitante, estado, metadata,
            arbitro_id, estadio_id, jugador_del_partido_id,
            llave_numero, llave_partido_id, asistencia, clima
        ) VALUES %s
        ON CONFLICT (partido_id) DO UPDATE SET
            edicion_id = EXCLUDED.edicion_id,
            -- En las copas FotMob publica el cruce antes de que se defina, con un equipo
            -- provisorio ("Banfield/Boca Juniors"): el detalle trae el equipo real
            equipo_local_id = EXCLUDED.equipo_local_id,
            equipo_visitante_id = EXCLUDED.equipo_visitante_id,
            estado = EXCLUDED.estado,
            goles_local = EXCLUDED.goles_local,
            goles_visitante = EXCLUDED.goles_visitante,
            penales_local = EXCLUDED.penales_local,
            penales_visitante = EXCLUDED.penales_visitante,
            fecha_utc = COALESCE(EXCLUDED.fecha_utc, partidos.fecha_utc),
            ronda = EXCLUDED.ronda,
            metadata = CASE
                WHEN jsonb_typeof(EXCLUDED.metadata) <> 'object' THEN partidos.metadata
                WHEN jsonb_typeof(partidos.metadata) = 'object' THEN partidos.metadata || EXCLUDED.metadata
                ELSE EXCLUDED.metadata
            END,
            arbitro_id = COALESCE(EXCLUDED.arbitro_id, partidos.arbitro_id),
            estadio_id = COALESCE(EXCLUDED.estadio_id, partidos.estadio_id),
            jugador_del_partido_id = COALESCE(EXCLUDED.jugador_del_partido_id, partidos.jugador_del_partido_id),
            llave_numero = COALESCE(EXCLUDED.llave_numero, partidos.llave_numero),
            llave_partido_id = COALESCE(EXCLUDED.llave_partido_id, partidos.llave_partido_id),
            asistencia = COALESCE(EXCLUDED.asistencia, partidos.asistencia),
            clima = COALESCE(EXCLUDED.clima, partidos.clima)
    """, partidos)

    insertar("""
        INSERT INTO partido_equipos (partido_id, equipo_id, es_local, tecnico_id, formacion, rating,
                                     edad_promedio_titulares, valor_mercado_titulares, color) VALUES %s
        ON CONFLICT (partido_id, equipo_id) DO UPDATE SET
            es_local = EXCLUDED.es_local,
            tecnico_id = COALESCE(EXCLUDED.tecnico_id, partido_equipos.tecnico_id),
            formacion = COALESCE(EXCLUDED.formacion, partido_equipos.formacion),
            rating = COALESCE(EXCLUDED.rating, partido_equipos.rating),
            edad_promedio_titulares = COALESCE(EXCLUDED.edad_promedio_titulares, partido_equipos.edad_promedio_titulares),
            valor_mercado_titulares = COALESCE(EXCLUDED.valor_mercado_titulares, partido_equipos.valor_mercado_titulares),
            color = COALESCE(EXCLUDED.color, partido_equipos.color)
    """, sin_duplicados([e for f in todas for e in f["partido_equipos"]], clave=primeras_dos))

    # Si el partido tenía un equipo provisorio, su registro queda colgado: se borra
    insertar("""
        DELETE FROM partido_equipos pe
        USING (VALUES %s) AS n(partido_id, equipo_local_id, equipo_visitante_id)
        WHERE pe.partido_id = n.partido_id
          AND pe.equipo_id NOT IN (n.equipo_local_id, n.equipo_visitante_id)
    """, [(p[0], p[2], p[3]) for p in partidos])

    # Mismo orden que la tupla de extraer_filas
    columnas_stats = [
        "minutos_jugados", "rating", "goles", "asistencias", "xg", "xa", "tarjeta_amarilla", "tarjeta_roja", "tiros",
        *(c for c, _, _ in COLUMNAS_STATS), *(c for c, _, _ in COLUMNAS_ARQUERO), "fotmob",
    ]
    insertar(f"""
        INSERT INTO stats_jugador_partido (partido_id, jugador_id, equipo_id, {", ".join(columnas_stats)})
        VALUES %s
        ON CONFLICT (partido_id, jugador_id) DO UPDATE SET
            {", ".join(f"{c} = EXCLUDED.{c}" for c in columnas_stats)}
    """, sin_duplicados([s for f in todas for s in f["stats"]], clave=primeras_dos))

    # Las tablas que se deduplican con ultimo_gana=False se quedan con la
    # primera aparición, igual que si se insertaran una por una.
    insertar("""
        INSERT INTO alineaciones (partido_id, equipo_id, jugador_id, es_titular, dorsal, posicion,
                                  minuto_entrada, minuto_salida, edad, valor_mercado, es_capitan)
        VALUES %s
        ON CONFLICT (partido_id, jugador_id) DO UPDATE SET
            minuto_entrada = EXCLUDED.minuto_entrada,
            minuto_salida = EXCLUDED.minuto_salida,
            edad = COALESCE(EXCLUDED.edad, alineaciones.edad),
            valor_mercado = COALESCE(EXCLUDED.valor_mercado, alineaciones.valor_mercado),
            es_capitan = COALESCE(EXCLUDED.es_capitan, alineaciones.es_capitan)
    """, sin_duplicados(
        [a for f in todas for a in f["alineaciones"]],
        clave=lambda a: (a[0], a[2]),
        ultimo_gana=False,
    ))

    # Las bajas se rehacen en cada carga: la lista de FotMob cambia hasta el partido
    cur.execute(
        "DELETE FROM bajas WHERE partido_id = ANY(%s)",
        ([f["partido"]["partido_id"] for f in todas],),
    )

    insertar("""
        INSERT INTO bajas (partido_id, equipo_id, jugador_id, tipo, lesion_id, regreso_estimado) VALUES %s
        ON CONFLICT (partido_id, jugador_id) DO NOTHING
    """, sin_duplicados([b for f in todas for b in f["bajas"]], clave=lambda b: (b[0], b[2]), ultimo_gana=False))

    # Los eventos con ID sintético (negativo) se rehacen en cada carga: si
    # FotMob agrega o saca un evento, los números cambian y no deben duplicarse
    cur.execute(
        "DELETE FROM eventos WHERE evento_id < 0 AND partido_id = ANY(%s)",
        ([f["partido"]["partido_id"] for f in todas],),
    )

    insertar("""
        INSERT INTO eventos (evento_id, partido_id, equipo_id, jugador_id, minuto, tipo_evento, detalle, asistencia_jugador_id)
        VALUES %s
        ON CONFLICT (evento_id) DO UPDATE SET asistencia_jugador_id = EXCLUDED.asistencia_jugador_id
    """, sin_duplicados([e for f in todas for e in f["eventos"]], ultimo_gana=False))

    # Los tiros se actualizan (no DO NOTHING) para completar la situación de los ya cargados
    insertar("""
        INSERT INTO tiros (tiro_id, partido_id, equipo_id, jugador_id, minuto, x, y, xg, xgot, tipo_tiro, resultado, situacion)
        VALUES %s
        ON CONFLICT (tiro_id) DO UPDATE SET situacion = EXCLUDED.situacion
    """, sin_duplicados([t for f in todas for t in f["tiros"]], ultimo_gana=False))

    insertar("""
        INSERT INTO momentum (partido_id, minuto, valor) VALUES %s
        ON CONFLICT (partido_id, minuto) DO NOTHING
    """, sin_duplicados([m for f in todas for m in f["momentum"]], clave=primeras_dos, ultimo_gana=False))

    return {
        "cargados": [f["partido"]["partido_id"] for f in todas],
        "reemplazados": [r[0] for r in reemplazados],
    }


# ----------------------------------------------------------------------
# Posiciones
# ----------------------------------------------------------------------

# Nombres de liga que FotMob usa distinto en la tabla y en los partidos
ALIAS_LIGA = {
    "Primera B Nacional": "Primera Nacional",
    # Nombres viejos de FotMob: quedan con el prefijo que agrupa a cada competición en la web
    "Primera Apertura": "Liga Profesional Apertura",
    "Primera Clausura": "Liga Profesional Clausura",
    "Primera Torneo Inicial": "Liga Profesional Inicial",
    "Primera Torneo Final": "Liga Profesional Final",
    "Torneo De Transicion": "Primera Nacional",
    "Torneo De Transicion Promotion Group": "Primera Nacional Promotion Group",
    "Fase Primer Ascenso Zona A": "Primera Nacional Fase Primer Ascenso Zona A",
    "Fase Primer Ascenso Zona B": "Primera Nacional Fase Primer Ascenso Zona B",
    "Fase Segundo Ascenso Zona A": "Primera Nacional Fase Segundo Ascenso Zona A",
    "Fase Segundo Ascenso Zona B": "Primera Nacional Fase Segundo Ascenso Zona B",
}


def tablas_de_liga(league: dict[str, Any]) -> list[dict[str, Any]]:
    """Las tablas de la respuesta de /api/data/leagues: [{"leagueName", "table": {"all": [...]}}]."""
    tabla = (league.get("table") or [{}])[0] if isinstance(league.get("table"), list) else {}
    data = (tabla or {}).get("data") or {}

    if data.get("tables"):
        return data["tables"]

    if data.get("table"):
        return [{"leagueName": data.get("leagueName"), "table": data["table"]}]

    return []


def edicion_de_tabla(liga: str, tabla: str | None) -> tuple[str, str | None]:
    """
    (edición, zona) de una tabla, con el mismo criterio que los partidos:
    "Liga Profesional" + "Clausura Group A"        -> ("Liga Profesional Clausura", "Group A")
    "Primera B Nacional" + "Zona A"                -> ("Primera Nacional", "Zona A")
    "... & Torneo Federal A" + "Federal A Zona A"  -> ("Federal A Zona A", None)
    """
    liga = ALIAS_LIGA.get(liga, liga)
    tabla = re.sub(r"\s+", " ", tabla).strip() if tabla else None

    if not tabla:
        return liga, None

    etapa = re.fullmatch(r"(Apertura|Clausura)\s*(?:-\s*)?(.+)", tabla)
    if etapa:
        return normalizar_torneo(liga, etapa.group(1)), etapa.group(2)

    # Una zona suelta pertenece a la liga; cualquier otro nombre es su propia competición
    if re.fullmatch(r"(Zona|Group|Grupo)\s+\S+", tabla):
        return liga, tabla

    return ALIAS_LIGA.get(tabla, tabla), None


def filas_posiciones(league: dict[str, Any], incluir=lambda tabla: True) -> list[dict[str, Any]]:
    details = league.get("details") or {}
    liga = details.get("name") or "Desconocido"
    temporada = temporada_de(details.get("selectedSeason"))

    filas = []

    for tabla in tablas_de_liga(league):
        nombre_tabla = tabla.get("leagueName")
        if not incluir(nombre_tabla or ""):
            continue

        edicion, zona = edicion_de_tabla(liga, nombre_tabla)

        for equipo in (tabla.get("table") or {}).get("all", []) or []:
            if not equipo.get("id"):
                continue

            goles = str(equipo.get("scoresStr", "0-0")).split("-")

            filas.append({
                "edicion": (edicion, temporada),
                "equipo": (equipo["id"], equipo.get("name", "Desconocido"), equipo.get("shortName") or equipo.get("name")),
                "fila": (
                    zona,
                    equipo.get("idx"),
                    equipo.get("played", 0),
                    equipo.get("wins", 0),
                    equipo.get("draws", 0),
                    equipo.get("losses", 0),
                    int(goles[0]) if goles[0].isdigit() else 0,
                    int(goles[1]) if len(goles) > 1 and goles[1].isdigit() else 0,
                    equipo.get("goalConDiff", 0),
                    equipo.get("pts", 0),
                ),
            })

    return filas


def cargar_posiciones(conn, filas: list[dict[str, Any]]) -> dict[str, Any]:
    """Upsert de posiciones (una fila por equipo y edición)."""
    if not filas:
        return {"filas": 0, "ediciones": []}

    cur = conn.connection.cursor()

    # Las tablas solo se cuelgan de ediciones que ya tienen partidos. Antes creaban la
    # edición si no existía y, cuando el nombre de la tabla no coincidía con el de los
    # partidos ("2026 - Clausura", "Federal A - Promotion - Zona A", la tabla general de
    # una liga con zonas), quedaban ediciones sin partidos que el sitio mostraba vacías.
    # Al arrancar una temporada la edición nace con el primer partido cargado y la tabla
    # se engancha en la corrida siguiente.
    ediciones = execute_values(cur, """
        SELECT e.nombre_torneo, e.temporada, e.edicion_id
        FROM ediciones e
        JOIN (VALUES %s) AS b(nombre_torneo, temporada)
          ON b.nombre_torneo = e.nombre_torneo AND b.temporada = e.temporada
        WHERE EXISTS (SELECT 1 FROM partidos p WHERE p.edicion_id = e.edicion_id)
    """, sin_duplicados([f["edicion"] for f in filas], clave=primeras_dos), fetch=True)

    edicion_ids = {(torneo, temporada): ed_id for torneo, temporada, ed_id in ediciones}
    omitidas = sorted({f"{n} {t}" for n, t in (f["edicion"] for f in filas) if (n, t) not in edicion_ids})
    filas = [f for f in filas if f["edicion"] in edicion_ids]

    if not filas:
        return {"filas": 0, "ediciones": [], "omitidas": omitidas}

    execute_values(cur, """
        INSERT INTO equipos (equipo_id, nombre_fuente, nombre_corto) VALUES %s
        ON CONFLICT (equipo_id) DO NOTHING
    """, sin_duplicados([f["equipo"] for f in filas]))

    execute_values(cur, """
        INSERT INTO posiciones (
            edicion_id, equipo_id, zona, posicion, partidos_jugados,
            victorias, empates, derrotas, goles_favor, goles_contra, diferencia_gol, puntos
        ) VALUES %s
        ON CONFLICT (edicion_id, equipo_id) DO UPDATE SET
            zona = EXCLUDED.zona,
            posicion = EXCLUDED.posicion,
            partidos_jugados = EXCLUDED.partidos_jugados,
            victorias = EXCLUDED.victorias,
            empates = EXCLUDED.empates,
            derrotas = EXCLUDED.derrotas,
            goles_favor = EXCLUDED.goles_favor,
            goles_contra = EXCLUDED.goles_contra,
            diferencia_gol = EXCLUDED.diferencia_gol,
            puntos = EXCLUDED.puntos
    """, sin_duplicados(
        [(edicion_ids[f["edicion"]], f["equipo"][0], *f["fila"]) for f in filas],
        clave=primeras_dos,
    ), page_size=1000)

    return {
        "filas": len(filas),
        "ediciones": sorted({f"{n} {t}" for n, t in edicion_ids}),
        # Tablas sin partidos cargados en su edición (se reintentan en la próxima corrida)
        "omitidas": omitidas,
    }
