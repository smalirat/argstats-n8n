import argparse
import asyncio
import json
import os
import random
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import nodriver as uc


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROFILE = PROJECT_ROOT / ".runtime" / "chrome_profile"
DEFAULT_MATCHES_DIR = PROJECT_ROOT / ".runtime" / "matches"
DEFAULT_LEAGUES_DIR = PROJECT_ROOT / ".runtime" / "leagues"
DEFAULT_PLAYERS_DIR = PROJECT_ROOT / ".runtime" / "players"
DEFAULT_TEAMS_DIR = PROJECT_ROOT / ".runtime" / "teams"

# Desde 2026-11-30 la API (/api/data/...) responde 401 a los pedidos directos. Se piden las
# páginas del sitio, que traen los mismos datos en __NEXT_DATA__ (ver extraer_*).
FOTMOB_LEAGUE_URL = (
    "https://www.fotmob.com/leagues/{league_id}/overview/x"
    "?season={season}"
)

# Con season "auto" se pide la página sin temporada: FotMob muestra la actual
FOTMOB_LEAGUE_URL_ACTUAL = "https://www.fotmob.com/leagues/{league_id}/overview/x"
TEMPORADA_AUTO = "auto"

FOTMOB_MATCH_URL = "https://www.fotmob.com/match/{match_id}"

# Perfiles: jugador y equipo
FOTMOB_PROFILE_URLS = {
    "player": "https://www.fotmob.com/players/{id}/x",
    "team": "https://www.fotmob.com/teams/{id}/overview/x",
}

SIN_DATOS = {"error": True, "message": "Data not found"}


def extraer_liga(props: dict[str, Any], _id=None) -> dict[str, Any]:
    return {k: v for k, v in props.items() if k != "appFallback"}


def extraer_partido(props: dict[str, Any], _id=None) -> dict[str, Any]:
    if not props.get("general"):
        return SIN_DATOS
    return {k: v for k, v in props.items() if k not in ("ssr", "appFallback")}


EXTRAER_PERFIL = {
    "player": lambda props, _id=None: props.get("data") or SIN_DATOS,
    "team": lambda props, item_id: (props.get("fallback") or {}).get(f"team-{item_id}") or SIN_DATOS,
}


def log(message: str) -> None:
    # stdout queda reservado exclusivamente para JSON
    print(message, file=sys.stderr, flush=True)


async def read_json_page(page, extraer=None, item_id=None) -> dict[str, Any]:
    await asyncio.sleep(1)

    if extraer is not None:
        # Algunas páginas redirigen (agregan idioma y nombre): esperar a que estén los datos
        # En páginas grandes el script se puede leer mientras todavía llega (JSON
        # cortado): se vuelve a leer hasta que esté completo
        next_data, datos, error = "", None, None
        for _ in range(40):
            next_data = await page.evaluate(
                "(document.getElementById('__NEXT_DATA__') || {}).textContent || ''"
            )
            if next_data:
                try:
                    datos = json.loads(next_data)
                    break
                except json.JSONDecodeError as exc:
                    error = exc
            await asyncio.sleep(0.5)
        if datos is not None:
            props = datos.get("props", {}).get("pageProps", {})
            return extraer(props, item_id)
        if error is not None:
            raise RuntimeError(f"FotMob devolvió la página incompleta: {error}")

    raw_text = await page.evaluate("document.body.innerText")

    if not raw_text:
        raise RuntimeError("FotMob returned an empty response.")

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            "FotMob did not return valid JSON."
        ) from exc

    if isinstance(data, dict):
        if data.get("code") == "TURNSTILE_REQUIRED":
            raise RuntimeError(
                "FotMob requested interactive verification."
            )

        if "Verification" in str(data):
            raise RuntimeError(
                "FotMob returned a verification response."
            )

    return data


