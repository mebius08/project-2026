"""Export match-level experience, results, draft and roster history. Default: dry-run."""

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import sys
import tempfile

import psycopg
from psycopg.rows import dict_row

from app.analytics.featured_snapshot import PLAYER_METRICS, TEAM_METRICS
from app.analytics.historical_draft import build_historical_draft_statistics
from app.analytics.historical_experience import build_historical_experience
from app.analytics.historical_match_context import DEFAULT_CACHE_DIR, _match_id, load_historical_match_context
from app.analytics.historical_player_roster import build_historical_player_roster_features
from app.analytics.historical_team_performance import (
    DEFAULT_BUFFER_SECONDS, FIELDS, SOURCE, _positive,
    build_historical_opponent_strength, build_historical_team_performance,
    confirmed_historical_results, prepare_historical_results,
)
from app.storage.postgres import postgres_connection_options_from_env


OUTPUT = Path(__file__).resolve().parents[1] / "tools/replay_probe/output"
CHECKPOINT = OUTPUT / "target-replays/manifest.json"
COLUMNS = ("match_id", *FIELDS)
QUERY = f"SELECT {', '.join(COLUMNS)} FROM public.opendota_pro_matches ORDER BY match_id"
PERFORMANCE_METADATA = ("source", "completion_time_basis", "decay_reference", "coverage")
PLAYER_FIELDS = ("player_slot", "team", "account_id", "hero_id", *PLAYER_METRICS)
TEMPORAL_POLICY = dict(
    buffer_seconds=DEFAULT_BUFFER_SECONDS,
    eligibility="start_time + duration_seconds + buffer_seconds < target_start_time",
    time_origin="OpenDota catalog start_time and duration_seconds",
    estimated_end_is_confirmed_wall_clock=False, result_availability_proven=False,
    limitation="Pauses and publication delays are not measured; buffer is conservative, not proof.",
)


def load_contexts(cache_dir):
    """Use the whole local context sample for start-based experience."""
    if not cache_dir.is_dir():
        raise ValueError(f"Context cache directory does not exist: {cache_dir}")
    contexts = {}
    for path in sorted(cache_dir.glob("*.context.json")):
        mid = _match_id(path.name.removesuffix(".context.json"))
        if path.name != f"{mid}.context.json" or mid in contexts:
            raise ValueError(f"Duplicate/noncanonical context identity: {path.name}")
        try:
            contexts[mid] = load_historical_match_context(mid, cache_dir=cache_dir)
        except ValueError as exc:
            raise ValueError(f"{path.name}: {exc}") from exc
    return contexts


def _unique_json_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"Duplicate checkpoint JSON key: {key}")
        value[key] = item
    return value


def load_targets(checkpoint, contexts, *, match_ids=None, limit=None):
    state = json.loads(checkpoint.read_text(encoding="utf-8"), object_pairs_hook=_unique_json_object)
    if not isinstance(state, dict) or not isinstance(state.get("matches"), dict):
        raise ValueError("Invalid checkpoint match list")
    targets = set()
    for key, entry in state["matches"].items():
        if entry["status"] != "PARSE_OK":
            continue
        mid = _match_id(entry["match_id"])
        if key != str(mid):
            raise ValueError(f"Checkpoint match identity mismatch: {key}")
        if mid not in contexts:
            raise ValueError(f"Missing PARSE_OK context: {mid}")
        expected_sha = entry.get("dem_sha256")
        if not isinstance(expected_sha, str) or contexts[mid]["replay_sha256"].lower() != expected_sha.lower():
            raise ValueError(f"Checkpoint/context replay SHA mismatch: {mid}")
        targets.add(mid)
    if match_ids is not None:
        requested = set(match_ids)
        if requested - targets:
            raise ValueError(f"Target IDs without a PARSE_OK context: {sorted(requested - targets)}")
        targets = requested
    if not targets:
        raise ValueError("No PARSE_OK target contexts found")
    ordered = sorted(targets, key=lambda mid: (
        contexts[mid]["start_time"] is None, contexts[mid]["start_time"] or 0, mid,
    ))
    return ordered[:limit]


def read_catalog():
    with psycopg.connect(**postgres_connection_options_from_env(), row_factory=dict_row,
                         connect_timeout=5,
                         options="-c default_transaction_read_only=on -c statement_timeout=30000") as connection:
        return connection.execute(QUERY).fetchall()


