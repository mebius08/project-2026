"""Extract explicit numeric features from historical snapshot timeline views.

FEATURES_BY_VIEW is the predictor allowlist. All other CSV columns are metadata,
including source/feature statuses and observation ages. Oracle and Team POV
features occupy disjoint columns. Inventory counts describe exported entries,
not unique item types, purchases or changes. No LIVE availability is implied.
Missing components invalidate an aggregate; they are never treated as zero.
"""

import argparse
from collections.abc import Sequence
import csv
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import sys
import tempfile

from app.analytics.historical_snapshot import (
    CHANNEL_ORIGINS, TEAMS, HistoricalObservation, HistoricalSnapshot, MatchIdentity, _sha256,
)
from app.analytics.snapshot_features import FEATURES, FEATURES_BY_VIEW, _integer, _numeric, extract_projected_features
from app.analytics.snapshot_views import (
    ECONOMY_FIELDS, ENEMY_FIELDS, HERO_FIELDS, POV_FIELDS,
    SPATIAL_FIELDS, SPATIAL_REQUIRED, STRING_FIELDS, VIEWS, project_snapshot,
)
from app.replay_trajectory import _reject_non_finite_constant, _unique_json_object


ENVELOPE = ("origin", "status", "actual_game_time_seconds", "replay_tick", "age_seconds", "values")
METADATA = (
    "source", "source_match_id", "replay_sha256", "requested_game_time_seconds", "requested_replay_tick",
    "view", "provenance", "source_statuses",
    *(f"{channel}_{field}" for channel in CHANNEL_ORIGINS for field in ENVELOPE if field != "values"),
    *(f"feature_status_{feature}" for feature in FEATURES),
)
COLUMNS = (*METADATA, *FEATURES)


def _fields(data, allowed, *, required=None):
    required = allowed if required is None else required
    if not isinstance(data, dict) or set(data) - set(allowed) or set(required) - set(data):
        raise ValueError("Payload contradicts the explicit field allowlist.")
    return {key: value if key in STRING_FIELDS or key.endswith("_status") or key == "match_id" else _numeric(value)
            for key, value in data.items()}


def _decode_payload(channel, values, team):
    if values is None:
        return None
    if channel == "economy":
        return _fields(values, ECONOMY_FIELDS)
    if channel in ("heroes", "spatial_global"):
        allowed = {"players"} | ({"replay_sha256"} if channel == "spatial_global" else set())
        if not isinstance(values, dict) or set(values) - allowed or not isinstance(values.get("players"), list):
            raise ValueError("Expected an explicit hero/position player list.")
        players = []
        for player in values["players"]:
            if channel == "spatial_global":
                players.append(_fields(player, SPATIAL_FIELDS, required=SPATIAL_REQUIRED))
            else:
                if not isinstance(player, dict) or "items" not in player:
                    raise ValueError("Hero inventory must be explicit, including NULL.")
                copied = _fields({key: value for key, value in player.items() if key != "items"}, HERO_FIELDS)
                items = player["items"]
                if items is not None and not isinstance(items, list):
                    raise ValueError("Hero inventory must be a list or NULL.")
                copied["items"] = None if items is None else [_fields(item, ("inventory_slot", "item_name")) for item in items]
                players.append(copied)
        return {key: value for key, value in values.items() if key != "players"} | {"players": players}
    if not isinstance(values, dict) or set(values) != ({team} if team else set(TEAMS)):
        raise ValueError("Team payload contains the wrong observer or an opposite-team observation.")
    if channel == "pov":
        return {own: _fields(features, POV_FIELDS) for own, features in values.items()}
    if any(not isinstance(enemies, list) for enemies in values.values()):
        raise ValueError("Enemy observations must be lists.")
    return {own: [_fields(enemy, ENEMY_FIELDS) for enemy in enemies] for own, enemies in values.items()}


def _validated(record):
    expected = {"match", "replay_sha256", "requested_game_time_seconds", "requested_replay_tick",
                "snapshot_kind", "view", "observations"}
    if not isinstance(record, dict) or set(record) != expected or record["view"] not in VIEWS:
        raise ValueError("Expected the exact historical timeline contract and a known view.")
    if not isinstance(record["match"], dict) or set(record["match"]) != {"source", "source_match_id"}:
        raise ValueError("Missing explicit match identity.")
    match = MatchIdentity(**record["match"])
    sha = _sha256(record["replay_sha256"])
    time = _numeric(record["requested_game_time_seconds"])
    if time is None:
        raise ValueError("Requested time cannot be NULL.")
    time, tick = Decimal(time), _integer(record["requested_replay_tick"])
    view, observations = record["view"], record["observations"]
    team = VIEWS[view]
    allowed = {"pov", "pov_enemy_positions"} if team else set(CHANNEL_ORIGINS)
    if not isinstance(observations, dict) or set(observations) - allowed:
        raise ValueError("Observation channels violate the requested information scope.")
    typed = {}
    for channel, observation in observations.items():
        if not isinstance(observation, dict) or set(observation) != set(ENVELOPE):
            raise ValueError("Invalid observation envelope.")
        fields = dict(observation)
        for field in ("actual_game_time_seconds", "age_seconds"):
            number = _numeric(fields[field])
            fields[field] = Decimal(number) if number is not None else None
        fields["replay_tick"] = None if fields["replay_tick"] is None else _integer(fields["replay_tick"])
        fields["values"] = _decode_payload(channel, fields["values"], team)
        typed[channel] = HistoricalObservation(**fields)
    snapshot = HistoricalSnapshot(match, time, typed, record["snapshot_kind"])
    # Reuse existing provenance, as-of, last-seen and safe-payload validation.
    return project_snapshot(snapshot, view, requested_replay_tick=tick) | {"replay_sha256": sha}