def normalize_fixture(match: dict[str, Any]) -> dict[str, Any]:
    status = match.get("status") or {}
    home = match.get("home") or {}
    away = match.get("away") or {}

    return {
        "matchId": match.get("id"),
        "utcTime": status.get("utcTime"),
        "finished": status.get("finished", False),
        "started": status.get("started", False),
        "cancelled": status.get("cancelled", False),

        "home": {
            "id": home.get("id"),
            "name": home.get("name"),
            "score": home.get("score"),
        },

        "away": {
            "id": away.get("id"),
            "name": away.get("name"),
            "score": away.get("score"),
        },

        "round": match.get("round"),

        "pageUrl": (
            match.get("pageUrl")
            or match.get("pageURL")
        ),
    }


async def start_browser(
    profile_path: Path,
    headless: bool,
):
    profile_path.mkdir(parents=True, exist_ok=True)

    return await uc.start(
        user_data_dir=str(profile_path),
        headless=headless,
        sandbox=False,
        # En el servidor (Linux ARM, sin Chrome oficial) se indica el Chromium a usar
        browser_executable_path=os.getenv("ARGSTATS_CHROME") or None,
        browser_args=[
            "--disable-gpu",
            "--no-first-run",
        ],
    )


def parse_leagues(value: str) -> list[tuple[str, str]]:
    """'112:2026,8965:2026' -> [('112', '2026'), ('8965', '2026')]"""
    leagues = []

    for part in value.split(","):
        part = part.strip()
        if not part:
            continue

        league_id, _, season = part.partition(":")

        if not league_id or not season:
            raise RuntimeError(
                f"Invalid league '{part}', expected id:season."
            )

        leagues.append((league_id.strip(), season.strip()))

    if not leagues:
        raise RuntimeError("No leagues supplied.")

    return leagues


def league_file(leagues_dir: Path, league_id: str, season: str) -> Path:
    """Archivo de la respuesta de una liga. Sin "/": "2013/2014 - Inicial" -> "2013-2014_Inicial"."""
    return leagues_dir / f"league_{league_id}_{season.replace(' - ', '_').replace('/', '-')}.json"


def temporadas_auto(leagues_dir: Path, league_id: str) -> list[str]:
    """Temporadas que resolvió la última corrida con season "auto" (las escribe fetch_fixtures)."""
    path = leagues_dir / f"league_{league_id}_{TEMPORADA_AUTO}.json"
    if not path.exists():
        raise RuntimeError(f"{path} no existe: correr antes fixtures con season auto.")
    return json.loads(path.read_text(encoding="utf-8"))["seasons"]


def hay_terminados(data: dict[str, Any]) -> bool:
    partidos = (data.get("fixtures") or {}).get("allMatches") or []
    return any(isinstance(m, dict) and (m.get("status") or {}).get("finished") for m in partidos)


def tables_by_team(data: dict[str, Any]) -> dict[str, list[str]]:
    """Nombre de las tablas en las que aparece cada equipo (para separar categorías)."""
    raw = (data.get("table") or [{}])[0] if isinstance(data.get("table"), list) else {}
    table_data = (raw or {}).get("data") or {}

    tables = table_data.get("tables") or (
        [{"leagueName": table_data.get("leagueName"), "table": table_data["table"]}]
        if table_data.get("table") else []
    )

    teams: dict[str, list[str]] = {}

    for table in tables:
        for row in (table.get("table") or {}).get("all", []) or []:
            teams.setdefault(str(row.get("id")), []).append(table.get("leagueName") or "")

    return teams


