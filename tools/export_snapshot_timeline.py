"""Export historical observation timelines from the four confirmed local replays.

Dry-run is the default. Each paired POV anchor produces GLOBAL, RADIANT_POV and
DIRE_POV via the existing builder/projection. No targets, predictions or new
features are added, and no historical source is claimed available LIVE.
"""

import argparse
from collections.abc import Iterator, Sequence
from contextlib import ExitStack
from decimal import Decimal, InvalidOperation, localcontext
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import TextIO

from app.analytics.historical_snapshot import (
    CHANNEL_ORIGINS, TEAMS, MatchIdentity, _row_time_tick,
    prepare_historical_observations, select_historical_snapshot,
)
from app.analytics.snapshot_views import VIEWS, json_decimal, project_snapshot
from app.replay_snapshot_sources import MATCH_SOURCES, load_snapshot_sources


ROOT = Path(__file__).resolve().parents[1]


def _paired_anchors(match: MatchIdentity, pov: list[dict]) -> list[tuple[Decimal, int]]:
    frames = {}
    for row in pov:
        time, tick = _row_time_tick(row, match)
        team = row["pov_team"]
        observed, teams = frames.setdefault(tick, (time, set()))
        if team not in TEAMS or team in teams or time != observed:
            raise ValueError(f"Match {match.source_match_id}: duplicate or inconsistent POV anchor {tick}.")
        teams.add(team)
    if not frames or any(teams != set(TEAMS) for _, teams in frames.values()):
        raise ValueError(f"Match {match.source_match_id}: anchors require complete Radiant/Dire pairs.")
    return sorted((time, tick) for tick, (time, _) in frames.items())


def iter_timeline_records() -> Iterator[dict]:
    """Build once per exact anchor; project all views without rereading sources."""
    replay_matches = {}
    for match_id in sorted(MATCH_SOURCES, key=int):
        match, economy, pov, sources = load_snapshot_sources(ROOT, match_id, MATCH_SOURCES[match_id])
        sha = sources["replay_sha256"]
        prepared = prepare_historical_observations(match, economy, pov, **sources)
        if replay_matches.setdefault(sha, match_id) != match_id:
            raise ValueError("A replay SHA is shared by different match IDs.")
        for time, tick in _paired_anchors(match, pov):
            try:
                snapshot = select_historical_snapshot(prepared, time, requested_replay_tick=tick)
                for view in VIEWS:
                    # Projection validates every present observation's time/tick,
                    # age, provenance and payload; Team POV filtering stays there.
                    payload = project_snapshot(snapshot, view, requested_replay_tick=tick)
                    yield payload | {"replay_sha256": sha}
            except (ValueError, TypeError, KeyError, InvalidOperation) as error:
                raise ValueError(f"Match {match_id}, anchor {time}/{tick}: {error}") from error


def _counts() -> dict:
    return dict(
        anchors=0, records_by_view={view: 0 for view in VIEWS},
        channel_statuses={channel: {"AVAILABLE": 0, "NO_PRECEDING_SNAPSHOT": 0} for channel in CHANNEL_ORIGINS},
        ages={channel: [] for channel in ("economy", "pov")},
    )


def _freshness(ages: list[Decimal]) -> dict:
    ordered = sorted(ages)
    median = None
    if ordered:
        low, high = ordered[(len(ordered) - 1) // 2], ordered[len(ordered) // 2]
        with localcontext() as context:
            context.prec = max(low.adjusted(), high.adjusted()) - min(
                low.as_tuple().exponent, high.as_tuple().exponent,
            ) + 3
            median = (low + high) / 2
    return dict(observations=len(ages), min_age_seconds=min(ages, default=None),
                median_age_seconds=median, max_age_seconds=max(ages, default=None))


def _summary(counts: dict) -> dict:
    return dict(
        anchors=counts["anchors"], records=sum(counts["records_by_view"].values()),
        records_by_view=counts["records_by_view"], channel_statuses=counts["channel_statuses"],
        freshness={channel: _freshness(ages) for channel, ages in counts["ages"].items()},
    )


def _run(stream: TextIO | None) -> dict:
    overall, matches, identities = _counts(), {}, set()
    for payload in iter_timeline_records():
        mid, view = payload["match"]["source_match_id"], payload["view"]
        identity = (mid, payload["requested_game_time_seconds"], payload["requested_replay_tick"], view)
        if identity in identities:
            raise ValueError(f"Duplicate timeline identity: {identity}")
        identities.add(identity)
        match_counts = matches.setdefault(mid, _counts())
        for counts in (overall, match_counts):
            counts["records_by_view"][view] += 1
            if VIEWS[view] is None:
                if set(payload["observations"]) != set(CHANNEL_ORIGINS):
                    raise ValueError("GLOBAL timeline requires all five observation channels.")
                counts["anchors"] += 1
                for channel, observation in payload["observations"].items():
                    counts["channel_statuses"][channel][observation["status"]] += 1
                    if channel in counts["ages"] and observation["status"] == "AVAILABLE":
                        counts["ages"][channel].append(observation["age_seconds"])
        # Dry-run also validates JSON serialization, without creating any file.
        line = json.dumps(payload, default=json_decimal, ensure_ascii=False,
                          allow_nan=False, sort_keys=True, separators=(",", ":"))
        if stream is not None:
            stream.write(line + "\n")
    return dict(
        **_summary(overall), match_count=len(matches),
        matches=[dict(match_id=mid, **_summary(counts)) for mid, counts in matches.items()],
        coverage_note="Channel coverage counts each GLOBAL anchor once. Oracle channels excluded from Team POV are not missing observations.",
    )


def export_timeline(out: Path | None = None) -> dict:
    """Dry-run without writes, or atomically publish one explicitly named JSONL."""
    protected = {(ROOT / path).resolve() for paths in MATCH_SOURCES.values() for path in paths}
    if out is not None and out.resolve() in protected:
        raise ValueError("Output must not overwrite a source artifact.")
    temporary = None
    try:
        with ExitStack() as stack:
            stream = None
            if out is not None:
                out.parent.mkdir(parents=True, exist_ok=True)
                stream = stack.enter_context(tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", newline="", dir=out.parent,
                    prefix=f".{out.name}.", delete=False,
                ))
                temporary = Path(stream.name)
            report = _run(stream)
        if out is not None:
            os.replace(temporary, out)
        return report | {"mode": "EXPORTED" if out is not None else "DRY_RUN", "out": str(out) if out is not None else None}
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="Explicit JSONL destination; omission performs a read-only dry-run.")
    args = parser.parse_args(argv)
    try:
        report = export_timeline(args.out)
        print(json.dumps(report, default=json_decimal, ensure_ascii=False, allow_nan=False, indent=2))
    except (OSError, ValueError, TypeError, KeyError, InvalidOperation) as error:
        print(f"Historical timeline error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