def catalog_coverage(rows):
    unique, duplicates = {}, 0
    for row in rows:
        mid = _positive(row.get("match_id"), "match_id")
        if mid is None:
            raise ValueError("Catalog row has no confirmed match_id")
        selected = {field: row.get(field) for field in COLUMNS}
        if mid in unique:
            if any(type(unique[mid][k]) is not type(selected[k]) or unique[mid][k] != selected[k]
                   for k in COLUMNS):
                raise ValueError(f"Conflicting catalog match_id: {mid}")
            duplicates += 1
        else:
            unique[mid] = selected
    fields = {name: Counter(known=0, null=0, zero_unknown=0) for name in (
        "start_time", "duration_seconds", "radiant_team_id", "dire_team_id", "radiant_win",
    )}
    complete = wins = losses = unknown_source = 0
    for row in unique.values():
        valid = row["source"] == SOURCE
        unknown_source += not valid
        for name, counts in fields.items():
            value = row[name]
            if name == "radiant_win":
                if value is not None and type(value) is not bool:
                    raise ValueError(f"Invalid radiant_win in match {row['match_id']}")
                known = value is not None
            else:
                known = _positive(value, name) is not None
            counts["null" if value is None else "known" if known else "zero_unknown"] += 1
            valid = valid and known
        if row["radiant_team_id"] is not None and row["radiant_team_id"] == row["dire_team_id"]:
            valid = False
        complete += valid
        wins += row["radiant_win"] is True
        losses += row["radiant_win"] is False
    summary = dict(rows_read=len(rows), unique_matches=len(unique), duplicate_rows=duplicates,
                   fields={k: dict(v) for k, v in fields.items()}, usable_result_records=complete,
                   radiant_win_true=wins, radiant_win_false=losses, unconfirmed_source_records=unknown_source)
    return unique, summary


def result_coverage(coverage):
    """Report time exclusions separately from coverage of the time-eligible sample."""
    groups = dict(target_match=("target_match",), unknown_timing=("unknown_start_time", "unknown_duration"),
                  estimated_end_not_before_target=("not_started_before_target", "not_completed_before_target"),
                  within_buffer=("within_buffer",))
    evaluated = coverage["history_evaluated"]
    excluded = coverage["excluded"]
    timing = {reason: sum(excluded[key] for key in keys) if evaluated else None for reason, keys in groups.items()}
    eligible = None
    if evaluated:
        eligible = coverage["unique_history_matches"] - sum(v for k, v in timing.items() if k != "target_match")
        coverage = dict(coverage, input_rows=eligible, unique_history_matches=eligible,
                        excluded=excluded | {key: 0 for keys in groups.values() for key in keys})
    return coverage, dict(evaluated=evaluated, time_eligible_records=eligible, excluded=timing)