async def fetch_fixtures(
    leagues: list[tuple[str, str]],
    profile_path: Path,
    headless: bool,
    delay: float,
    leagues_dir: Path,
) -> dict[str, Any]:

    leagues_dir.mkdir(parents=True, exist_ok=True)

    browser = None
    summary = []
    all_matches = []

    try:
        # Un solo navegador para todas las ligas
        browser = await start_browser(
            profile_path,
            headless,
        )

        async def pedir(league_id: str, season: str | None) -> dict[str, Any]:
            # Las temporadas viejas llevan barra y etapa ("2013/2014 - Inicial")
            url = (FOTMOB_LEAGUE_URL_ACTUAL.format(league_id=league_id) if season is None
                   else FOTMOB_LEAGUE_URL.format(league_id=league_id, season=quote(season)))
            page = await browser.get(url)
            return await read_json_page(page, extraer_liga)

        pedidos = []

        for index, (league_id, season) in enumerate(leagues):
            if index and delay > 0:
                await asyncio.sleep(random.uniform(delay, delay * 2))

            log(
                f"Fetching FotMob league={league_id}, "
                f"season={season}"
            )

            if season.lower() != TEMPORADA_AUTO:
                pedidos.append((league_id, season, await pedir(league_id, season)))
                continue

            # Temporada actual según FotMob ("2027 - Apertura", "2027"...). Si todavía no
            # tiene partidos terminados (recién publicada), también la anterior: así no se
            # pierden las últimas fechas cuando FotMob cambia de temporada antes de tiempo.
            data = await read_json_page(await browser.get(FOTMOB_LEAGUE_URL_ACTUAL.format(league_id=league_id)), extraer_liga)
            actual = (data.get("details") or {}).get("selectedSeason")
            if not actual:
                raise RuntimeError(f"FotMob no indica la temporada actual de la liga {league_id}.")
            resueltas = [(actual, data)]

            disponibles = [x for x in (data.get("allAvailableSeasons") or []) if isinstance(x, str)]
            if not hay_terminados(data) and actual in disponibles and disponibles.index(actual) + 1 < len(disponibles):
                anterior = disponibles[disponibles.index(actual) + 1]
                log(f"La temporada {actual} no tiene partidos terminados: también {anterior}.")
                await asyncio.sleep(random.uniform(delay, delay * 2) if delay > 0 else 0)
                resueltas.append((anterior, await pedir(league_id, anterior)))

            log(f"Temporada actual de la liga {league_id}: {actual}.")
            save_json(leagues_dir / f"league_{league_id}_{TEMPORADA_AUTO}.json",
                      {"seasons": [t for t, _ in resueltas]})
            pedidos += [(league_id, t, d) for t, d in resueltas]

        for league_id, season, data in pedidos:
            matches = (
                data.get("fixtures", {}).get("allMatches", [])
                or data.get("leagueOverviewMatches", [])
            )

            if not isinstance(matches, list):
                raise RuntimeError(
                    f"FotMob response for league {league_id} "
                    "does not contain matches."
                )

            details = data.get("details") or {}

            # Se guarda la respuesta para cargar las posiciones sin volver a pedirla
            # El nombre del archivo no puede llevar "/": "2013/2014 - Inicial" -> "2013-2014_Inicial"
            save_json(league_file(leagues_dir, league_id, season), data)

            teams = tables_by_team(data)

            normalized = []

            for match in matches:
                if not isinstance(match, dict) or not match.get("id"):
                    continue

                fixture = normalize_fixture(match)
                home_id = str(fixture["home"]["id"])
                away_id = str(fixture["away"]["id"])

                normalized.append({
                    **fixture,
                    "leagueId": int(league_id),
                    "season": season,
                    "tables": sorted(
                        set(teams.get(home_id, []) + teams.get(away_id, []))
                    ),
                })

            log(f"Received {len(normalized)} matches.")

            summary.append({
                "id": int(league_id),
                "name": details.get("name"),
                "season": season,
                "count": len(normalized),
            })

            all_matches += normalized

        return {
            "source": "fotmob",
            "leagues": summary,
            "count": len(all_matches),
            "matches": all_matches,
        }

    finally:
        if browser is not None:
            log("Closing browser.")
            browser.stop()
            await asyncio.sleep(1)


def is_finished_file(path: Path) -> bool:
    # Un JSON ya bajado de un partido terminado no cambia: no hace falta
    # volver a pedírselo a FotMob
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return False

    status = (data.get("header") or {}).get("status") or {}

    return status.get("finished") is True


def save_json(path: Path, data: dict[str, Any]) -> None:
    # Se escribe a un temporal y se renombra para no dejar archivos a medias
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def is_recent_file(path: Path, max_age_days: float) -> bool:
    # Un perfil cambia poco: si se bajó hace menos de max_age_days no se pide de nuevo
    try:
        return (time.time() - path.stat().st_mtime) < max_age_days * 86400
    except OSError:
        return False


