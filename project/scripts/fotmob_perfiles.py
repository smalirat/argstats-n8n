"""
ETL de perfiles de FotMob: páginas de jugador (playerData) y de equipo (teams).

Igual que fotmob_etl: extraer_* convierte un JSON en filas por tabla (no toca
la base) y cargar_* escribe todas las filas con un INSERT multi-fila por
tabla. Lo que no viene en el JSON (None) no pisa lo que ya estaba, y las
listas completas de un jugador o equipo (trayectoria, temporadas, títulos,
plantel) se borran y se vuelven a insertar.
"""

from datetime import datetime, timezone
from typing import Any

from psycopg2.extras import execute_values

from fotmob_etl import ciudad_y_provincia, entero, extraer_nombre, sin_duplicados


def fecha(valor) -> str | None:
    """'2028-12-31T00:00:00.000Z', {'utcTime': ...}, '1975-07-20' o un timestamp
    (FotMob manda algunas fechas de la trayectoria en milisegundos) -> '2028-12-31'."""
    if isinstance(valor, dict):
        valor = valor.get("utcTime")

    if isinstance(valor, (int, float)) or (isinstance(valor, str) and valor.isdigit() and len(valor) >= 9):
        segundos = float(valor) / (1000 if float(valor) > 1e11 else 1)
        return datetime.fromtimestamp(segundos, tz=timezone.utc).date().isoformat()

    return str(valor)[:10] if valor else None


def decimal(valor) -> float | None:
    try:
        return float(valor)
    except (TypeError, ValueError):
        return None


def info_jugador(data: dict[str, Any]) -> dict[str, Any]:
    """playerInformation: [{"title": "Height", "value": {"numberValue": 178, "key": ...}}, ...] por título."""
    return {
        item.get("title"): item.get("value") or {}
        for item in data.get("playerInformation") or []
        if isinstance(item, dict)
    }


# ----------------------------------------------------------------------
# Jugadores
# ----------------------------------------------------------------------

def extraer_jugador(data: dict[str, Any]) -> dict[str, Any] | None:
    j_id = entero(data.get("id"))

    if not j_id:
        return None

    info = info_jugador(data)
    equipo = data.get("primaryTeam") or {}
    valores = [v for v in (data.get("marketValues") or {}).get("values") or [] if v.get("date") and v.get("value") is not None]
    posicion = ((data.get("positionDescription") or {}).get("primaryPosition") or {}).get("key")

    filas = {
        "jugador": (
            j_id,
            extraer_nombre(data.get("name")),
            fecha(data.get("birthDate")),
            entero((info.get("Height") or {}).get("numberValue")),
            (info.get("Preferred foot") or {}).get("key"),
            fecha(data.get("contractEnd")),
            entero(equipo.get("teamId")),
            equipo.get("onLoan") if equipo else None,
            posicion,
            entero(valores[-1]["value"]) if valores else None,
        ),
        "valores": [
            (j_id, fecha(v["date"]), entero(v["value"]), v.get("currency"), entero(v.get("teamId")))
            for v in valores
        ],
        "trayectoria": [],
        "temporadas": [],
        "titulos": [],
    }

    for categoria, items in ((data.get("careerHistory") or {}).get("careerItems") or {}).items():
        for e in items.get("teamEntries") or []:
            filas["trayectoria"].append((
                j_id,
                len(filas["trayectoria"]) + 1,
                categoria,
                entero(e.get("teamId")),
                e.get("team"),
                fecha(e.get("startDate")),
                fecha(e.get("endDate")),
                (e.get("transferType") or {}).get("text"),
                e.get("active"),
                entero(e.get("appearances")),
                entero(e.get("goals")),
                entero(e.get("assists")),
            ))

        for temporada in items.get("seasonEntries") or []:
            for t in temporada.get("tournamentStats") or []:
                filas["temporadas"].append((
                    j_id,
                    len(filas["temporadas"]) + 1,
                    categoria,
                    t.get("seasonName") or temporada.get("seasonName"),
                    entero(temporada.get("teamId")),
                    temporada.get("team"),
                    entero(t.get("leagueId")),
                    t.get("leagueName"),
                    entero(t.get("tournamentId")),
                    t.get("isFriendly"),
                    entero(t.get("appearances")),
                    entero(t.get("goals")),
                    entero(t.get("assists")),
                    decimal((t.get("rating") or {}).get("rating")),
                ))

    trofeos = data.get("trophies") or {}

    for rol, clave in (("jugador", "playerTrophies"), ("tecnico", "coachTrophies")):
        for equipo_trofeos in trofeos.get(clave) or []:
            for torneo in equipo_trofeos.get("tournaments") or []:
                for resultado, temporadas in (("campeon", torneo.get("seasonsWon")), ("subcampeon", torneo.get("seasonsRunnerUp"))):
                    for temporada in temporadas or []:
                        filas["titulos"].append((
                            j_id,
                            len(filas["titulos"]) + 1,
                            rol,
                            entero(equipo_trofeos.get("teamId")),
                            equipo_trofeos.get("teamName"),
                            entero(torneo.get("leagueId")),
                            torneo.get("leagueName"),
                            temporada,
                            resultado,
                        ))

    return filas


