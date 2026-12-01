"""Observed player results and lineups from replay-validated OpenDota contexts."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from itertools import combinations
import math
from pathlib import Path

from app.analytics.historical_experience import (
    HALF_LIFE_DAYS,
    _check_identities,
    _counts,
    _record_player_weight,
)
from app.analytics.historical_match_context import (
    DEFAULT_CACHE_DIR,
    load_historical_match_context,
)
from app.analytics.historical_team_performance import (
    DEFAULT_BUFFER_SECONDS,
    SOURCE,
    _check_catalog_context,
    _historical_results,
)


SIDES = ("RADIANT", "DIRE")


def _performance(key, start, played, decided, won):
    count, weight, status = _counts(played, key, start)
    results, result_weight, _ = _counts(decided, key, start)
    wins, weighted_wins, _ = _counts(won, key, start)
    if count:
        if not results:
            status = "NO_KNOWN_RESULTS"
        elif not result_weight:
            status = "NO_EFFECTIVE_WEIGHT"
        else:
            status = "AVAILABLE"
    return dict(
        prior_match_count=count, decayed_prior_match_count=weight,
        result_match_count=results, wins=wins, win_rate=wins / results if results else None,
        weighted_result_matches=result_weight, weighted_wins=weighted_wins,
        weighted_win_rate=weighted_wins / result_weight if result_weight else None,
        status=status,
    )


def _lineup(context, side):
    return tuple(sorted(
        player["account_id"] for player in context["players"]
        if player["team"] == side and player["account_id"] is not None
    ))


def _experience(weights, key, start):
    count, decayed, status = _counts(weights, key, start)
    return dict(prior_match_count=count, decayed_prior_match_count=decayed, status=status)


def _stability(current, previous, start, team_id):
    result = dict(previous_match_id=None, previous_start_time=None,
                  overlap_count=None, overlap_fraction=None)
    if start is None:
        return dict(result, status="UNKNOWN_TARGET_START_TIME")
    if len(current) != 5:
        return dict(result, status="INCOMPLETE_TARGET_ROSTER")
    if team_id is None:
        return dict(result, status="UNKNOWN_TEAM_ID")
    if not previous:
        return dict(result, status="NO_OBSERVED_HISTORY")

    latest = max(time for time, _, _ in previous)
    candidates = [(match_id, lineup) for time, match_id, lineup in previous if time == latest]
    result["previous_start_time"] = latest
    if len(candidates) != 1:
        return dict(result, status="AMBIGUOUS_PRIOR_ROSTER")
    mid, lineup = candidates[0]
    result["previous_match_id"] = mid
    if len(lineup) != 5:
        return dict(result, status="INCOMPLETE_PRIOR_ROSTER")
    overlap = len(set(current).intersection(lineup))
    return dict(result, status="AVAILABLE", overlap_count=overlap, overlap_fraction=overlap / 5)


def _roster_features(start, lineup, team_id, five_weights, pair_weights, previous):
    full_lineup = len(lineup) == 5
    five = _experience(five_weights, lineup if full_lineup else None, start)
    if start is not None and not full_lineup:
        five["status"] = "INCOMPLETE_TARGET_ROSTER"
    pairs = [
        dict(account_ids=pair, **_experience(pair_weights, pair, start))
        for pair in combinations(lineup, 2)
    ]
    aggregates = None
    if start is not None and full_lineup:
        aggregates = dict(observed_pair_count=sum(pair["prior_match_count"] > 0 for pair in pairs))
        for field in ("prior_match_count", "decayed_prior_match_count"):
            values = [pair[field] for pair in pairs]
            aggregates[field] = dict(mean=math.fsum(values) / len(values),
                                     min=min(values), max=max(values))
    return dict(
        team_id=team_id, known_player_count=len(lineup), five_together=five,
        pairs=pairs, pair_aggregates=aggregates,
        stability=_stability(lineup, previous, start, team_id),
    )


def build_historical_player_roster_features(
    match_id: int | str,
    history: Iterable[Mapping],
    *,
    cache_dir: str | Path = DEFAULT_CACHE_DIR,
) -> dict:
    """Use catalog rows and local match contexts to describe a retrospective lineup.

    Completed observations clear the shared 24-hour buffer. Counts include
    played maps with unknown outcomes; rates only use confirmed results.
    Stability uses the latest eligible cached observation by match start.
    Completeness and pre-match or LIVE availability are not established.
    """
    context = load_historical_match_context(match_id, cache_dir=cache_dir)
    _check_identities(context)
    target, history_rows, coverage = _historical_results(context, history, include_unresolved=True)
    start = target["start_time"]
    played, decided, won = ((defaultdict(list), defaultdict(list)) for _ in range(3))
    five_weights, pair_weights, prior_lineups = (defaultdict(list) for _ in range(3))
    cached = Counter(used=0, missing=0, unresolved_outcome=0, incomplete_rosters=0)
    for row, weight in history_rows:
        try:
            previous = load_historical_match_context(row["match_id"], cache_dir=cache_dir)
        except FileNotFoundError:
            cached["missing"] += 1
            continue
        _check_catalog_context(row, previous)
        _check_identities(previous)
        cached["used"] += 1
        outcome = row["radiant_win"]
        cached["unresolved_outcome"] += outcome is None
        for player in previous["players"]:
            identity_weight = player["account_id"], player["hero_id"], weight
            _record_player_weight(*played, *identity_weight)
            if outcome is not None:
                _record_player_weight(*decided, *identity_weight)
                if outcome == (player["team"] == "RADIANT"):
                    _record_player_weight(*won, *identity_weight)
        for side in SIDES:
            accounts = _lineup(previous, side)
            if len(accounts) == 5:
                five_weights[accounts].append(weight)
            else:
                cached["incomplete_rosters"] += 1
            for pair in combinations(accounts, 2):
                pair_weights[pair].append(weight)
            team_id = row[f"{side.lower()}_team_id"]
            prior_lineups[team_id].append((row["start_time"], row["match_id"], accounts))

    players = []
    for player in context["players"]:
        account, hero = player["account_id"], player["hero_id"]
        hero_key = (account, hero) if account is not None and hero is not None else None
        players.append(dict(
            player_slot=player["player_slot"], team=player["team"], account_id=account,
            hero_id=hero, performance=_performance(account, start, played[0], decided[0], won[0]),
            hero_performance=_performance(hero_key, start, played[1], decided[1], won[1]),
        ))
    teams = {}
    for side in SIDES:
        team_id = target[f"{side.lower()}_team_id"]
        teams[side] = _roster_features(start, _lineup(context, side), team_id, five_weights,
                                       pair_weights, prior_lineups.get(team_id, ()))
    return dict(
        match_id=target["match_id"], start_time=start, replay_sha256=context["replay_sha256"],
        context_provenance=context["provenance"], source=SOURCE, half_life_days=HALF_LIFE_DAYS,
        result_buffer_seconds=DEFAULT_BUFFER_SECONDS, decay_reference="CATALOG_COMPLETION_TIME",
        coverage=dict(coverage, contexts=dict(cached)), players=players, teams=teams,
    )
