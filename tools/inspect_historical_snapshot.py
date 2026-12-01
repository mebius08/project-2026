"""Inspect one historical Dota 2 snapshot from existing local replay artifacts.

Run from the repository root with python -m tools.inspect_historical_snapshot.
This adapter loads observations only; selection belongs to HistoricalSnapshot.
"""

import argparse
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import sys

from app.analytics.historical_snapshot import (
    _elapsed_seconds, _seconds, prepare_historical_observations, select_historical_snapshot,
)
from app.analytics.snapshot_views import VIEWS, json_decimal, project_snapshot
from app.replay_snapshot_sources import MATCH_SOURCES, load_snapshot_sources


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_VIEW = "HISTORICAL_GLOBAL"


def _observation_metadata(observation: dict | None) -> dict | None:
    return None if observation is None else {key: observation[key] for key in (
        "origin", "status", "actual_game_time_seconds", "replay_tick", "age_seconds",
    )}


def _change_group(current: dict, baseline: dict | None, baseline_time: Decimal,
                  baseline_reason: str | None) -> tuple[str, dict]:
    """Calculate only from already-projected observations; never raw sources."""
    team = VIEWS.get(current.get("view", DEFAULT_VIEW))
    channel = "pov" if team else "economy"
    fields = (("visible_enemy_count", "own_team_spread", "nearest_visible_enemy_distance") if team else (
        "radiant_net_worth", "dire_net_worth", "radiant_total_xp", "dire_total_xp",
    ))
    now = current["observations"].get(channel)
    before = baseline["observations"].get(channel) if baseline is not None else None
    status = baseline_reason
    elapsed = None
    if status is None:
        if now is None or now["status"] != "AVAILABLE":
            status = "NO_CURRENT_OBSERVATION"
        elif before is None or before["status"] != "AVAILABLE":
            status = "NO_BASELINE_OBSERVATION"
        else:
            elapsed = _elapsed_seconds(now["actual_game_time_seconds"], before["actual_game_time_seconds"])
            if elapsed < 0:
                raise ValueError("Baseline observation is later than the current observation.")
            if (now["actual_game_time_seconds"], now["replay_tick"]) == (
                before["actual_game_time_seconds"], before["replay_tick"],
            ):
                status = "NO_NEW_OBSERVATION"

    def values(observation):
        if observation is None or observation["status"] != "AVAILABLE":
            return {}
        return observation["values"][team] if team else observation["values"]

    current_values, baseline_values = values(now), values(before)
    deltas, field_statuses = {}, {}
    for field in fields:
        a, b = current_values.get(field), baseline_values.get(field)
        field_status = status
        if field_status is None and (a is None or b is None):
            field_status = ("MISSING_BOTH_VALUES" if a is None and b is None else
                            "MISSING_CURRENT_VALUE" if a is None else "MISSING_BASELINE_VALUE")
        deltas[field] = _elapsed_seconds(_seconds(a), _seconds(b)) if field_status is None else None
        field_statuses[field] = field_status or "AVAILABLE"
    if team is None:
        a, b = deltas["radiant_net_worth"], deltas["dire_net_worth"]
        # Derived gap change = delta(Radiant NW) - delta(Dire NW).
        field = "radiant_minus_dire_net_worth"
        deltas[field] = _elapsed_seconds(a, b) if a is not None and b is not None else None
        field_statuses[field] = "AVAILABLE" if deltas[field] is not None else status or "MISSING_NET_WORTH_COMPONENT"
    if status is None:
        available = sum(value == "AVAILABLE" for value in field_statuses.values())
        status = "AVAILABLE" if available == len(field_statuses) else "PARTIAL" if available else "MISSING_VALUES"
    group = {
        "requested_current_time_seconds": current["requested_game_time_seconds"],
        "requested_baseline_time_seconds": baseline_time,
        "current_observation": _observation_metadata(now),
        "baseline_observation": _observation_metadata(before),
        "elapsed_game_time_seconds": elapsed, "status": status,
        "deltas": deltas, "field_statuses": field_statuses,
    }
    if team:
        group["pov_team"] = team
        for label, features in (("current", current_values), ("baseline", baseline_values)):
            group[f"{label}_feature_statuses"] = {field: features.get(field) for field in (
                "own_team_spread_status", "nearest_visible_enemy_status",
            )}
    return channel, group


