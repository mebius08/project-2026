"""Import manifest-confirmed replay matches and telemetry. Default: read-only preflight.

Each match commits all selected channels together. Existing schemas are used
when a destination is missing; existing rows are never overwritten.
"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from hashlib import sha256 as sha256_bytes
from io import StringIO
import json
import math
from pathlib import Path
import sys

import psycopg
from psycopg import sql

from app.history.domain import HistoricalMatch
from app.replay_pov_features import build_pov_feature_rows
from app.replay_trajectory import decode_replay_trajectory, validate_replay_trajectory
from app.storage.postgres import (
    COLUMNS as MATCH_COLUMNS,
    apply_matches,
    postgres_connection_options_from_env,
    validate_matches,
)
from app.tournament_allowlist import load_tournament_allowlist
from tools import import_compact_economy as economy
from tools import import_enemy_observations as enemy
from tools import import_hero_snapshots as heroes
from tools import import_pov_features as pov
from tools import import_spatial_snapshots as spatial
from tools.ingest_target_replays import GOLD_LIMITATION, save, sha256


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "tools/replay_probe/output"
MANIFESTS = (OUTPUT / "new-replay-batch-20261026/manifest.json",
             OUTPUT / "target-replays/manifest.json")
TABLES = (("historical_matches", MATCH_COLUMNS),
          ("historical_match_economy_snapshots", economy.COLUMNS),
          ("historical_match_pov_snapshots", pov.COLUMNS))
KEYS = ({"source", "source_match_id"},
        {"source", "source_match_id", "replay_tick"},
        {"source", "source_match_id", "replay_tick", "pov_team"})
CHANNELS = {
    "core": tuple(table for table, _ in TABLES),
    "heroes": tuple(table for table, _, _ in heroes.TABLES),
    "spatial": tuple(table for table, _, _ in spatial.TABLES),
    "enemy": (enemy.TABLE,),
}
COMPACT = ".compact.json"
POSITIONS = ".compact.spatial.json"
VISIBILITY = ".compact.visibility.json"
METADATA = (".opendota.json", "/opendota.json")
TEAM_POV = "/team_pov_features.csv"
ENEMY_POV = "/enemy_observations.csv"
INPUT_SUFFIXES = {
    "core": (COMPACT, POSITIONS, VISIBILITY, TEAM_POV, *METADATA),
    "heroes": (COMPACT,),
    "spatial": (COMPACT, POSITIONS),
    "enemy": (ENEMY_POV,),
}
SCHEMAS = {
    "core": (ROOT / "app/storage/postgres_schema.sql", economy.SCHEMA_PATH, pov.SCHEMA_PATH),
    "heroes": (heroes.SCHEMA,),
    "spatial": (spatial.SCHEMA,),
    "enemy": (enemy.SCHEMA,),
}


@dataclass
class Bundle:
    match_id: int
    match: HistoricalMatch | None
    economy: list[dict]
    pov: list[dict]
    replay_sha256: str
    retained: dict
    heroes: heroes.HeroData | None = None
    spatial: spatial.SpatialData | None = None
    enemy: enemy.EnemyData | None = None


def source_path(value):
    path = (ROOT / value).resolve()
    if not path.is_relative_to(OUTPUT.resolve()) or not path.is_file():
        raise ValueError(f"Missing or unsafe manifest source: {value}")
    return path


def discover(manifests, *, protected=None):
    protected = set() if protected is None else protected
    accepted, excluded, lineages, replays = {}, [], {}, {}
    for path in manifests:
        manifest_path = source_path(path)
        protected.add(manifest_path)
        document = json.loads(manifest_path.read_text())
        rows = document["matches"]
        if isinstance(rows, dict):
            if any(str(e["match_id"]) != key for key, e in rows.items()):
                raise ValueError("Manifest key/match_id mismatch")
            rows = list(rows.values())
        for entry in rows:
            for item in entry.get("artifacts", []):
                protected.add((ROOT / item["path"]).resolve())
            if entry.get("dem_path"):
                protected.add((ROOT / entry["dem_path"]).resolve())
            mid, sha = entry["match_id"], entry.get("dem_sha256")
            if type(mid) is not int or mid <= 0:
                raise ValueError("Invalid manifest match_id")
            if sha is not None:
                if (lineages.setdefault(mid, sha) != sha
                        or replays.setdefault(sha, mid) != mid):
                    raise ValueError("Conflicting manifest match/SHA identities")
            status = entry.get("status", entry.get("parser_status"))
            if status not in ("PARSE_OK", "PASSED"):
                excluded.append(dict(match_id=mid, status=status, reason=status))
                continue
            if mid in accepted:
                prior = accepted[mid]
                matching_inputs = all(prior.get(key) == entry.get(key) for key in
                                      ("league_id", "dem_path", "dem_sha256", "artifacts"))
                if not matching_inputs or not (entry.get("existing") or prior.get("existing")):
                    raise ValueError(f"Conflicting or duplicate successful manifest entry: {mid}")
                if entry.get("existing"):
                    excluded.append(dict(match_id=mid, status=status, reason="EXISTING_REFERENCE"))
                    continue
                excluded.append(dict(match_id=mid, status=prior.get("status", prior.get("parser_status")),
                                     reason="EXISTING_REFERENCE"))
            accepted[mid] = entry
    return [accepted[mid] for mid in sorted(accepted)], excluded


def build_match(compact, metadata, entry, observed_at):
    mid = entry["match_id"]
    if not isinstance(metadata, dict):
        raise ValueError(f"Invalid OpenDota metadata: {mid}")
    if (metadata.get("match_id") != mid or compact["match_id"] != mid
            or compact["league_id"] != entry["league_id"]
            or metadata.get("leagueid") != entry["league_id"]):
        raise ValueError("Compact/metadata/manifest identity or league mismatch")
    start = metadata.get("start_time")
    if type(start) is not int or start <= 0:
        raise ValueError("Missing factual start_time")
    if type(metadata.get("radiant_win")) is not bool or (
        metadata["radiant_win"] != (compact["winner"] == 2)
    ):
        raise ValueError("Winner disagreement")
    names, ids = [], []
    for side in ("radiant", "dire"):
        cid, oid = compact.get(f"{side}_team_id"), metadata.get(f"{side}_team_id")
        if cid and oid and cid != oid:
            raise ValueError(f"{side} team ID disagreement")
        names.append(compact.get(f"{side}_team_tag") or metadata.get(f"{side}_name"))
        if not isinstance(names[-1], str) or not names[-1].strip():
            raise ValueError(f"Missing factual {side} team name")
        ids.append(str(cid or oid) if cid or oid else None)
    if ids[0] is not None and ids[0] == ids[1]:
        raise ValueError("Opposing team IDs are identical")
    winner = 0 if compact["winner"] == 2 else 1
    league = metadata.get("league") or {}
    if not isinstance(league, dict):
        raise ValueError(f"Invalid league metadata: {mid}")
    if league.get("leagueid", entry["league_id"]) != entry["league_id"]:
        raise ValueError("League metadata identity mismatch")
    league_name = league.get("name") or entry.get("league_name")
    series = metadata.get("series_id")
    result = HistoricalMatch(
        id=f"{economy.SOURCE}:{mid}", source=economy.SOURCE, source_match_id=str(mid),
        started_at=datetime.fromtimestamp(start, timezone.utc), ended_at=None,
        team_a_name=names[0], team_b_name=names[1],
        team_a_source_id=ids[0], team_b_source_id=ids[1],
        winner_name=names[winner], winner_source_id=ids[winner],
        winner_side="team_a" if winner == 0 else "team_b",
        tournament_name=league_name, league_name=league_name,
        league_source_id=str(entry["league_id"]),
        series_source_id=str(series) if type(series) is int and series > 0 else None,
        status="completed", ingested_at=observed_at,
    )
    validate_matches([result])
    return result


def _artifact_payloads(entry, channel):
    """Hash the DEM once, and verify loaded JSON/CSV using the actual parsed bytes."""
    digest = entry["dem_sha256"]
    if not isinstance(digest, str) or len(digest) != 64 or any(
        character not in "0123456789abcdefABCDEF" for character in digest
    ):
        raise ValueError("Invalid manifest replay SHA")
    dem = None
    if channel == "all":
        dem = (ROOT / entry["dem_path"]).resolve()
        seeded = (ROOT / "local-data/replays" / f"{entry['match_id']}.dem").resolve()
        if not (entry.get("existing") and dem == seeded and dem.is_relative_to(ROOT.resolve()) and dem.is_file()):
            dem = source_path(dem)
        if sha256(dem) != digest:
            raise ValueError("DEM SHA mismatch")
    suffixes = (tuple({suffix for group in INPUT_SUFFIXES.values() for suffix in group})
                if channel == "all" else INPUT_SUFFIXES[channel])
    seen, payloads = set(), {}
    for item in entry["artifacts"]:
        path = (ROOT / item["path"]).resolve()
        if path in seen:
            raise ValueError(f"Duplicate artifact: {path}")
        seen.add(path)
        if path == dem:
            actual = digest
        elif str(path).endswith(suffixes):
            content = source_path(path).read_bytes()
            actual = sha256_bytes(content).hexdigest()
            payloads[path] = content
        elif channel == "all":
            actual = sha256(source_path(path))
        else:
            continue
        if actual != item["sha256"]:
            raise ValueError(f"Artifact SHA mismatch: {path}")
    return digest, payloads


def _metadata_row(document, mid):
    if not isinstance(document, dict):
        raise ValueError(f"Invalid local metadata: {mid}")
    rows = [document]
    if document.get("match_id") != mid:
        for field in ("inspected", "candidates", "selected"):
            value = document.get(field, [])
            if field == "selected" and isinstance(value, dict):
                value = [value]
            if not isinstance(value, list):
                raise ValueError(f"Invalid local metadata group: {field}")
            rows.extend(value)
    fields = ("match_id", "leagueid", "start_time", "duration",
              "radiant_team_id", "dire_team_id", "radiant_win")
    matches = [{field: row.get(field) for field in fields} for row in rows
               if isinstance(row, dict) and row.get("match_id") == mid]
    if not matches or any(row != matches[0] for row in matches):
        raise ValueError(f"Missing or conflicting local metadata: {mid}")
    if any(type(matches[0][field]) is not int or matches[0][field] <= 0 for field in fields[:-1]):
        raise ValueError(f"Missing factual local match metadata: {mid}")
    return matches[0]


def prepare(entry, observed_at, *, channel="all", metadata=None):
    mid = entry["match_id"]
    digest, payloads = _artifact_payloads(entry, channel)

    def role(*suffixes, optional=False):
        found = [data for path, data in payloads.items() if str(path).endswith(suffixes)]
        if len(found) == 1:
            return found[0]
        if not found and optional:
            return None
        raise ValueError(f"Expected exactly one manifest artifact: {suffixes}")

    compact_metadata = role(*METADATA, optional=True)
    legacy = entry.get("existing") and compact_metadata is None
    if metadata is not None and not legacy:
        raise ValueError("--metadata is for early references without manifest metadata")
    selected = set(CHANNELS) if channel == "all" else {channel}
    if legacy and channel == "all":
        selected.remove("core")

    compact = exact = None
    if selected & {"core", "heroes", "spatial"}:
        exact = decode_replay_trajectory(role(COMPACT), parse_float=Decimal)
        compact = validate_replay_trajectory(exact)
        if (compact["match_id"] != mid or compact["replay_sha256"] != digest
                or compact["league_id"] != entry["league_id"]):
            raise ValueError("Compact match/league/replay SHA mismatch")
    spatial_bytes = role(POSITIONS) if selected & {"core", "spatial"} else None
    spatial_data = spatial.prepare(mid, digest, exact, json.loads(spatial_bytes, parse_float=Decimal)) if (
        "spatial" in selected or ("core" in selected and legacy)
    ) else None
    hero_data = heroes.prepare(mid, digest, exact) if "heroes" in selected else None
    enemy_data = enemy.prepare(
        mid, digest, StringIO(role(ENEMY_POV).decode("utf-8"), newline=""),
    ) if "enemy" in selected else None

    match, econ, rows = None, [], []
    diagnostics = {}
    counts = entry.get("channels", {})
    if "core" in selected:
        if legacy:
            if metadata is None:
                raise ValueError("Early replay recovery needs --metadata with local OpenDota records")
            metadata = _metadata_row(metadata, mid)
            league = load_tournament_allowlist().require(entry["league_id"])
            metadata["league"] = dict(leagueid=league.league_id,
                                      name=f"{league.canonical_series} {league.edition}")
            if math.floor(compact["game_end_time_seconds"]) != metadata["duration"]:
                raise ValueError("Compact/local metadata duration mismatch")
            if any(compact.get(side) != metadata[side] for side in ("radiant_team_id", "dire_team_id")):
                raise ValueError("Compact/local metadata team ID mismatch")
        else:
            if compact_metadata is None:
                raise ValueError("Missing canonical OpenDota metadata")
            metadata = json.loads(compact_metadata)
        match = build_match(compact, metadata, entry, observed_at)
        econ = economy.build_snapshots(compact)
        rows = pov.build_pov_rows(
            StringIO(role(TEAM_POV).decode("utf-8"), newline=""),
            match_id=mid, expected_count=counts.get("pov_team_rows"),
        )
        actual = {(r["replay_tick"], r["pov_team"]): r["actual_game_time_seconds"] for r in rows}
        if legacy:
            # Early references contain no visibility sidecar. Verify the
            # manifest-confirmed CSV against the exact saved spatial clock.
            if actual != {(f[2], side): float(f[3]) for f in spatial_data.frames for side in pov.TEAMS}:
                raise ValueError("Early replay POV/spatial clock disagreement")
        else:
            visibility = json.loads(role(VISIBILITY))
            positions = json.loads(spatial_bytes)
            for doc in (positions, visibility):
                if doc["match_id"] != mid or doc["replay_sha256"] != digest:
                    raise ValueError("Sidecar identity/SHA mismatch")
                if any(doc[key] != compact[key] for key in spatial.CLOCK):
                    raise ValueError("Sidecar clock mismatch")
            expected, _ = build_pov_feature_rows(positions, visibility)
            expected_values = {(r["replay_tick"], r["pov_team"]):
                               (r["game_time_seconds"], *(r[k] for k in pov.FEATURES)) for r in expected}
            actual_values = {(r["replay_tick"], r["pov_team"]):
                             (r["actual_game_time_seconds"], *(r[k] for k in pov.FEATURES)) for r in rows}
            if actual_values != expected_values:
                raise ValueError("POV source/sidecar disagreement")
        if (not rows or any(r["replay_sha256"] != digest for r in rows)
                or ("economy_snapshots" in counts and len(econ) != counts["economy_snapshots"])):
            raise ValueError("Economy/POV completeness or SHA disagreement")
        if math.floor(compact["game_end_time_seconds"]) != metadata.get("duration"):
            diagnostics["duration_disagreement"] = dict(
                compact_game_end_time_seconds=str(compact["game_end_time_seconds"]),
                opendota_duration_seconds=metadata.get("duration"),
                action="VALUES_RETAINED_IN_SOURCE; ENDED_AT_NULL; SNAPSHOT_TIMES_UNCHANGED",
            )

    if enemy_data and spatial_data:
        expected = {(tick, at) for (tick, _), (at, *_) in enemy_data.frames.items()}
        if expected != {(f[2], f[3]) for f in spatial_data.frames} or enemy_data.roster != spatial_data.roster:
            raise ValueError("Enemy/spatial clock or primary roster conflict")
    if enemy_data and rows:
        expected = {(tick, team): (float(at), *values) for (tick, team), (at, *values) in enemy_data.frames.items()}
        actual = {(r["replay_tick"], r["pov_team"]):
                  (r["actual_game_time_seconds"], r["visible_enemy_count"],
                   r["visible_enemy_with_position_count"], r["hidden_enemy_count"]) for r in rows}
        if expected != actual:
            raise ValueError("Enemy/team POV frame or count disagreement")
    if hero_data:
        diagnostics.update(hero_rows=len(hero_data.heroes), item_entries=len(hero_data.items))
    if spatial_data and "spatial" in selected:
        diagnostics.update(spatial_snapshots=len(spatial_data.frames), spatial_hero_rows=len(spatial_data.players))
    if enemy_data:
        diagnostics["enemy_observation_rows"] = len(enemy_data.rows)
    return Bundle(mid, match, econ, rows, digest, diagnostics, hero_data,
                  spatial_data if "spatial" in selected else None, enemy_data)


def schema_preflight(connection, channel):
    """Check the existing destination schema, allowing absent additive tables."""
    selected = CHANNELS if channel == "all" else (channel,)
    names = {table for group in selected for table in CHANNELS[group]}
    specs = [
        *((table, cols, key) for (table, cols), key in zip(TABLES, KEYS, strict=True)),
        *heroes.TABLES, *spatial.TABLES, (enemy.TABLE, enemy.COLUMNS, enemy.KEY),
    ]
    present = {}
    with connection.cursor() as cursor:
        for table, columns, key in specs:
            if table not in names:
                continue
            present[table] = cursor.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0] is not None
            if not present[table]:
                continue
            cursor.execute(sql.SQL("SELECT {} FROM {} LIMIT 0").format(
                sql.SQL(", ").join(map(sql.Identifier, columns)), sql.Identifier(table)))
            cursor.execute(
                "SELECT array_agg(a.attname ORDER BY k.ordinality) "
                "FROM pg_constraint c JOIN LATERAL unnest(c.conkey) "
                "WITH ORDINALITY k(attnum, ordinality) ON true "
                "JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.attnum "
                "WHERE c.conrelid=%s::regclass AND c.contype IN ('p','u') GROUP BY c.oid",
                (table,),
            )
            if set(key) not in [set(row[0]) for row in cursor.fetchall()]:
                raise ValueError(f"Missing required unique key: {table}")
    return present


def match_values(match):
    values = asdict(match)
    return {k: v.value if isinstance(v, Enum) else v for k, v in values.items()}


def _check_core(connection, bundle, present, *, complete=False):
    missing = {}
    if bundle.match is None:
        return missing
    identity = (bundle.match.source, bundle.match.source_match_id)
    values = match_values(bundle.match)
    with connection.cursor() as cursor:
        for (table, columns), records in zip(TABLES, ([values], bundle.economy, bundle.pov), strict=True):
            # ingested_at describes the first import, never a reason to rewrite a match.
            columns = tuple(c for c in columns if c != "ingested_at")
            actual = set()
            if present[table]:
                cursor.execute(sql.SQL("SELECT {} FROM {} WHERE source=%s AND source_match_id=%s").format(
                    sql.SQL(", ").join(map(sql.Identifier, columns)), sql.Identifier(table)), identity)
                actual = set(cursor.fetchall())
            expected = {tuple(r[c] for c in columns) for r in records}
            if not actual <= expected or (complete and actual != expected):
                raise ValueError(f"Existing/source data conflict: {table}, {identity[1]}")
            missing[table] = len(expected - actual)
    return missing


def _selected_channels(bundle):
    return [group for group, data in (("core", bundle.match), ("heroes", bundle.heroes),
                                      ("spatial", bundle.spatial), ("enemy", bundle.enemy))
            if data is not None]


def check_bundle(connection, bundle, present):
    missing = _check_core(connection, bundle, present)
    if bundle.heroes is not None:
        if bundle.match is None:
            heroes.check_parent(connection, bundle.heroes)
        missing.update(heroes.check_existing(connection, bundle.heroes, present))
    if bundle.spatial is not None:
        if bundle.heroes is None:
            spatial.check_parent(connection, bundle.spatial)
        missing.update(spatial.check_existing(connection, bundle.spatial, present))
    if bundle.enemy is not None:
        enemy.check_parent(connection, bundle.enemy, planned=_selected_channels(bundle))
        missing[enemy.TABLE] = enemy.check_existing(connection, bundle.enemy, present[enemy.TABLE])
    return missing


def apply_bundle(connection, bundle, present=None):
    if present is None:
        present = schema_preflight(connection, "all")
    selected = _selected_channels(bundle)
    written = {}
    with connection.transaction():
        writable = present.copy()
        for group in selected:
            if not all(writable[table] for table in CHANNELS[group]):
                for schema in SCHEMAS[group]:
                    connection.execute(schema.read_text(encoding="utf-8"))
                writable.update(dict.fromkeys(CHANNELS[group], True))
        if bundle.match is not None:
            _check_core(connection, bundle, writable)
            written.update(
                historical_matches=apply_matches([bundle.match], connection=connection),
                historical_match_economy_snapshots=economy.apply_snapshots(bundle.economy, connection=connection),
                historical_match_pov_snapshots=pov.apply_rows(bundle.pov, connection=connection),
            )
            _check_core(connection, bundle, writable, complete=True)
        if bundle.heroes is not None:
            written.update(heroes.apply_match(connection, bundle.heroes))
        if bundle.spatial is not None:
            written.update(spatial.apply_match(connection, bundle.spatial))
        if bundle.enemy is not None:
            written[enemy.TABLE] = enemy.apply_match(connection, bundle.enemy)
    present.update(writable)
    return written


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", action="append", type=Path)
    parser.add_argument("--match-id", type=int, help="Import or verify one manifest-confirmed match")
    parser.add_argument("--channel", choices=("all", *CHANNELS), default="all",
                        help="Recover one channel with its parents already present")
    parser.add_argument("--metadata", type=Path, help="Saved OpenDota/selection JSON for early core recovery")
    parser.add_argument("--limit", type=int, help="Maximum non-complete matches to attempt")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--report", type=Path, default=OUTPUT / "postgres-replay-import/report.json")
    args = parser.parse_args(argv)
    if args.match_id is not None and args.match_id <= 0:
        parser.error("--match-id must be positive")
    if args.metadata and (args.match_id is None or args.channel != "core"):
        parser.error("--metadata requires --match-id and --channel core")
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit must be positive")
    if not args.report.resolve().is_relative_to(OUTPUT.resolve()):
        parser.error("--report must be inside replay_probe/output")
    report = dict(mode="APPLY" if args.apply else "PREFLIGHT", matches=[], errors=[],
                  provenance=dict(economy="HISTORICAL_ORACLE", pov="HISTORICAL_TEAM_POV"),
                  current_gold_limitation=GOLD_LIMITATION)
    inputs = args.manifest or MANIFESTS
    protected = {(ROOT / path).resolve() for path in (*inputs, *([args.metadata] if args.metadata else []))}
    if args.report.resolve() in protected:
        parser.error("--report must not overwrite an input manifest")
    try:
        entries, report["excluded"] = discover(inputs, protected=protected)
        if args.report.resolve() in protected:
            parser.error("--report must not overwrite a source artifact")
        if args.match_id is not None:
            entries = [entry for entry in entries if entry["match_id"] == args.match_id]
            if not entries:
                raise ValueError(f"No successful manifest entry for match {args.match_id}")
        metadata = json.loads(source_path(args.metadata).read_text()) if args.metadata else None
        observed_at = datetime.now(timezone.utc)
        report.update(compatible_matches=0, source_diagnostics=[])
        totals = Counter()
        attempted = 0
        with psycopg.connect(
            **postgres_connection_options_from_env(), connect_timeout=5, autocommit=True,
            options="-c default_transaction_read_only=on",
        ) as reader, ExitStack() as connections:
            with reader.transaction():
                reader.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                present = schema_preflight(reader, args.channel)
            writer = None
            for entry in entries:
                mid = entry["match_id"]
                try:
                    bundle = prepare(entry, observed_at, channel=args.channel, metadata=metadata)
                except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
                    report["errors"].append(dict(match_id=mid, phase="SOURCE", reason=str(exc)))
                    continue
                try:
                    with reader.transaction():
                        reader.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                        missing = check_bundle(reader, bundle, present)
                except (ValueError, psycopg.Error) as exc:
                    report["errors"].append(dict(match_id=str(mid), phase="DATABASE", reason=str(exc)))
                    continue
                report["compatible_matches"] += 1
                totals.update(missing)
                if "duration_disagreement" in bundle.retained:
                    report["source_diagnostics"].append(
                        dict(match_id=str(mid), **bundle.retained["duration_disagreement"]),
                    )
                result = dict(match_id=str(mid), replay_sha256=bundle.replay_sha256)
                if not args.apply:
                    report["matches"].append(dict(result, status="COMPATIBLE", missing=missing))
                elif not any(missing.values()):
                    report["matches"].append(dict(result, status="SKIPPED"))
                elif args.limit is None or attempted < args.limit:
                    attempted += 1
                    if writer is None:
                        writer = connections.enter_context(psycopg.connect(
                            **postgres_connection_options_from_env(), connect_timeout=5, autocommit=True,
                        ))
                    try:
                        inserted = apply_bundle(writer, bundle, present)
                        report["matches"].append(dict(result, status="IMPORTED", inserted=inserted))
                    except (ValueError, psycopg.Error) as exc:
                        report["errors"].append(dict(match_id=str(mid), phase="APPLY", reason=str(exc)))
                    save(args.report, report)
        report["planned_missing"] = dict(totals)
        save(args.report, report)
        print(json.dumps({k: v for k, v in report.items() if k not in ("matches", "excluded")}, indent=2))
        print("Results: " + json.dumps(dict(Counter(r["status"] for r in report["matches"]))))
        return 1 if report["errors"] else 0
    except (OSError, ValueError, KeyError, TypeError, psycopg.Error) as exc:
        report["fatal_error"] = str(exc)
        if args.report.resolve() not in protected:
            save(args.report, report)
        print(f"Replay import stopped: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
