"""One historical post-draft X/y row; no export, fitting or outcome inference.

Game predictors reuse the timeline extractor's explicit numeric view allowlist.
Historical predictors reuse existing counts/weights, never IDs or coverage.
Team POV rows contain only that observer's game and historical team/player
sections. This is a historical scope, not evidence of LIVE availability.

An optional original OpenDota match payload supplies only y. Its canonical hash
must match the payload hash retained in the validated context cache. Missing
outcomes stay NULL; no compact winner, score, rating or final-statistic fallback.
Decimal values remain exact. This returns a structured prototype, not a fitted
model matrix. Multiple rows may share match_id: time/tick/view identify a row.
"""

from collections.abc import Mapping
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from typing import Literal

from app.analytics.featured_snapshot import PLAYER_METRICS, TEAM_METRICS, attach_historical_features
from app.analytics.historical_match_context import DEFAULT_CACHE_DIR
from app.analytics.historical_snapshot import HistoricalSnapshot
from app.analytics.snapshot_views import VIEWS, project_snapshot
from tools.extract_snapshot_features import FEATURES_BY_VIEW, extract_record


def _label(payload, context):
    if payload is None:
        return None, dict(status="NOT_PROVIDED", source=None, metadata_payload_sha256=None)
    if not isinstance(payload, Mapping):
        raise ValueError("Label source must be the original OpenDota match JSON or NULL.")
    if type(payload.get("match_id")) is not int or payload["match_id"] != context["match_id"]:
        raise ValueError("Label source match_id mismatch.")
    value = payload.get("radiant_win")
    if value is not None and type(value) is not bool:
        raise ValueError("radiant_win must be strictly boolean or NULL.")
    for side in ("radiant", "dire"):
        field = f"{side}_team_id"
        observed, known = payload.get(field), context[field]
        if observed is not None and (type(observed) is not int or observed < 0):
            raise ValueError(f"Invalid label source {field}.")
        if observed not in (None, 0) and known is not None and observed != known:
            raise ValueError(f"Label source {field} mismatch; Radiant/Dire cannot be swapped.")
    try:
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode()).hexdigest()
    except (TypeError, ValueError) as exc:
        raise ValueError("Label source must be the unchanged JSON payload.") from exc
    provenance = context["source_provenance"]
    if digest != provenance["metadata_payload_sha256"]:
        raise ValueError("Label source payload SHA mismatch with the confirmed context source.")
    return value, dict(status="AVAILABLE" if value is not None else "UNKNOWN_RESULT",
                       source="OPENDOTA_MATCH_JSON", metadata_payload_sha256=digest,
                       endpoint=provenance["endpoint"], path=provenance["metadata_path"])


def build_radiant_win_row(
    snapshot: HistoricalSnapshot, feature_record: Mapping, *,
    phase: Literal["POST_DRAFT"], view: str, requested_replay_tick: int,
    opendota_match: Mapping | None = None, cache_dir: str | Path = DEFAULT_CACHE_DIR,
) -> dict:
    """Build exactly one row, with separately whitelisted X, y and metadata.

    Tick is explicit because HistoricalSnapshot does not store the requested
    tick. Neither tick nor the phase is inferred from elapsed game seconds.
    The caller supplies a snapshot built as-of the requested time; the existing
    projection rechecks observation causality, origin and scope before extraction.
    Full OpenDota statistics are never copied into X or row metadata.
    """
    if phase != "POST_DRAFT":
        raise ValueError("An explicit POST_DRAFT historical phase is required.")
    if view not in VIEWS:
        raise ValueError("Choose an explicit historical observation view; LIVE is unsupported.")
    if type(requested_replay_tick) is not int or requested_replay_tick < 0:
        raise ValueError("Pass a confirmed nonnegative requested replay tick.")
    attached = attach_historical_features(snapshot, feature_record, phase=phase, cache_dir=cache_dir)
    state, features = attached.contextual_snapshot, attached.match_features
    projected = project_snapshot(state.snapshot, view, requested_replay_tick=requested_replay_tick)
    projected["replay_sha256"] = state.match_context["replay_sha256"]
    numeric = extract_record(projected)
    observer = VIEWS[view]
    sides = ("RADIANT", "DIRE") if observer is None else (observer,)
    players = sorted((p for p in features["player_features"] if p["team"] in sides),
                     key=lambda p: p["player_slot"])
    historical_teams, team_statuses = {}, {}
    for side in sides:
        historical_teams[side], team_statuses[side] = {}, {}
        for group, fields in TEAM_METRICS.items():
            row = features["team_features"][side][group]
            historical_teams[side][group] = {name: row[name] for name in fields if name != "status"}
            team_statuses[side][group] = row["status"]
    x = dict(
        game={name: numeric[name] for name in FEATURES_BY_VIEW[view]},
        historical=dict(teams=historical_teams, players=[
            {name: p[name] for name in PLAYER_METRICS if not name.endswith("status")} for p in players]),
    )
    y, label_metadata = _label(opendota_match, state.match_context)
    metadata = dict(
        match_id=features["match_id"], source=state.snapshot.match.source,
        replay_sha256=state.match_context["replay_sha256"], start_time=features["start_time"],
        game_time_seconds=state.snapshot.requested_game_time_seconds,
        requested_replay_tick=requested_replay_tick, view=view, phase=phase,
        provenance=deepcopy(features["provenance"]), context_provenance=features["context_provenance"],
        half_life_days=features["half_life_days"], historical_metadata=deepcopy(features["metadata"]),
        team_identity={side: features["team_features"][side]["team_id"] for side in sides},
        player_identity=[{name: p[name] for name in ("player_slot", "team", "team_id", "account_id", "hero_id")}
                         for p in players],
        availability=dict(
            observations={channel: {key: value for key, value in envelope.items() if key != "values"}
                          for channel, envelope in projected["observations"].items()},
            game_features={name: numeric[f"feature_status_{name}"] for name in FEATURES_BY_VIEW[view]},
            source_statuses=json.loads(numeric["source_statuses"]), teams=team_statuses,
            players=[{name: p[name] for name in ("status", "hero_status")} for p in players]),
        target="radiant_win", label=label_metadata,
        limitation="Observed historical sample; buffer does not prove wall-clock result availability or LIVE access.",
    )
    return dict(X=deepcopy(x), y=y, metadata=metadata)
