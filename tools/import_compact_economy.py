"""Prepare and write replay economy rows on the batch connection."""

from collections.abc import Sequence
from pathlib import Path

from psycopg import sql



ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "tools/replay_probe/output"
SOURCE = "replay_clarity"
SCHEMA_PATH = ROOT / "app/storage/postgres_economy_schema.sql"
METRICS = ("net_worth", "current_gold", "total_xp")
COLUMNS = (
    "source",
    "source_match_id",
    "actual_game_time_seconds",
    "replay_tick",
    "replay_sha256",
    *(f"{side}_{metric}" for side in ("radiant", "dire") for metric in METRICS),
)
TABLE = sql.Identifier("historical_match_economy_snapshots")


def build_snapshots(trajectory) -> list[dict]:
    rows = []
    keys, times = set(), set()
    expected_id = trajectory["match_id"]
    previous_time = -1.0
    for snapshot in trajectory["snapshots"]:
        actual_time = snapshot["source_game_time_seconds"]
        if actual_time < 0 or actual_time <= previous_time:
            raise ValueError(
                f"Actual callback times must strictly increase: {expected_id}."
            )
        previous_time = actual_time
        row = dict(
            source=SOURCE,
            source_match_id=str(expected_id),
            actual_game_time_seconds=actual_time,
            replay_tick=snapshot["replay_tick"],
            replay_sha256=trajectory["replay_sha256"],
        )
        teams = {team["team"]: team for team in snapshot["teams"]}
        for side in ("radiant", "dire"):
            for metric in METRICS:
                row[f"{side}_{metric}"] = teams[side.upper()][metric]
        for name in ("replay_tick", *COLUMNS[5:]):
            if row[name] > 2**63 - 1:
                raise ValueError(f"{name} exceeds PostgreSQL BIGINT.")
        key = (row["source"], row["source_match_id"], row["replay_tick"])
        time_key = (row["source"], row["source_match_id"], actual_time)
        if key in keys or time_key in times:
            raise ValueError("Duplicate economic snapshot tick or actual time.")
        keys.add(key)
        times.add(time_key)
        rows.append(row)
    return rows


def apply_snapshots(rows: Sequence[dict], *, connection) -> int:
    """A supplied connection owns the transaction and requires existing tables."""
    if not rows:
        return 0
    column_sql = sql.SQL(", ").join(sql.Identifier(name) for name in COLUMNS)
    insert = sql.SQL(
        "INSERT INTO {} ({}) VALUES ({}) "
        "ON CONFLICT (source, source_match_id, replay_tick) DO NOTHING"
    ).format(TABLE, column_sql, sql.SQL(", ").join(sql.Placeholder() for _ in COLUMNS))
    identities = sorted({row["source_match_id"] for row in rows})
    select = sql.SQL(
        "SELECT {} FROM {} WHERE source = %s AND source_match_id IN ({})"
    ).format(
        column_sql, TABLE, sql.SQL(", ").join(sql.Placeholder() for _ in identities)
    )
    parameters = [tuple(row[name] for name in COLUMNS) for row in rows]
    with connection.cursor() as cursor:
        cursor.executemany(insert, parameters)
        inserted = cursor.rowcount
        cursor.execute(select, (SOURCE, *identities))
        if set(cursor.fetchall()) != set(parameters):
            raise ValueError(
                "Existing economy snapshots conflict with the canonical compact data."
            )
    return inserted