def extract_record(raw: dict) -> dict:
    record = _validated(raw)
    features, statuses, source_statuses = extract_projected_features(record)
    view, observations = record["view"], record["observations"]
    row = dict.fromkeys(COLUMNS)
    row.update(record["match"], replay_sha256=record["replay_sha256"], view=view,
               requested_game_time_seconds=record["requested_game_time_seconds"],
               requested_replay_tick=record["requested_replay_tick"],
               provenance="HISTORICAL_TEAM_POV" if VIEWS[view] else "HISTORICAL_ORACLE")
    for feature in FEATURES:
        row[f"feature_status_{feature}"] = statuses.get(feature, "NOT_IN_VIEW")
    for channel in CHANNEL_ORIGINS:
        observation = observations.get(channel)
        for field in ENVELOPE[:-1]:
            row[f"{channel}_{field}"] = observation[field] if observation else ("CHANNEL_ABSENT" if field == "status" else None)
    row["source_statuses"] = json.dumps(source_statuses, sort_keys=True, separators=(",", ":"))
    return row | features


def _coverage(rows):
    return {view: dict(rows=sum(row["view"] == view for row in rows), features={feature: dict(
        filled=sum(row["view"] == view and row[feature] is not None for row in rows),
        null=sum(row["view"] == view and row[feature] is None for row in rows),
    ) for feature in FEATURES}) for view in VIEWS}


def extract_features(timeline: Path, out: Path | None = None) -> dict:
    if out is not None and out.resolve() == timeline.resolve():
        raise ValueError("Output must not overwrite the source timeline.")
    rows, identities, lineages, replay_matches = [], set(), {}, {}
    with timeline.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                raw = json.loads(line, parse_float=Decimal, parse_constant=_reject_non_finite_constant,
                                 object_pairs_hook=_unique_json_object)
                row = extract_record(raw)
                match = (row["source"], row["source_match_id"])
                sha = row["replay_sha256"]
                if lineages.setdefault(match, sha) != sha or replay_matches.setdefault(sha, match) != match:
                    raise ValueError("Conflicting match/replay identity.")
                identity = (*match, row["requested_game_time_seconds"], row["requested_replay_tick"], row["view"])
                if identity in identities:
                    raise ValueError("Duplicate match/time/tick/view identity.")
                identities.add(identity)
                rows.append(row)
            except (ValueError, TypeError, KeyError, InvalidOperation) as error:
                raise ValueError(f"{timeline}:{line_number}: {error}") from error
    rows.sort(key=lambda row: (row["source"], row["source_match_id"], row["requested_game_time_seconds"],
                               row["requested_replay_tick"], tuple(VIEWS).index(row["view"])))
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=out.parent,
                                             prefix=f".{out.name}.", delete=False) as stream:
                temporary = Path(stream.name)
                writer = csv.DictWriter(stream, fieldnames=COLUMNS, lineterminator="\n")
                writer.writeheader()
                writer.writerows(rows)
            os.replace(temporary, out)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return dict(rows=len(rows), mode="EXPORTED" if out is not None else "DRY_RUN", coverage=_coverage(rows),
                features_by_view=FEATURES_BY_VIEW, metadata_columns=METADATA,
                matches={f"{source}/{mid}": _coverage([row for row in rows if (row["source"], row["source_match_id"]) == (source, mid)])
                         for source, mid in sorted(lineages)})


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeline", type=Path, required=True)
    parser.add_argument("--out", type=Path, help="Explicit CSV destination; omission performs a read-only dry-run.")
    args = parser.parse_args(argv)
    try:
        report = extract_features(args.timeline, args.out)
        print(f"{report['mode']}: rows={report['rows']}; matches={len(report['matches'])}; out={args.out}")
        print("Numeric predictors use FEATURES_BY_VIEW only; all other columns are metadata.")
        print("Coverage cells are filled/NULL; GLOBAL | RADIANT_POV | DIRE_POV.")
        for label, coverage in (("ALL", report["coverage"]), *report["matches"].items()):
            print(f"\n{label}; rows by view: " + ", ".join(str(coverage[view]["rows"]) for view in VIEWS))
            for feature in FEATURES:
                print(feature + " | " + " | ".join(f"{coverage[view]['features'][feature]['filled']}/{coverage[view]['features'][feature]['null']}" for view in VIEWS))
    except (OSError, ValueError, TypeError, KeyError, InvalidOperation) as error:
        print(f"Snapshot feature extraction failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