def cargar_jugadores(conn, payloads: list[dict[str, Any]]) -> list[int]:
    todas = [f for f in (extraer_jugador(p) for p in payloads) if f]

    if not todas:
        return []

    cur = conn.connection.cursor()
    ids = [f["jugador"][0] for f in todas]
    ahora = datetime.now(timezone.utc).isoformat()

    execute_values(cur, """
        INSERT INTO jugadores (jugador_id, nombre_completo, fecha_nacimiento, altura_cm, pie, fin_contrato,
                               equipo_actual_id, a_prestamo, posicion_principal, valor_mercado, perfil_actualizado)
        VALUES %s
        ON CONFLICT (jugador_id) DO UPDATE SET
            fecha_nacimiento = COALESCE(EXCLUDED.fecha_nacimiento, jugadores.fecha_nacimiento),
            altura_cm = COALESCE(EXCLUDED.altura_cm, jugadores.altura_cm),
            pie = COALESCE(EXCLUDED.pie, jugadores.pie),
            fin_contrato = COALESCE(EXCLUDED.fin_contrato, jugadores.fin_contrato),
            equipo_actual_id = COALESCE(EXCLUDED.equipo_actual_id, jugadores.equipo_actual_id),
            a_prestamo = COALESCE(EXCLUDED.a_prestamo, jugadores.a_prestamo),
            posicion_principal = COALESCE(EXCLUDED.posicion_principal, jugadores.posicion_principal),
            valor_mercado = COALESCE(EXCLUDED.valor_mercado, jugadores.valor_mercado),
            perfil_actualizado = EXCLUDED.perfil_actualizado
    """, [(*j, ahora) for j in sin_duplicados([f["jugador"] for f in todas])], page_size=1000)

    for tabla in ("valores_mercado", "trayectorias", "jugador_temporadas", "titulos_jugador"):
        cur.execute(f"DELETE FROM {tabla} WHERE jugador_id = ANY(%s)", (ids,))

    filas = {
        "valores_mercado": ("""
            INSERT INTO valores_mercado (jugador_id, fecha, valor, moneda, equipo_id) VALUES %s
        """, "valores"),
        "trayectorias": ("""
            INSERT INTO trayectorias (jugador_id, orden, categoria, equipo_id, equipo_nombre, desde, hasta, tipo,
                                      actual, partidos, goles, asistencias) VALUES %s
        """, "trayectoria"),
        "jugador_temporadas": ("""
            INSERT INTO jugador_temporadas (jugador_id, orden, categoria, temporada, equipo_id, equipo_nombre, liga_id,
                                            liga_nombre, torneo_id, amistoso, partidos, goles, asistencias, rating) VALUES %s
        """, "temporadas"),
        "titulos_jugador": ("""
            INSERT INTO titulos_jugador (jugador_id, orden, rol, equipo_id, equipo_nombre, liga_id, liga_nombre,
                                         temporada, resultado) VALUES %s
        """, "titulos"),
    }

    for sql, clave in filas.values():
        lote = sin_duplicados([r for f in todas for r in f[clave]], clave=lambda r: r[:2])
        if lote:
            execute_values(cur, sql, lote, page_size=1000)

    return ids


# ----------------------------------------------------------------------
# Equipos
# ----------------------------------------------------------------------

def temporadas_texto(texto) -> list[str]:
    """'2022 Copa,2022 Liga,2020/2021' -> ['2022 Copa', '2022 Liga', '2020/2021']."""
    return [t.strip() for t in str(texto or "").split(",") if t.strip()]