async def download_matches(
    match_ids: list[str],
    matches_dir: Path,
    profile_path: Path,
    headless: bool,
    delay: float,
    force: bool,
) -> dict[str, Any]:

    return await download_items(
        ids=match_ids,
        url_for=lambda match_id: FOTMOB_MATCH_URL.format(match_id=match_id),
        extraer=extraer_partido,
        path_for=lambda match_id: matches_dir / f"match_{match_id}.json",
        is_cached=lambda path: not force and is_finished_file(path),
        label="match",
        profile_path=profile_path,
        headless=headless,
        delay=delay,
    )


async def download_profiles(
    kind: str,
    ids: list[str],
    out_dir: Path,
    profile_path: Path,
    headless: bool,
    delay: float,
    max_age_days: float,
    force: bool,
) -> dict[str, Any]:

    return await download_items(
        ids=ids,
        url_for=lambda item_id: FOTMOB_PROFILE_URLS[kind].format(id=item_id),
        extraer=EXTRAER_PERFIL[kind],
        path_for=lambda item_id: out_dir / f"{kind}_{item_id}.json",
        is_cached=lambda path: not force and is_recent_file(path, max_age_days),
        label=kind,
        profile_path=profile_path,
        headless=headless,
        delay=delay,
    )


async def download_items(
    ids: list[str],
    url_for,
    path_for,
    is_cached,
    label: str,
    profile_path: Path,
    headless: bool,
    delay: float,
    extraer=None,
) -> dict[str, Any]:

    cached = []
    pending = []

    for item_id in ids:
        path = path_for(item_id)
        path.parent.mkdir(parents=True, exist_ok=True)

        if is_cached(path):
            cached.append(item_id)
        else:
            pending.append(item_id)

    log(
        f"{len(cached)} {label}s already downloaded, "
        f"{len(pending)} to fetch."
    )

    downloaded = []
    failed = []
    browser = None

    try:
        if pending:
            # Un solo navegador para todo el run
            browser = await start_browser(
                profile_path,
                headless,
            )

        for index, item_id in enumerate(pending):
            log(
                f"[{index + 1}/{len(pending)}] "
                f"Fetching {label} {item_id}"
            )

            try:
                page = await browser.get(url_for(item_id))

                data = await read_json_page(page, extraer, item_id)

                save_json(path_for(item_id), data)

                downloaded.append(item_id)

            except Exception as exc:
                log(
                    f"{label.capitalize()} {item_id} failed: {exc}"
                )

                failed.append({
                    # Para los partidos la clave sigue siendo matchId (la leen los workflows)
                    ("matchId" if label == "match" else "id"): item_id,
                    "stage": "download",
                    "error": str(exc),
                })

                # Si FotMob pide verificación, seguir solo empeora las cosas
                if "verification" in str(exc).lower():
                    log("Stopping: FotMob requested verification.")
                    break

            if (
                delay > 0
                and index < len(pending) - 1
            ):
                # Pausa con variación para no pedir a ritmo fijo
                await asyncio.sleep(
                    random.uniform(delay, delay * 2)
                )

    finally:
        if browser is not None:
            log("Closing browser.")
            browser.stop()
            await asyncio.sleep(1)

    return {
        "source": "fotmob",
        "requested": len(ids),
        "downloaded": downloaded,
        "cached": cached,
        "failed": failed,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="FotMob helper for n8n."
    )

    subparsers = parser.add_subparsers(
        dest="command",
        required=True,
    )

    # -------------------------
    # fixtures
    # -------------------------

    fixtures_parser = subparsers.add_parser(
        "fixtures",
        help="Retrieve season fixtures.",
    )

    fixtures_parser.add_argument(
        "--leagues",
        required=True,
        help="Comma-separated id:season pairs, e.g. 112:2026,8965:auto (auto: the current season on FotMob).",
    )

    fixtures_parser.add_argument(
        "--delay",
        type=float,
        default=3.0,
        help="Minimum delay between leagues (actual: delay to 2x delay).",
    )

    fixtures_parser.add_argument(
        "--leagues-dir",
        default=str(DEFAULT_LEAGUES_DIR),
    )

    fixtures_parser.add_argument(
        "--profile",
        default=str(DEFAULT_PROFILE),
    )

    fixtures_parser.add_argument(
        "--headless",
        action="store_true",
    )

    # -------------------------
    # download
    # -------------------------

    download_parser = subparsers.add_parser(
        "download",
        help="Download match details as JSON files.",
    )

    download_parser.add_argument(
        "--match-ids",
        default="",
        help="Comma-separated FotMob match IDs (may be empty).",
    )

    download_parser.add_argument(
        "--matches-dir",
        default=str(DEFAULT_MATCHES_DIR),
    )

    download_parser.add_argument(
        "--profile",
        default=str(DEFAULT_PROFILE),
    )

    download_parser.add_argument(
        "--headless",
        action="store_true",
    )

    download_parser.add_argument(
        "--delay",
        type=float,
        default=2.0,
        help="Minimum delay between requests (actual: delay to 2x delay).",
    )

    download_parser.add_argument(
        "--force",
        action="store_true",
        help="Download again even if the finished match is already saved.",
    )

    # -------------------------
    # profiles
    # -------------------------

    profiles_parser = subparsers.add_parser(
        "profiles",
        help="Download player or team pages as JSON files.",
    )

    profiles_parser.add_argument(
        "--kind",
        choices=sorted(FOTMOB_PROFILE_URLS),
        required=True,
    )

    profiles_parser.add_argument(
        "--ids",
        default="",
        help="Comma-separated FotMob player or team IDs (may be empty).",
    )

    profiles_parser.add_argument(
        "--out-dir",
        default=None,
        help="Default: .runtime/players or .runtime/teams.",
    )

    profiles_parser.add_argument(
        "--max-age-days",
        type=float,
        default=30.0,
        help="Skip pages downloaded less than this many days ago.",
    )

    profiles_parser.add_argument(
        "--profile",
        default=str(DEFAULT_PROFILE),
    )

    profiles_parser.add_argument(
        "--headless",
        action="store_true",
    )

    profiles_parser.add_argument(
        "--delay",
        type=float,
        default=2.0,
        help="Minimum delay between requests (actual: delay to 2x delay).",
    )

    profiles_parser.add_argument(
        "--force",
        action="store_true",
        help="Download again even if the page is recent.",
    )

    return parser


