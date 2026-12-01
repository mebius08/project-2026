"""Validate or import a historical Dota 2 match catalog from SQLite to PostgreSQL."""

import argparse
from collections.abc import Sequence
from pathlib import Path
import sqlite3
import sys

import psycopg

from app.storage import postgres
from app.storage.repositories import SQLiteRepository


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--sqlite-path", type=Path, required=True, help="Existing SQLite catalog file."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write matches in one PostgreSQL transaction.",
    )
    args = parser.parse_args(argv)
    try:
        matches = SQLiteRepository.read_historical_matches(args.sqlite_path)
        postgres.validate_matches(matches)
        if not args.apply:
            print(
                f"DRY RUN: {len(matches)} historical matches; {len(postgres.COLUMNS)} compatible fields."
            )
            print("PostgreSQL was not contacted. Use --apply to import.")
        else:
            inserted = postgres.apply_matches(matches)
            print(
                f"APPLY: source={len(matches)}, inserted={inserted}, skipped={len(matches) - inserted}."
            )
        return 0
    except (OSError, sqlite3.Error, psycopg.Error, ValueError) as exc:
        print(f"Import failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
