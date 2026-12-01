"""PostgreSQL storage for historical match records and telemetry reads."""

from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from dataclasses import fields
from enum import Enum
import os
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from app.history.domain import HistoricalMatch
from app.tournaments import CompetitiveStage, TournamentRound


COLUMNS = tuple(field.name for field in fields(HistoricalMatch))
CONNECTION_ENV = {
    "host": "POSTGRES_HOST",
    "port": "POSTGRES_PORT",
    "dbname": "POSTGRES_DB",
    "user": "POSTGRES_USER",
    "password": "POSTGRES_PASSWORD",
}


def postgres_connection_options_from_env() -> dict[str, str]:
    missing = [name for name in CONNECTION_ENV.values() if not os.environ.get(name)]
    if missing:
        raise ValueError("Missing PostgreSQL settings: " + ", ".join(missing))
    return {key: os.environ[name] for key, name in CONNECTION_ENV.items()}


def validate_matches(matches: Sequence[HistoricalMatch]) -> None:
    ids, identities = set(), set()
    for match in matches:
        identity = (match.source, match.source_match_id)
        if match.id in ids or identity in identities:
            raise ValueError("Duplicate match id or source identity in historical match batch.")
        ids.add(match.id)
        identities.add(identity)
        if match.winner_side not in (None, "team_a", "team_b"):
            raise ValueError("Incompatible HistoricalMatch field: winner_side.")
        for name in ("started_at", "ended_at", "ingested_at"):
            value = getattr(match, name)
            if value is not None and value.utcoffset() is None:
                raise ValueError(f"HistoricalMatch field {name} needs a timezone.")
        if match.best_of is not None and not -(2**31) <= match.best_of < 2**31:
            raise ValueError(
                "HistoricalMatch field best_of exceeds PostgreSQL INTEGER."
            )
        if any(
            isinstance(getattr(match, name), str) and "\x00" in getattr(match, name)
            for name in COLUMNS
        ):
            raise ValueError(
                "HistoricalMatch text contains a PostgreSQL-incompatible NUL."
            )


def apply_matches(matches: Sequence[HistoricalMatch], *, connection=None) -> int:
    """Use the caller's transaction when a connection is supplied."""
    if not matches:
        return 0
    query = sql.SQL(
        "INSERT INTO historical_matches ({}) VALUES ({}) "
        "ON CONFLICT (source, source_match_id) DO NOTHING"
    ).format(
        sql.SQL(", ").join(sql.Identifier(name) for name in COLUMNS),
        sql.SQL(", ").join(sql.Placeholder() for _ in COLUMNS),
    )
    rows = [
        tuple(
            value.value if isinstance(value, Enum) else value
            for value in (getattr(match, name) for name in COLUMNS)
        )
        for match in matches
    ]
    context = nullcontext(connection) if connection is not None else psycopg.connect(
        **postgres_connection_options_from_env(), connect_timeout=5
    )
    with context as connection:
        with connection.cursor() as cursor:
            cursor.executemany(query, rows)
            inserted = cursor.rowcount
    return inserted


def _match_from_row(row: Mapping[str, Any]) -> HistoricalMatch:
    values = dict(row)
    values["competitive_stage"] = CompetitiveStage(values["competitive_stage"])
    values["normalized_round"] = TournamentRound(values["normalized_round"])
    return HistoricalMatch(**values)


class PostgresMatchRepository:
    def __init__(self, connection_options: Mapping[str, str]) -> None:
        self._connection_options = dict(connection_options)
        schema = (
            Path(__file__).with_name("postgres_schema.sql").read_text(encoding="utf-8")
        )
        with self._connect() as connection:
            connection.execute(schema)

    @classmethod
    def from_env(cls) -> "PostgresMatchRepository":
        return cls(postgres_connection_options_from_env())

    def _connect(self) -> psycopg.Connection[dict[str, Any]]:
        return psycopg.connect(
            **self._connection_options, connect_timeout=5, row_factory=dict_row
        )

    def list_historical_matches(self) -> list[HistoricalMatch]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM historical_matches "
                "ORDER BY started_at, source, source_match_id"
            ).fetchall()
        return [_match_from_row(row) for row in rows]

    def get_historical_match_by_source(
        self, source: str, source_match_id: str
    ) -> HistoricalMatch | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM historical_matches "
                "WHERE source = %s AND source_match_id = %s",
                (source, source_match_id),
            ).fetchone()
        if row is None:
            return None
        return _match_from_row(row)

    def list_historical_match_economy(
        self, source: str, source_match_id: str
    ) -> list[dict[str, int | float]]:
        with self._connect() as connection:
            return connection.execute(
                "SELECT actual_game_time_seconds, replay_tick, "
                "radiant_net_worth, dire_net_worth, "
                "radiant_current_gold, dire_current_gold, "
                "radiant_total_xp, dire_total_xp "
                "FROM historical_match_economy_snapshots "
                "WHERE source = %s AND source_match_id = %s "
                "ORDER BY actual_game_time_seconds, replay_tick",
                (source, source_match_id),
            ).fetchall()

    def list_historical_match_pov(
        self, source: str, source_match_id: str
    ) -> list[dict[str, int | float | str | None]]:
        with self._connect() as connection:
            return connection.execute(
                "SELECT actual_game_time_seconds, replay_tick, pov_team, "
                "visible_enemy_count, visible_enemy_with_position_count, "
                "hidden_enemy_count, own_team_spread, nearest_visible_enemy_distance, "
                "own_team_spread_status, nearest_visible_enemy_status "
                "FROM historical_match_pov_snapshots "
                "WHERE source = %s AND source_match_id = %s "
                "ORDER BY actual_game_time_seconds, replay_tick, pov_team",
                (source, source_match_id),
            ).fetchall()