def extraer_equipo(data: dict[str, Any]) -> dict[str, Any] | None:
    detalles = data.get("details") or {}
    e_id = entero(detalles.get("id"))

    if not e_id:
        return None

    overview = data.get("overview") or {}
    historia = data.get("history") or {}
    sede = (overview.get("venue") or {})
    widget = sede.get("widget") or {}
    datos_sede = {par[0]: par[1] for par in sede.get("statPairs") or [] if isinstance(par, list) and len(par) == 2}
    ubicacion = widget.get("location") or [None, None]

    filas = {
        "equipo": (e_id, detalles.get("name"), detalles.get("country")),
        "estadio": (
            widget["name"],
            *ciudad_y_provincia(widget.get("city")),
            entero(datos_sede.get("Capacity")),
            decimal(ubicacion[0]) if len(ubicacion) > 0 else None,
            decimal(ubicacion[1]) if len(ubicacion) > 1 else None,
            str(datos_sede["Surface"]).lower() if datos_sede.get("Surface") else None,
            entero(datos_sede.get("Opened")),
        ) if widget.get("name") else None,
        "tecnico_actual": None,
        "tecnicos": [],
        "jugadores": [],
        "plantel": [],
        "titulos": [],
        "tecnico_temporadas": [],
        "posiciones": [],
    }

    for grupo in (data.get("squad") or {}).get("squad") or []:
        rol = grupo.get("title")

        for m in grupo.get("members") or []:
            m_id = entero(m.get("id"))
            if not m_id:
                continue

            if rol == "coach":
                filas["tecnico_actual"] = m_id
                filas["tecnicos"].append((m_id, extraer_nombre(m.get("name")), m.get("cname") or None, m.get("ccode") or None))
                continue

            filas["jugadores"].append((
                m_id,
                extraer_nombre(m.get("name")),
                m.get("cname") or None,
                m.get("ccode") or None,
                fecha(m.get("dateOfBirth")),
                entero(m.get("height")),
                entero(m.get("transferValue")),
                e_id,
            ))
            filas["plantel"].append((e_id, m_id, rol, entero(m.get("shirtNumber"))))

    for trofeo in historia.get("trophyList") or []:
        liga_id = entero(trofeo.get("leagueId"))
        if liga_id is None:
            continue

        for resultado, clave in (("campeon", "seasonsWon"), ("subcampeon", "seasonsRunnerup")):
            for temporada in temporadas_texto(trofeo.get(clave)):
                filas["titulos"].append((e_id, liga_id, trofeo.get("name"), temporada, resultado))

    for c in historia.get("coachHistory") or overview.get("coachHistory") or []:
        c_id = entero(c.get("id"))
        if not c_id or not c.get("season") or not c.get("leagueName"):
            continue

        filas["tecnicos"].append((c_id, extraer_nombre(c.get("name")), None, None))
        filas["tecnico_temporadas"].append((
            e_id, c_id, c["season"], entero(c.get("leagueId")), c["leagueName"],
            entero(c.get("win")), entero(c.get("draw")), entero(c.get("loss")),
        ))

    for r in (historia.get("historicalTableData") or {}).get("ranks") or []:
        stage_id = entero(r.get("stageId"))
        if not stage_id:
            continue

        stats = r.get("stats") or {}
        filas["posiciones"].append((
            e_id, stage_id, entero(r.get("templateId")), r.get("tournamentName"), r.get("tableSeasonName"),
            r.get("seasonName"), entero(r.get("position")), entero(r.get("numberOfTeams")),
            entero(stats.get("points")), entero(stats.get("wins")), entero(stats.get("draws")), entero(stats.get("loss")),
        ))

    return filas


