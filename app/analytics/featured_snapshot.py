"""Validate historical post-draft features against one snapshot and its local context.

Game seconds and Unix match start_time remain separate. Known snapshot, context
and feature identities must agree. Missing IDs and unavailable observations stay
unknown. The validation returns the context without copying the inputs.
"""

from collections.abc import Mapping
import math
from pathlib import Path
from typing import Literal

from app.analytics.historical_match_context import DEFAULT_CACHE_DIR, load_historical_match_context
from app.analytics.historical_snapshot import CHANNEL_ORIGINS, HistoricalObservation, HistoricalSnapshot, MatchIdentity


TEAM_METRICS = {
    "experience": ("prior_match_count", "decayed_prior_match_count", "status"),
    "performance": ("prior_match_count", "wins", "losses", "weighted_wins", "weighted_matches",
                    "weighted_win_fraction", "status"),
}
PLAYER_METRICS = ("prior_match_count", "decayed_prior_match_count", "prior_hero_match_count",
                  "decayed_prior_hero_match_count", "status", "hero_status")
PLAYER_RESULT_METRICS = ("completed_match_count", "weighted_completed_matches", "result_match_count",
                         "wins", "win_rate", "weighted_result_matches", "weighted_wins", "weighted_win_rate", "status")
PROVENANCE = dict(experience="HISTORICAL_OBSERVED_EXPERIENCE",
                  performance="HISTORICAL_OPENDOTA_TEAM_PERFORMANCE")


def _lineage(row: Mapping, context: Mapping):
    if not isinstance(row, Mapping):
        raise ValueError("Snapshot payload must be a mapping.")
    mid = str(context["match_id"])
    if (("match_id" in row and str(row["match_id"]) != mid)
            or ("source_match_id" in row and row["source_match_id"] != mid)
            or ("source" in row and row["source"] != "replay_clarity")):
        raise ValueError("Snapshot payload match identity mismatch.")
    if "replay_sha256" in row and (
        not isinstance(row["replay_sha256"], str)
        or row["replay_sha256"].lower() != context["replay_sha256"].lower()
    ):
        raise ValueError("Snapshot/context replay SHA mismatch.")


def _actor(row: Mapping, context: Mapping, players: dict, *other_rosters, enemy=False):
    _lineage(row, context)
    fields = ("enemy_player_slot", "enemy_hero_id", "enemy_team") if enemy else (
        "player_slot", "hero_id", "team",
    )
    if any(field not in row for field in fields):
        raise ValueError("Snapshot actor requires slot, hero_id and side; use NULL for unknowns.")
    slot, hero, team = (row[field] for field in fields)
    if type(slot) is not int or slot not in players:
        raise ValueError("Snapshot actor slot is not present in context.")
    for roster in (players, *other_rosters):
        player = roster[slot]
        for name, observed in (("hero_id", hero), ("team", team),
                               ("account_id", row.get("account_id"))):
            known = player[name]
            if observed is not None and known is not None and (
                type(observed) is not type(known) or observed != known
            ):
                raise ValueError(f"Snapshot/context {name} mismatch at slot {slot}.")


def _fields(row, fields):
    if not isinstance(row, Mapping) or set(row) != set(fields):
        raise ValueError(f"Incompatible feature structure; expected fields {fields}")


def _id(value, name, *, nullable=True, minimum=1):
    if value is None and nullable:
        return
    if type(value) is not int or value < minimum:
        raise ValueError(f"Invalid feature identity/value: {name}")


def _metrics(row, fields):
    for name in fields:
        value = row[name]
        if value is None:
            continue
        if name.endswith("status"):
            if not isinstance(value, str):
                raise ValueError(f"Invalid feature status: {name}")
        elif (type(value) not in (int, float) or value < 0
              or (type(value) is float and not math.isfinite(value))):
            raise ValueError(f"Invalid numeric feature: {name}")


def _team(side, team_id, context, teams):
    _id(team_id, "team_id")
    if side not in teams:
        raise ValueError("Cannot associate team_id with an unknown side.")
    for known in (teams[side]["team_id"], context[f"{side.lower()}_team_id"]):
        if team_id is not None and known is not None and team_id != known:
            raise ValueError(f"Snapshot/feature/context {side} team_id mismatch.")