async def run(
    args: argparse.Namespace,
) -> dict[str, Any]:

    if args.command == "fixtures":
        return await fetch_fixtures(
            leagues=parse_leagues(args.leagues),
            profile_path=Path(args.profile),
            headless=args.headless,
            delay=args.delay,
            leagues_dir=Path(args.leagues_dir),
        )

    if args.command == "download":

        match_ids = [
            value.strip()
            for value in args.match_ids.split(",")
            if value.strip()
        ]

        return await download_matches(
            match_ids=match_ids,
            matches_dir=Path(args.matches_dir),
            profile_path=Path(args.profile),
            headless=args.headless,
            delay=args.delay,
            force=args.force,
        )

    if args.command == "profiles":
        default_dir = DEFAULT_PLAYERS_DIR if args.kind == "player" else DEFAULT_TEAMS_DIR

        return await download_profiles(
            kind=args.kind,
            ids=[value.strip() for value in args.ids.split(",") if value.strip()],
            out_dir=Path(args.out_dir) if args.out_dir else default_dir,
            profile_path=Path(args.profile),
            headless=args.headless,
            delay=args.delay,
            max_age_days=args.max_age_days,
            force=args.force,
        )

    raise RuntimeError(
        f"Unknown command: {args.command}"
    )


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    try:
        result = uc.loop().run_until_complete(
            run(args)
        )

    except Exception as exc:
        log(f"ERROR: {exc}")
        sys.exit(1)

    print(
        json.dumps(
            result,
            ensure_ascii=True,
            separators=(",", ":"),
        )
    )


if __name__ == "__main__":
    main()