def _resolve_baseline_boundary(time: Decimal, current_tick: int, economy: list[dict],
                               pov: list[dict], sources: dict) -> dict | None:
    """Resolve an actual past clock witness, with no interpolation or tick rate.

    Inputs have already passed match/SHA/source validation. Only witnesses at or
    before both bounds participate. Ambiguous pairs and clock inversions fail
    explicitly rather than choosing one source over another.
    """
    streams = (
        ("compact", ((row["actual_game_time_seconds"], row["replay_tick"]) for row in economy)),
        ("spatial", ((row["source_game_time_seconds"], row["replay_tick"]) for row in sources["spatial_records"])),
        ("pov", ((row["actual_game_time_seconds"], row["replay_tick"]) for row in pov)),
        ("enemy_observations", ((row["game_time_seconds"], row["replay_tick"]) for row in sources["enemy_records"])),
    )
    by_tick, by_time = {}, {}
    for source, pairs in streams:
        for observed, tick in pairs:
            observed = _seconds(Decimal(observed) if isinstance(observed, str) else observed)
            tick = int(tick) if isinstance(tick, str) else tick
            if isinstance(tick, bool) or not isinstance(tick, int) or tick < 0:
                raise ValueError(f"Invalid baseline replay tick in {source}.")
            if observed > time or tick > current_tick:
                continue
            if tick in by_tick and by_tick[tick][0] != observed:
                previous_time, previous_source = by_tick[tick]
                raise ValueError(f"Conflicting baseline clock at tick {tick}: "
                                 f"{previous_source} time {previous_time}, {source} time {observed}.")
            if observed in by_time and by_time[observed][0] != tick:
                previous_tick, previous_source = by_time[observed]
                raise ValueError(f"Conflicting baseline clock at time {observed}: "
                                 f"{previous_source} tick {previous_tick}, {source} tick {tick}.")
            by_tick.setdefault(tick, (observed, source))
            by_time.setdefault(observed, (tick, source))
    ordered = sorted(by_tick.items())
    for previous, current in zip(ordered, ordered[1:]):
        if previous[1][0] > current[1][0]:
            raise ValueError(f"Conflicting baseline clock ordering: {previous} then {current}.")
    if not ordered:
        return None
    tick, (observed, _) = max(ordered, key=lambda item: (item[1][0], item[0]))
    return {"actual_game_time_seconds": observed, "replay_tick": tick,
            "age_seconds": _elapsed_seconds(time, observed)}


def _lookback_changes(current: dict, lookback: Decimal, prepared,
                      economy: list[dict], pov: list[dict], sources: dict) -> dict:
    baseline_time = _elapsed_seconds(current["requested_game_time_seconds"], lookback)
    baseline, boundary, reason = None, None, None
    if baseline_time < 0:
        reason = "BASELINE_BEFORE_GAME_START"
    else:
        boundary = _resolve_baseline_boundary(
            baseline_time, current["requested_replay_tick"], economy, pov, sources,
        )
        if boundary is None:
            reason = "NO_PRECEDING_BASELINE_FRAME"
        else:
            snapshot = select_historical_snapshot(
                prepared, baseline_time, requested_replay_tick=boundary["replay_tick"],
            )
            baseline = project_snapshot(snapshot, current.get("view", DEFAULT_VIEW),
                                        requested_replay_tick=boundary["replay_tick"])
    channel, group = _change_group(current, baseline, baseline_time, reason)
    return {
        "lookback_seconds": lookback,
        "requested_current_time_seconds": current["requested_game_time_seconds"],
        "requested_baseline_time_seconds": baseline_time,
        "requested_current_replay_tick": current["requested_replay_tick"],
        "baseline_tick_boundary": boundary, "status": group["status"], "groups": {channel: group},
    }


def inspect_snapshot(match_id: str, at_seconds: Decimal, at_tick: int, *,
                     view: str = DEFAULT_VIEW, lookback_seconds: Decimal | None = None) -> dict:
    """Project current observations, optionally comparing with a confirmed past state."""
    if lookback_seconds is not None:
        lookback_seconds = _seconds(lookback_seconds)
        if lookback_seconds <= 0:
            raise ValueError("Lookback seconds must be positive.")
    if match_id not in MATCH_SOURCES:
        raise ValueError(f"Unsupported match ID {match_id}; supported: {', '.join(MATCH_SOURCES)}.")
    match, economy, pov, sources = load_snapshot_sources(
        ROOT, match_id, MATCH_SOURCES[match_id], check_clock=lookback_seconds is not None,
    )
    prepared = prepare_historical_observations(match, economy, pov, **sources)
    snapshot = select_historical_snapshot(prepared, at_seconds, requested_replay_tick=at_tick)
    payload = project_snapshot(snapshot, view, requested_replay_tick=at_tick)
    if lookback_seconds is not None:
        payload["changes"] = _lookback_changes(payload, lookback_seconds, prepared, economy, pov, sources)
    if view == DEFAULT_VIEW:
        payload.pop("view")  # Preserve the existing GLOBAL top-level JSON contract.
    return payload | {"replay_sha256": sources["replay_sha256"]}


def _time_argument(value: str) -> Decimal:
    try:
        time = Decimal(value)
    except InvalidOperation as error:
        raise argparse.ArgumentTypeError("Expected finite game seconds.") from error
    if not time.is_finite():
        raise argparse.ArgumentTypeError("Expected finite game seconds.")
    return time


def _lookback_argument(value: str) -> Decimal:
    time = _time_argument(value)
    if time <= 0:
        raise argparse.ArgumentTypeError("Lookback seconds must be positive.")
    return time


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--match-id", required=True, choices=tuple(MATCH_SOURCES))
    parser.add_argument("--at-seconds", required=True, type=_time_argument)
    parser.add_argument("--at-tick", required=True, type=int)
    parser.add_argument("--view", choices=tuple(VIEWS), default=DEFAULT_VIEW)
    parser.add_argument("--lookback-seconds", type=_lookback_argument)
    args = parser.parse_args(argv)
    if args.at_tick < 0:
        parser.error("--at-tick must be a nonnegative replay tick.")
    try:
        payload = inspect_snapshot(args.match_id, args.at_seconds, args.at_tick,
                                   view=args.view, lookback_seconds=args.lookback_seconds)
        output = json.dumps(payload, default=json_decimal, ensure_ascii=False, allow_nan=False, indent=2)
    except (OSError, ValueError, TypeError, KeyError, InvalidOperation) as error:
        print(f"Historical snapshot error: match {args.match_id}: {error}", file=sys.stderr)
        return 1
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
