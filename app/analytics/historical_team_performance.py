"""Read-only historical team results from supplied opendota_pro_matches rows.

Completion is the catalog-derived start_time + duration_seconds boundary, not
an independently observed wall-clock end timestamp or result-publication time.
Prior results must also clear the availability buffer. Decay age is measured
from the estimated completion, unlike the start-based experience counts.
"""

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
import math

from app.analytics.historical_experience import HALF_LIFE_DAYS, HALF_LIFE_SECONDS


SOURCE = "opendota/proMatches"
DEFAULT_BUFFER_SECONDS = 86400
FIELDS = ("source", "start_time", "duration_seconds", "radiant_team_id", "dire_team_id", "radiant_win")
EXCLUSIONS = (
    "target_match", "unknown_match_id", "unknown_source", "unknown_start_time",
    "unknown_duration", "not_started_before_target", "not_completed_before_target",
    "within_buffer", "unknown_team_id", "unknown_result",
)


def _positive(value, name):
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a nonnegative integer or NULL.")
    return value or None  # Source zero IDs/times and zero duration cannot prove completion.


def _features(target, contributions, coverage):
    teams = {}
    for side in ("RADIANT", "DIRE"):
        team_id = target[f"{side.lower()}_team_id"]
        status = ("UNKNOWN_TARGET_START_TIME" if target["start_time"] is None else
                  "UNKNOWN_TEAM_ID" if team_id is None else None)
        if status is not None:
            stats = dict(prior_match_count=None, wins=None, losses=None,
                         weighted_wins=None, weighted_matches=None, weighted_win_fraction=None)
        else:
            observations = contributions.get(team_id, ())
            wins = sum(won for _, won in observations)
            weighted = math.fsum(weight for weight, _ in observations)
            weighted_wins = math.fsum(weight for weight, won in observations if won)
            stats = dict(prior_match_count=len(observations), wins=wins,
                         losses=len(observations)-wins, weighted_wins=weighted_wins,
                         weighted_matches=weighted,
                         weighted_win_fraction=weighted_wins/weighted if weighted else None)
            status = "NO_OBSERVED_HISTORY" if not observations else "AVAILABLE" if weighted else "NO_EFFECTIVE_WEIGHT"
        teams[side] = dict(team_id=team_id, status=status, **stats)
    return dict(match_id=target["match_id"], start_time=target["start_time"],
                provenance="HISTORICAL_OPENDOTA_TEAM_PERFORMANCE", source=SOURCE,
                half_life_days=HALF_LIFE_DAYS, decay_reference="CATALOG_COMPLETION_TIME",
                completion_time_basis="start_time + duration_seconds", coverage=coverage, teams=teams)


def _outside_result_buffer(end, cutoff, buffer_seconds):
    return end + buffer_seconds < cutoff


def _check_catalog_context(row, context):
    match_id = row["match_id"]
    if context["match_id"] != match_id:
        raise ValueError(f"OpenDota context match_id mismatch: {match_id}")
    for field in ("start_time", "radiant_team_id", "dire_team_id"):
        observed = _positive(context[field], field)
        if observed is not None and observed != row[field]:
            raise ValueError(f"OpenDota context {field} mismatch: {match_id}")


