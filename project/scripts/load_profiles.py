import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from sqlalchemy import create_engine

import fotmob_perfiles


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DIRS = {
    "player": PROJECT_ROOT / ".runtime" / "players",
    "team": PROJECT_ROOT / ".runtime" / "teams",
}
LOADERS = {
    "player": fotmob_perfiles.cargar_jugadores,
    "team": fotmob_perfiles.cargar_equipos,
}

# ARGSTATS_DB_URL se lee de project/.env
load_dotenv(PROJECT_ROOT / ".env")


def log(message: str) -> None:
    # stdout queda reservado exclusivamente para JSON
    print(message, file=sys.stderr, flush=True)


def load_profiles(
    kind: str,
    ids: list[str],
    in_dir: Path,
) -> dict[str, Any]:

    db_url = os.getenv("ARGSTATS_DB_URL")

    if not db_url:
        raise RuntimeError(
            "ARGSTATS_DB_URL is not set (see .env.example)."
        )

    # Sin IDs se cargan todos los JSON de la carpeta
    paths = (
        [in_dir / f"{kind}_{item_id}.json" for item_id in ids]
        if ids else sorted(in_dir.glob(f"{kind}_*.json"))
    )

    payloads = {}
    failed = []

    for path in paths:
        item_id = path.stem.removeprefix(f"{kind}_")

        try:
            payloads[item_id] = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            failed.append({"id": item_id, "stage": "read", "error": str(exc)})

    synced = []
    engine = create_engine(db_url)
    cargar = LOADERS[kind]

    try:
        try:
            with engine.begin() as conn:
                synced = cargar(conn, list(payloads.values()))

            log(f"Loaded {len(synced)} {kind}s in one transaction.")

        # Si algo falla, se reintenta de a uno para aislar el que rompe
        except Exception as exc:
            log(f"Bulk load failed ({exc}). Retrying one by one.")

            for item_id, payload in payloads.items():
                try:
                    with engine.begin() as conn:
                        synced += cargar(conn, [payload])

                except Exception as item_exc:
                    log(f"{kind.capitalize()} {item_id} load failed: {item_exc}")
                    failed.append({"id": item_id, "stage": "insert", "error": str(item_exc)})

    finally:
        engine.dispose()

    return {
        "kind": kind,
        "requested": len(paths),
        "synced": synced,
        "failed": failed,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Load downloaded FotMob player or team pages into PostgreSQL."
    )

    parser.add_argument(
        "--kind",
        choices=sorted(LOADERS),
        required=True,
    )

    parser.add_argument(
        "--ids",
        default="",
        help="Comma-separated FotMob IDs. Empty: every JSON in the folder.",
    )

    parser.add_argument(
        "--in-dir",
        default=None,
        help="Default: .runtime/players or .runtime/teams.",
    )

    return parser


def main() -> None:
    args = build_parser().parse_args()

    ids = [value.strip() for value in args.ids.split(",") if value.strip()]

    try:
        result = load_profiles(
            args.kind,
            ids,
            Path(args.in_dir) if args.in_dir else DEFAULT_DIRS[args.kind],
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
