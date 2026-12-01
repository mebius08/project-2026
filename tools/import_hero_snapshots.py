"""Prepare/store GLOBAL hero and inventory rows. Missing items are unexported."""

from collections import Counter
from dataclasses import dataclass
from decimal import Decimal

from psycopg import sql

from app.replay_trajectory import PLAYER_FIELDS
from tools.import_compact_economy import ROOT, SOURCE


SCHEMA = ROOT / "app/storage/postgres_heroes_schema.sql"
HERO_TABLE = "historical_match_hero_snapshots"
ITEM_TABLE = "historical_match_hero_items"
KEY = ("source", "source_match_id", "replay_tick", "player_slot")
STATS = tuple(PLAYER_FIELDS[4:-1])
HERO_COLUMNS = (*KEY, "actual_game_time_seconds", "replay_sha256", "provenance",
                "team", "team_source_id", "hero_id", "hero_name", "game_state",
                "clock_normalization_status", "clock_normalization_method", *STATS,
                "current_gold_status", "inventory_status")
ITEM_COLUMNS = (*KEY, "inventory_slot", "item_name")
TABLES = ((HERO_TABLE, HERO_COLUMNS, KEY),
          (ITEM_TABLE, ITEM_COLUMNS, (*KEY, "inventory_slot")))
PAGE_SIZE = 1000


@dataclass
class HeroData:
    match_id: int
    replay_sha256: str
    heroes: list[tuple]
    items: list[tuple]


def prepare(mid, digest, raw):
    heroes, items, hero_keys, item_keys = [], [], set(), set()
    previous_time, previous_tick, roster = Decimal(-1), -1, None
    for frame in raw["snapshots"]:
        at, tick = Decimal(frame["source_game_time_seconds"]), frame["replay_tick"]
        if not at.is_finite() or at < 0 or at <= previous_time or tick <= previous_tick:
            raise ValueError("Non-increasing actual time/tick")
        previous_time, previous_tick = at, tick
        current = {p["player_slot"]: (p["hero_id"], p["team"]) for p in frame["players"]}
        if (len(current) != 10 or len({v[0] for v in current.values()}) != 10
                or Counter(v[1] for v in current.values()) != {"RADIANT": 5, "DIRE": 5}
                or (roster is not None and current != roster)):
            raise ValueError("Invalid or changing ten-hero roster/teams")
        roster = current
        for player in sorted(frame["players"], key=lambda p: p["player_slot"]):
            key = (SOURCE, str(mid), tick, player["player_slot"])
            if key in hero_keys:
                raise ValueError("Duplicate hero snapshot")
            hero_keys.add(key)
            values = [player[k] for k in STATS]
            if any(type(v) is not int or not 0 <= v <= 2**63 - 1 for v in values):
                raise ValueError("Unsupported/missing hero statistic; no zero substitution")
            team_id = raw[f"{player['team'].lower()}_team_id"]
            heroes.append((*key, at, digest, "HISTORICAL_ORACLE", player["team"],
                           str(team_id) if team_id is not None else None,
                           player["hero_id"], player["hero_name"], frame["game_state"],
                           raw["clock_normalization_status"], raw["clock_normalization_method"],
                           *values, "COMPONENT_COMPLETENESS_UNVERIFIED", "EXPORTED_ENTRIES_ONLY"))
            for item in sorted(player["items"], key=lambda i: i["inventory_slot"]):
                slot = item["inventory_slot"]
                if not 0 <= slot < 24 or (*key, slot) in item_keys:
                    raise ValueError("Invalid/duplicate inventory slot")
                item_keys.add((*key, slot))
                items.append((*key, slot, item["item_name"]))
    return HeroData(mid, digest, heroes, items)


def check_parent(connection, data):
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM historical_matches WHERE source=%s AND source_match_id=%s",
                       (SOURCE, str(data.match_id)))
        if cursor.fetchone() is None:
            raise ValueError(f"Match is absent from PostgreSQL: {data.match_id}")
        cursor.execute(
            "SELECT actual_game_time_seconds,replay_tick,replay_sha256 "
            "FROM historical_match_economy_snapshots WHERE source=%s AND source_match_id=%s",
            (SOURCE, str(data.match_id)),
        )
        known = {(tick, sha, at) for at, tick, sha in cursor.fetchall()}
        expected = {(row[2], data.replay_sha256, float(row[4])) for row in data.heroes}
        # Existing economy is DOUBLE PRECISION; new hero time remains exact NUMERIC.
        if known != expected:
            raise ValueError(f"Stored economy/replay identity or clock conflict: {data.match_id}")


def check_existing(connection, data, present):
    missing = {}
    with connection.cursor() as cursor:
        for (table, columns, _), rows in zip(TABLES, (data.heroes, data.items), strict=True):
            actual = set()
            if present[table]:
                cursor.execute(sql.SQL("SELECT {} FROM {} WHERE source=%s AND source_match_id=%s").format(
                    sql.SQL(", ").join(map(sql.Identifier, columns)), sql.Identifier(table)),
                    (SOURCE, str(data.match_id)))
                actual = set(cursor.fetchall())
            expected = set(rows)
            if not actual <= expected:
                raise ValueError(f"Existing hero/inventory data conflict: {table}, {data.match_id}")
            missing[table] = len(expected - actual)
    return missing


def insert_pages(cursor, table, columns, key, rows):
    inserted = 0
    template = sql.SQL("({})").format(sql.SQL(", ").join(sql.Placeholder() for _ in columns))
    for offset in range(0, len(rows), PAGE_SIZE):
        page = rows[offset:offset + PAGE_SIZE]
        query = sql.SQL("INSERT INTO {} ({}) VALUES {} ON CONFLICT ({}) DO NOTHING").format(
            sql.Identifier(table), sql.SQL(", ").join(map(sql.Identifier, columns)),
            sql.SQL(", ").join(template for _ in page), sql.SQL(", ").join(map(sql.Identifier, key)))
        cursor.execute(query, tuple(v for row in page for v in row))
        inserted += cursor.rowcount
    return inserted


def apply_match(connection, data):
    with connection.transaction():
        check_parent(connection, data)
        check_existing(connection, data, {t: True for t, _, _ in TABLES})
        with connection.cursor() as cursor:
            inserted = {table: insert_pages(cursor, table, cols, key, rows)
                        for (table, cols, key), rows in zip(TABLES, (data.heroes, data.items), strict=True)}
        if any(check_existing(connection, data, {t: True for t, _, _ in TABLES}).values()):
            raise ValueError("Incomplete hero/inventory transaction")
    return inserted