def build_records(contexts, target_ids, catalog_rows):
    catalog, summary = catalog_coverage(catalog_rows)
    known_times = sum(row["start_time"] is not None for row in contexts.values())
    records = []
    for mid in target_ids:
        target = contexts[mid]
        stored = catalog.get(mid)
        if stored is not None:
            for field in ("start_time", "radiant_team_id", "dire_team_id"):
                if target[field] is not None and stored[field] not in (None, 0) and target[field] != stored[field]:
                    raise ValueError(f"Catalog/context {field} mismatch: {mid}")
        experience = build_historical_experience(mid, contexts, contexts=contexts)
        prepared = prepare_historical_results(target, catalog.values(), contexts)
        confirmed = confirmed_historical_results(prepared)
        performance = build_historical_team_performance(confirmed)
        performance["coverage"], filtering = result_coverage(performance["coverage"])
        strength = build_historical_opponent_strength(confirmed)
        draft = build_historical_draft_statistics(confirmed)
        roster = build_historical_player_roster_features(prepared)

        coverage = experience["coverage"]
        coverage.pop("prior_match_ids")
        coverage.update(available_context_matches=len(contexts), known_start_time_matches=known_times,
                        unknown_start_time_matches=len(contexts) - known_times)
        teams = {
            side: dict(team_id=target[f"{side.lower()}_team_id"],
                       experience={k: experience["teams"][side][k] for k in TEAM_METRICS["experience"]},
                       performance={k: performance["teams"][side][k] for k in TEAM_METRICS["performance"]},
                       opponent_strength={k: strength["teams"][side][k] for k in ("strength", "status")},
                       draft=None if draft["teams"] is None else draft["teams"][side],
                       roster={k: v for k, v in roster["teams"][side].items() if k != "team_id"})
            for side in ("RADIANT", "DIRE")
        }
        players = []
        for observed, results in zip(experience["players"], roster["players"], strict=True):
            player = {k: observed[k] for k in PLAYER_FIELDS}
            player["team_id"] = teams[player["team"]]["team_id"]
            players.append(dict(player, performance=results["performance"],
                                hero_performance=results["hero_performance"]))
        records.append(dict(
            match_id=mid, start_time=target["start_time"], replay_sha256=target["replay_sha256"],
            half_life_days=experience["half_life_days"], context_provenance=target["provenance"],
            provenance=dict(experience=experience["provenance"], performance=performance["provenance"]),
            team_features=teams,
            player_features=players,
            metadata=dict(
                experience=dict(status=experience["status"], coverage=coverage),
                performance=dict({k: performance[k] for k in PERFORMANCE_METADATA},
                                 catalog_coverage=summary, buffer_coverage=filtering, temporal_policy=TEMPORAL_POLICY.copy()),
                draft=dict(status=draft["status"], coverage=draft["coverage"]["drafts"]),
                player_roster=dict(eligible_completed_matches=roster["coverage"]["eligible_completed_matches"],
                                   coverage=roster["coverage"]["contexts"]),
            ),
        ))
    return records, summary


def output_path(path, cache_dir, checkpoint):
    destination = path.resolve()
    if (not destination.is_relative_to(OUTPUT.resolve()) or destination.is_relative_to(cache_dir.resolve())
            or destination.suffix != ".jsonl" or not destination.parent.is_dir()):
        raise ValueError("--out must be a .jsonl file in an existing replay output directory, outside the context cache")
    if destination == checkpoint.resolve() or destination.name.lower() in (
        "historical-experience.jsonl", "historical-team-performance.jsonl",
    ):
        raise ValueError("--out cannot overwrite the checkpoint or a previous intermediate export")
    if destination.exists():
        raise ValueError("--out must name a new file to preserve existing exports")
    return destination


def write_jsonl(path, records):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            for record in records:
                stream.write(json.dumps(record, sort_keys=True, separators=(",", ":"),
                                        ensure_ascii=False, allow_nan=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)  # Publish atomically without replacing a concurrently created export.
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", type=Path, default=CHECKPOINT)
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    parser.add_argument("--match-id", type=_match_id, action="append", help="Restrict targets; repeatable")
    parser.add_argument("--limit", type=int, help="Maximum targets, earliest known start_time first")
    parser.add_argument("--out", type=Path, help="Write the final JSONL to a new file; omitted for dry-run")
    args = parser.parse_args(argv)
    try:
        if args.limit is not None and args.limit <= 0:
            raise ValueError("--limit must be positive")
        destination = output_path(args.out, args.cache_dir, args.checkpoint) if args.out else None
        contexts = load_contexts(args.cache_dir)
        targets = load_targets(args.checkpoint, contexts, match_ids=args.match_id, limit=args.limit)
        records, summary = build_records(contexts, targets, read_catalog())
        if destination is not None:
            write_jsonl(destination, records)
        print(json.dumps(dict(mode="EXPORT" if destination else "DRY_RUN", target_matches=len(records),
            team_rows=2 * len(records), player_rows=sum(len(r["player_features"]) for r in records),
            available_context_matches=len(contexts), catalog_coverage=summary, buffer_seconds=DEFAULT_BUFFER_SECONDS,
            targets=[dict(match_id=r["match_id"],
                          eligible_prior_matches=r["metadata"]["experience"]["coverage"]["eligible_prior_matches"],
                          eligible_completed_matches=r["metadata"]["performance"]["coverage"]["eligible_completed_matches"],
                          buffer_coverage=r["metadata"]["performance"]["buffer_coverage"]) for r in records],
            out=str(destination) if destination else None), sort_keys=True))
        return 0
    except (ValueError, OSError, KeyError, TypeError, psycopg.Error) as exc:
        print(f"Historical feature export stopped: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