def _historical_results(
    target, history, *, buffer_seconds=DEFAULT_BUFFER_SECONDS, include_unresolved=False,
):
    """Validate catalog identity and time before admitting a historical map.

    Participation and lineup callers can include maps with an unresolved result.
    """
    if type(buffer_seconds) is not int or buffer_seconds <= 0:
        raise ValueError("Time buffer must be positive seconds")
    if not isinstance(target, Mapping):
        raise ValueError("Target must be match metadata.")
    current = {field: _positive(target.get(field), field) for field in (
        "match_id", "start_time", "radiant_team_id", "dire_team_id",
    )}
    if current["match_id"] is None:
        raise ValueError("A confirmed target match_id is required.")
    if current["radiant_team_id"] is not None and current["radiant_team_id"] == current["dire_team_id"]:
        raise ValueError("Opposing target team IDs must differ.")
    coverage = dict(scope="SUPPLIED_PROFESSIONAL_CATALOG_SAMPLE", complete_career_history=False,
        team_id_is_fixed_roster=False, history_evaluated=current["start_time"] is not None,
        limitation="Available professional catalog only; neither full career nor LIVE publication coverage is established.",
        input_rows=None, unique_history_matches=None, duplicate_rows=None,
        eligible_completed_matches=None, eligible_relevant_matches=None,
        excluded=dict.fromkeys(EXCLUSIONS))
    results = []
    if current["start_time"] is None:
        return current, results, coverage

    excluded, unique, duplicates, input_rows = Counter(), {}, 0, 0
    for row in history:
        input_rows += 1
        if not isinstance(row, Mapping):
            raise ValueError("History must contain catalog row mappings.")
        mid = _positive(row.get("match_id"), "match_id")
        if mid is None:
            excluded["unknown_match_id"] += 1
            continue
        if mid == current["match_id"]:
            excluded["target_match"] += 1
            continue  # Never inspect the target's outcome, even in the history iterable.
        selected = {"match_id": mid, **{field: row.get(field) for field in FIELDS}}
        if mid in unique:
            if any(type(unique[mid][field]) is not type(selected[field])
                   or unique[mid][field] != selected[field] for field in FIELDS):
                raise ValueError(f"Conflicting historical match_id: {mid}.")
            duplicates += 1
        else:
            unique[mid] = selected
    relevant = 0
    target_ids = (current["radiant_team_id"], current["dire_team_id"])
    for mid, row in sorted(unique.items()):
        if row["source"] is None:
            excluded["unknown_source"] += 1
            continue
        if row["source"] != SOURCE:
            raise ValueError(f"Unsupported historical source for match {mid}.")
        start = _positive(row["start_time"], "start_time")
        duration = _positive(row["duration_seconds"], "duration_seconds")
        if start is None:
            excluded["unknown_start_time"] += 1
            continue
        if duration is None:
            excluded["unknown_duration"] += 1
            continue
        end = start + duration
        if start >= current["start_time"]:
            excluded["not_started_before_target"] += 1
            continue
        if end >= current["start_time"]:
            excluded["not_completed_before_target"] += 1
            continue
        if not _outside_result_buffer(end, current["start_time"], buffer_seconds):
            excluded["within_buffer"] += 1
            continue
        radiant, dire = (_positive(row[f"{side}_team_id"], f"{side}_team_id")
                         for side in ("radiant", "dire"))
        if radiant is None or dire is None:
            excluded["unknown_team_id"] += 1
            continue
        if radiant == dire:
            raise ValueError(f"Identical opposing team IDs in match {mid}.")
        won = row["radiant_win"]
        if won is None and not include_unresolved:
            excluded["unknown_result"] += 1
            continue
        if won is not None and type(won) is not bool:
            raise ValueError(f"radiant_win must be boolean or NULL in match {mid}.")
        weight = math.exp2(-(current["start_time"] - end) / HALF_LIFE_SECONDS)
        results.append((row, weight))
        relevant += radiant in target_ids or dire in target_ids
    coverage.update(input_rows=input_rows, unique_history_matches=len(unique), duplicate_rows=duplicates,
                    eligible_completed_matches=len(results), eligible_relevant_matches=relevant,
                    excluded={reason: excluded[reason] for reason in EXCLUSIONS})
    return current, results, coverage


