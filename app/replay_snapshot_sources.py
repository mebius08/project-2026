"""Read confirmed local snapshot artifacts shared by replay tools."""

import csv
from decimal import Decimal
import json
from pathlib import Path

from app.analytics.historical_snapshot import ENEMY_OBSERVATION_FIELDS, POV_FIELDS, TEAMS, MatchIdentity
from app.replay_pov_features import TEAM_COLUMNS


MATCH_ID = "8960991322"
SOURCE = "replay_clarity"
COMPACT_PATH = Path("tools/replay_probe/output/8960991322.compact.json")
SPATIAL_PATH = Path("tools/replay_probe/output/visibility-check/8960991322.compact.spatial.json")
POV_PATH = Path("tools/replay_probe/output/pov-lifecycle-check/team_pov_features.csv")
ENEMY_PATH = Path("tools/replay_probe/output/pov-lifecycle-check/enemy_observations.csv")
# Fixed compact/spatial/POV/enemy paths: never discover or substitute sources.
MATCH_SOURCES = {
    MATCH_ID: (COMPACT_PATH, SPATIAL_PATH, POV_PATH, ENEMY_PATH),
    "8960882635": (
        Path("tools/replay_probe/output/independent-8960882635/8960882635.compact.json"),
        Path("tools/replay_probe/output/independent-8960882635/8960882635.compact.spatial.json"),
        Path("tools/replay_probe/output/independent-8960882635/pov/team_pov_features.csv"),
        Path("tools/replay_probe/output/independent-8960882635/pov/enemy_observations.csv"),
    ),
    "8958734008": (
        Path("tools/replay_probe/output/different-teams-8958734008/8958734008.compact.json"),
        Path("tools/replay_probe/output/different-teams-8958734008/8958734008.compact.spatial.json"),
        Path("tools/replay_probe/output/different-teams-8958734008/pov/team_pov_features.csv"),
        Path("tools/replay_probe/output/different-teams-8958734008/pov/enemy_observations.csv"),
    ),
    "8957013760": (
        Path("tools/replay_probe/output/fourth-match-8957013760/8957013760.compact.json"),
        Path("tools/replay_probe/output/fourth-match-8957013760/8957013760.compact.spatial.json"),
        Path("tools/replay_probe/output/fourth-match-8957013760/pov/team_pov_features.csv"),
        Path("tools/replay_probe/output/fourth-match-8957013760/pov/enemy_observations.csv"),
    ),
}


def _json_source(path: Path, match_id: str) -> dict:
    with path.open(encoding="utf-8") as stream:
        data = json.load(stream, parse_float=Decimal)
    if not isinstance(data, dict) or str(data.get("match_id")) != match_id:
        raise ValueError(f"{path.name}: match identity does not match {match_id}.")
    if data.get("clock_normalization_status") != "PROVEN":
        raise ValueError(f"{path.name}: actual game clock is not PROVEN.")
    if not isinstance(data.get("replay_sha256"), str) or not isinstance(data.get("snapshots"), list):
        raise ValueError(f"{path.name}: missing replay SHA or snapshot list.")
    for frame in data["snapshots"]:
        if not isinstance(frame, dict):
            raise ValueError(f"{path.name}: snapshot must be an object.")
        if (str(frame.get("match_id", match_id)) != match_id
                or frame.get("replay_sha256", data["replay_sha256"]) != data["replay_sha256"]):
            raise ValueError(f"{path.name}: conflicting frame identity/SHA.")
    return data


def _csv_source(path: Path, columns: tuple[str, ...], match_id: str, sha: str) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != list(columns):
            raise ValueError(f"{path.name}: expected the canonical observation-only CSV schema.")
        rows = list(reader)
    for row in rows:
        if None in row or any(value is None for value in row.values()):
            raise ValueError(f"{path.name}: malformed CSV row.")
        if row["match_id"] != match_id or row["replay_sha256"] != sha:
            raise ValueError(f"{path.name}: conflicting match identity/SHA.")
    return rows


def _economy_rows(frames: list[dict], match_id: str) -> list[dict]:
    rows = []
    for frame in frames:
        teams = frame["teams"]
        if (not isinstance(teams, list) or len(teams) != 2
                or any(not isinstance(team, dict) for team in teams)
                or {team.get("team") for team in teams} != set(TEAMS)):
            raise ValueError("Compact economy requires exactly one Radiant and one Dire record.")
        values = {f"{team['team'].lower()}_{field}": team[field]
                  for team in teams for field in ("net_worth", "current_gold", "total_xp")}
        rows.append(dict(
            source=SOURCE, source_match_id=match_id,
            actual_game_time_seconds=frame["source_game_time_seconds"],
            replay_tick=frame["replay_tick"], **values,
        ))
    return rows


def _pov_rows(rows: list[dict], match_id: str) -> list[dict]:
    result = []
    for row in rows:
        values = {}
        for field in POV_FIELDS:
            raw = row[field]
            values[field] = (None if raw == "" else raw if field.endswith("_status")
                             else int(raw) if field.endswith("_count") else Decimal(raw))
        result.append(dict(
            source=SOURCE, source_match_id=match_id,
            actual_game_time_seconds=Decimal(row["game_time_seconds"]),
            replay_tick=int(row["replay_tick"]), pov_team=row["pov_team"], **values,
        ))
    return result


def load_snapshot_sources(root: Path, match_id: str, paths, *, check_clock: bool = True):
    """Load compact, GLOBAL spatial, Team POV and enemy observations once."""
    compact_path, spatial_path, pov_path, enemy_path = (root / path for path in paths)
    for path in (compact_path, spatial_path, pov_path, enemy_path):
        if not path.is_file():
            raise ValueError(f"Match {match_id}: required source file is missing: {path}")
    compact = _json_source(compact_path, match_id)
    spatial = _json_source(spatial_path, match_id)
    sha = compact["replay_sha256"]
    if spatial["replay_sha256"] != sha or spatial.get("artifact_kind") != "replay_hero_positions":
        raise ValueError("Spatial source has a different replay SHA or artifact kind.")
    if check_clock:
        for field in ("clock_normalization_method", "zero_replay_tick", "pause_ticks", "pause_seconds", "pause_witnessed"):
            if field in compact and field in spatial and compact[field] != spatial[field]:
                raise ValueError(f"Conflicting replay clock metadata {field}: "
                                 f"compact={compact[field]}, spatial={spatial[field]}.")
    pov = _csv_source(pov_path, TEAM_COLUMNS, match_id, sha)
    enemies = _csv_source(enemy_path, ENEMY_OBSERVATION_FIELDS, match_id, sha)
    lineage = dict(source=SOURCE, source_match_id=match_id, match_id=match_id, replay_sha256=sha)
    sources = dict(
        hero_records=[lineage | frame for frame in compact["snapshots"]],
        spatial_records=[lineage | frame for frame in spatial["snapshots"]],
        enemy_records=enemies, replay_sha256=sha,
    )
    return (MatchIdentity(SOURCE, match_id), _economy_rows(compact["snapshots"], match_id),
            _pov_rows(pov, match_id), sources)