def cargar_equipos(conn, payloads: list[dict[str, Any]]) -> list[int]:
    todas = [f for f in (extraer_equipo(p) for p in payloads) if f]

    if not todas:
        return []

    cur = conn.connection.cursor()
    ids = [f["equipo"][0] for f in todas]
    ahora = datetime.now(timezone.utc).isoformat()

    def insertar(sql, filas):
        if filas:
            execute_values(cur, sql, filas, page_size=1000)

    # Los técnicos del historial solo traen el nombre: no pisan país ni nombre/apellido
    insertar("""
        INSERT INTO tecnicos (tecnico_id, nombre_completo, pais, pais_codigo) VALUES %s
        ON CONFLICT (tecnico_id) DO UPDATE SET
            pais = COALESCE(EXCLUDED.pais, tecnicos.pais),
            pais_codigo = COALESCE(EXCLUDED.pais_codigo, tecnicos.pais_codigo)
    """, sin_duplicados(
        sorted((t for f in todas for t in f["tecnicos"]), key=lambda t: t[2] is not None),  # los que traen país, al final (ganan)
    ))

    # El estadio del equipo: el mismo nombre que en los partidos se reusa (las ciudades vienen escritas distinto)
    estadio_ids = {}
    for f in todas:
        est = f["estadio"]
        if not est:
            continue

        nombre, ciudad, provincia, capacidad, lat, lon, superficie, inauguracion = est
        cur.execute("SELECT estadio_id FROM estadios WHERE nombre = %s ORDER BY estadio_id LIMIT 1", (nombre,))
        fila = cur.fetchone()

        if fila:
            cur.execute("""
                UPDATE estadios SET
                    provincia = COALESCE(provincia, %s), capacidad = COALESCE(capacidad, %s),
                    latitud = COALESCE(latitud, %s), longitud = COALESCE(longitud, %s),
                    superficie = COALESCE(superficie, %s), inauguracion = COALESCE(%s, inauguracion)
                WHERE estadio_id = %s
            """, (provincia, capacidad, lat, lon, superficie, inauguracion, fila[0]))
            estadio_ids[f["equipo"][0]] = fila[0]
        else:
            cur.execute("""
                INSERT INTO estadios (nombre, ciudad, provincia, capacidad, latitud, longitud, superficie, inauguracion)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (nombre, ciudad) DO UPDATE SET inauguracion = COALESCE(EXCLUDED.inauguracion, estadios.inauguracion)
                RETURNING estadio_id
            """, est)
            estadio_ids[f["equipo"][0]] = cur.fetchone()[0]

    insertar("""
        INSERT INTO equipos (equipo_id, nombre_fuente, nombre_corto, pais, estadio_id, tecnico_actual_id, perfil_actualizado)
        VALUES %s
        ON CONFLICT (equipo_id) DO UPDATE SET
            pais = COALESCE(EXCLUDED.pais, equipos.pais),
            estadio_id = COALESCE(EXCLUDED.estadio_id, equipos.estadio_id),
            tecnico_actual_id = EXCLUDED.tecnico_actual_id,
            perfil_actualizado = EXCLUDED.perfil_actualizado
    """, sin_duplicados([
        (f["equipo"][0], f["equipo"][1], f["equipo"][1], f["equipo"][2], estadio_ids.get(f["equipo"][0]), f["tecnico_actual"], ahora)
        for f in todas
    ]))

    # El equipo actual de un jugador lo define su propia página (cargar_jugadores); acá solo si no hay
    insertar("""
        INSERT INTO jugadores (jugador_id, nombre_completo, pais, pais_codigo, fecha_nacimiento, altura_cm, valor_mercado, equipo_actual_id)
        VALUES %s
        ON CONFLICT (jugador_id) DO UPDATE SET
            pais = COALESCE(jugadores.pais, EXCLUDED.pais),
            pais_codigo = COALESCE(jugadores.pais_codigo, EXCLUDED.pais_codigo),
            fecha_nacimiento = COALESCE(EXCLUDED.fecha_nacimiento, jugadores.fecha_nacimiento),
            altura_cm = COALESCE(EXCLUDED.altura_cm, jugadores.altura_cm),
            valor_mercado = COALESCE(jugadores.valor_mercado, EXCLUDED.valor_mercado),
            equipo_actual_id = COALESCE(jugadores.equipo_actual_id, EXCLUDED.equipo_actual_id)
    """, sin_duplicados([j for f in todas for j in f["jugadores"]]))

    for tabla in ("planteles", "titulos_equipo", "tecnico_temporadas", "historial_posiciones"):
        cur.execute(f"DELETE FROM {tabla} WHERE equipo_id = ANY(%s)", (ids,))

    insertar("INSERT INTO planteles (equipo_id, jugador_id, rol, dorsal) VALUES %s",
             sin_duplicados([p for f in todas for p in f["plantel"]], clave=lambda p: p[:2]))
    insertar("INSERT INTO titulos_equipo (equipo_id, liga_id, liga_nombre, temporada, resultado) VALUES %s",
             sin_duplicados([t for f in todas for t in f["titulos"]], clave=lambda t: (t[0], t[1], t[3], t[4])))
    insertar("""
        INSERT INTO tecnico_temporadas (equipo_id, tecnico_id, temporada, liga_id, liga_nombre, ganados, empatados, perdidos)
        VALUES %s
    """, sin_duplicados([t for f in todas for t in f["tecnico_temporadas"]], clave=lambda t: (t[0], t[1], t[2], t[4])))
    insertar("""
        INSERT INTO historial_posiciones (equipo_id, stage_id, liga_id, torneo, temporada, etapa, posicion, equipos,
                                          puntos, ganados, empatados, perdidos) VALUES %s
    """, sin_duplicados([p for f in todas for p in f["posiciones"]], clave=lambda p: p[:2]))

    return ids