def build_historical_team_performance(
    target: Mapping, history: Iterable[Mapping], *, buffer_seconds: int = DEFAULT_BUFFER_SECONDS,
) -> dict:
    """Summarize catalog results for both target teams, without I/O.

    The availability buffer applies here even to unfiltered history. The
    existing exporter can supply its explicitly configured positive buffer.
    """
    current, results, coverage = _historical_results(
        target, history, buffer_seconds=buffer_seconds,
    )
    target_ids = (current["radiant_team_id"], current["dire_team_id"])
    contributions = defaultdict(list)
    for row, weight in results:
        won = row["radiant_win"]
        for team_id, winner in ((row["radiant_team_id"], won), (row["dire_team_id"], not won)):
            if team_id in target_ids:
                contributions[team_id].append((weight, winner))
    return _features(current, contributions, coverage)


def _regularize_strength(raw, weight, *, neutral, shrinkage):
    if weight <= 0:
        return neutral
    fraction = weight / (weight + shrinkage)
    return max(-1.0, min(1.0, neutral * (1 - fraction) + raw * fraction))


def _strength_for_results(
    results, strengths, *, neutral=0.0, shrinkage=5.0, opponent_factor=0.5,
):
    total_weight = total_score = 0.0
    for opponent, won, weight in results:
        score = 0.5 if won else -0.5
        total_score += weight * (score + opponent_factor * strengths.get(opponent, neutral))
        total_weight += weight
    if total_weight <= 0:
        return neutral
    return _regularize_strength(total_score / total_weight, total_weight,
                                neutral=neutral, shrinkage=shrinkage)


def _iterate_strengths(
    team_results, weighted_summaries, *, iterations=4, neutral_rate=0.5,
    neutral=0.0, shrinkage=5.0, opponent_factor=0.5,
):
    strengths = {
        team: _regularize_strength(2 * (rate - neutral_rate), weight,
                                   neutral=neutral, shrinkage=shrinkage)
        for team, (rate, weight) in weighted_summaries.items()
    }
    for _ in range(iterations):
        strengths = {
            team: _strength_for_results(results, strengths, neutral=neutral,
                                        shrinkage=shrinkage, opponent_factor=opponent_factor)
            for team, results in team_results.items()
        }
    return strengths


def build_historical_opponent_strength(target: Mapping, history: Iterable[Mapping]) -> dict:
    """Compute four rounds of opponent adjustment on the available OpenDota sample.

    The availability buffer follows estimated completion and does not prove
    when a past result was published.
    """
    current, results, coverage = _historical_results(target, history)
    graph = defaultdict(list)
    for row, weight in results:
        radiant, dire, won = row["radiant_team_id"], row["dire_team_id"], row["radiant_win"]
        graph[radiant].append((dire, won, weight))
        graph[dire].append((radiant, not won, weight))
    summaries = {}
    for team_id, observations in graph.items():
        weight = math.fsum(weight for _, _, weight in observations)
        wins = math.fsum(weight for _, won, weight in observations if won)
        summaries[team_id] = (wins / weight if weight else 0.5, weight)
    strengths = _iterate_strengths(graph, summaries)
    teams = {}
    for side in ("RADIANT", "DIRE"):
        team_id = current[f"{side.lower()}_team_id"]
        if current["start_time"] is None or team_id is None:
            status = "UNKNOWN_TARGET_START_TIME" if current["start_time"] is None else "UNKNOWN_TEAM_ID"
            teams[side] = dict(team_id=team_id, strength=None, weighted_matches=None, status=status)
        else:
            weight = summaries.get(team_id, (0.5, 0.0))[1]
            status = "AVAILABLE" if weight else "NO_EFFECTIVE_WEIGHT" if team_id in graph else "NO_OBSERVED_HISTORY"
            teams[side] = dict(team_id=team_id, strength=strengths.get(team_id, 0.0),
                               weighted_matches=weight, status=status)
    return dict(match_id=current["match_id"], start_time=current["start_time"],
                source=SOURCE, half_life_days=HALF_LIFE_DAYS,
                result_buffer_seconds=DEFAULT_BUFFER_SECONDS, coverage=coverage, teams=teams)