def validate_historical_features(
    snapshot: HistoricalSnapshot, feature_record: Mapping, *,
    phase: Literal["POST_DRAFT"], cache_dir: str | Path = DEFAULT_CACHE_DIR,
) -> dict:
    """Check the match-level features and observations using one validated local context."""
    if phase != "POST_DRAFT":
        raise ValueError("An explicit POST_DRAFT historical phase is required.")
    if (not isinstance(snapshot, HistoricalSnapshot)
            or snapshot.snapshot_kind != "HISTORICAL_OBSERVATIONS"):
        raise ValueError("Pass an existing HistoricalSnapshot of observations.")
    if not isinstance(feature_record, Mapping):
        raise ValueError("Pass one merged match-level feature mapping.")
    required = ("match_id", "start_time", "half_life_days", "context_provenance", "provenance",
                "team_features", "player_features", "metadata")
    _fields(feature_record, (*required, "replay_sha256") if "replay_sha256" in feature_record else required)
    _id(feature_record["match_id"], "match_id", nullable=False)
    if getattr(snapshot.match, "source_match_id", None) != str(feature_record["match_id"]):
        raise ValueError("Snapshot/feature match_id mismatch.")
    _id(feature_record["start_time"], "start_time")
    _id(feature_record["half_life_days"], "half_life_days", nullable=False)
    if (feature_record["context_provenance"] != "HISTORICAL_POST_DRAFT_CONTEXT"
            or feature_record["provenance"] != PROVENANCE):
        raise ValueError("Incompatible historical/context provenance.")
    context = load_historical_match_context(feature_record["match_id"], cache_dir=cache_dir)
    if snapshot.match != MatchIdentity("replay_clarity", str(context["match_id"])):
        raise ValueError("Snapshot/context match_id or source mismatch.")
    _lineage({k: feature_record[k] for k in ("match_id", "replay_sha256")
              if feature_record.get(k) is not None}, context)
    if (feature_record["start_time"] is not None and context["start_time"] is not None
            and feature_record["start_time"] != context["start_time"]):
        raise ValueError("Feature/context start_time mismatch.")
    teams = feature_record["team_features"]
    _fields(teams, ("RADIANT", "DIRE"))
    for side, row in teams.items():
        _fields(row, ("team_id", *TEAM_METRICS, "opponent_strength", "draft", "roster"))
        _team(side, row["team_id"], context, teams)
        for group, fields in TEAM_METRICS.items():
            _fields(row[group], fields)
            _metrics(row[group], fields)
        _fields(row["opponent_strength"], ("strength", "status"))
        if row["draft"] is not None:
            _fields(row["draft"], ("heroes", "allied_pairs", "matchups", "team_hero_familiarity"))
        _fields(row["roster"], ("known_player_count", "five_together", "pairs", "pair_aggregates", "stability"))
    players = feature_record["player_features"]
    if not isinstance(players, list) or len(players) != 10:
        raise ValueError("Expected ten player feature rows.")
    context_players = {p["player_slot"]: p for p in context["players"]}
    indexed = {}
    for player in players:
        _fields(player, ("player_slot", "team", "team_id", "account_id", "hero_id", *PLAYER_METRICS,
                         "performance", "hero_performance"))
        slot = player["player_slot"]
        _id(slot, "player_slot", nullable=False, minimum=0)
        if slot not in range(10) or slot in indexed:
            raise ValueError("Duplicate/invalid player feature slot.")
        side = "RADIANT" if slot < 5 else "DIRE"
        if player["team"] != side:
            raise ValueError("Player feature side mismatch.")
        for field in ("team_id", "account_id", "hero_id"):
            _id(player[field], field)
        _team(side, player["team_id"], context, teams)
        _metrics(player, PLAYER_METRICS)
        for group in ("performance", "hero_performance"):
            _fields(player[group], PLAYER_RESULT_METRICS)
            _metrics(player[group], PLAYER_RESULT_METRICS)
        _actor(player, context, context_players)
        indexed[slot] = player
    _fields(feature_record["metadata"], ("experience", "performance", "draft", "player_roster"))
    _fields(feature_record["metadata"]["experience"], ("coverage", "status"))
    _fields(feature_record["metadata"]["draft"], ("status", "coverage"))
    _fields(feature_record["metadata"]["player_roster"], ("eligible_completed_matches", "coverage"))
    performance = feature_record["metadata"]["performance"]
    _fields(performance, ("source", "completion_time_basis", "decay_reference", "coverage",
                          "catalog_coverage", "buffer_coverage", "temporal_policy"))
    policy = performance["temporal_policy"]
    if (not isinstance(policy, Mapping) or policy.get("result_availability_proven") is not False
            or policy.get("estimated_end_is_confirmed_wall_clock") is not False):
        raise ValueError("Missing/incompatible historical availability policy.")
    _id(policy.get("buffer_seconds"), "buffer_seconds", nullable=False)
    for channel, observation in snapshot.observations.items():
        if (channel not in CHANNEL_ORIGINS or not isinstance(observation, HistoricalObservation)
                or observation.origin != CHANNEL_ORIGINS[channel]):
            raise ValueError("Unsupported historical channel or provenance.")
        values = observation.values
        if values is None:
            continue
        _lineage(values, context)
        for side in teams:
            field = f"{side.lower()}_team_id"
            if field in values:
                _team(side, values[field], context, teams)
            if channel == "pov":
                group = values.get(side)
                if isinstance(group, Mapping) and "team_id" in group:
                    _team(side, group["team_id"], context, teams)
        if channel in ("heroes", "spatial_global"):
            for row in values["players"]:
                _actor(row, context, context_players, indexed)
                if "team_id" in row:
                    _team(row["team"], row["team_id"], context, teams)
        elif channel == "pov_enemy_positions":
            for observer, rows in values.items():
                if observer not in teams:
                    raise ValueError("Unknown observer side.")
                for row in rows:
                    _actor(row, context, context_players, indexed, enemy=True)
                    if row.get("pov_team") != observer or row["enemy_team"] == observer:
                        raise ValueError("Enemy/observer side mismatch.")
    return context
