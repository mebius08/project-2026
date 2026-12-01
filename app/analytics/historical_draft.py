"""Historical draft associations from validated OpenDota contexts and catalog results."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from itertools import combinations, product

from app.analytics.historical_match_context import PROVENANCE
from app.analytics.historical_team_performance import (
    DEFAULT_BUFFER_SECONDS, HALF_LIFE_DAYS, _historical_results, _positive,
)


@dataclass
class _Samples:
    count: int = 0
    weight: float = 0.0
    wins: float = 0.0

    def add(self, won, weight):
        self.count += 1
        self.weight += weight
        self.wins += weight if won else 0


def _rates(keys, statistics):
    samples = [statistics.get(key) for key in keys]
    observed = [item for item in samples if item is not None]
    per_key = [item.wins / item.weight if item and item.weight > 0 else None for item in samples]
    rates = [rate for rate in per_key if rate is not None]
    unknown = len(keys) - len(rates)
    return dict(mean_win_rate=sum(0.5 if rate is None else rate for rate in per_key) / len(keys) if keys else None,
                min_win_rate=min(rates) if rates else None,
                max_win_rate=max(rates) if rates else None,
                sample_count=sum(item.count for item in observed),
                weighted_sample_count=sum(item.weight for item in observed),
                known_count=len(rates), unknown_count=unknown)


class _DraftHistory:
    """Accumulate draft results independently of storage and row format."""

    def __init__(self):
        self.heroes = defaultdict(_Samples)
        self.allies = defaultdict(_Samples)
        self.opponents = defaultdict(_Samples)
        self.familiarity = defaultdict(_Samples)

    def add(self, first, second, first_team, second_team, first_won, *, weight=1.0):
        for picks, team, won in ((first, first_team, first_won), (second, second_team, not first_won)):
            for hero in picks:
                self.heroes[hero].add(won, weight)
                if team is not None:
                    self.familiarity[team, hero].add(won, weight)
            for pair in combinations(sorted(picks), 2):
                self.allies[pair].add(won, weight)
        for hero, opponent in product(first, second):
            self.opponents[hero, opponent].add(first_won, weight)
            self.opponents[opponent, hero].add(not first_won, weight)

    def summarize(self, picks, opposing_picks, team):
        familiarity = None
        if team is not None:
            samples = [self.familiarity[team, hero] for hero in picks if (team, hero) in self.familiarity]
            familiarity = dict(mean_matches=sum(item.count for item in samples) / len(picks),
                               mean_weighted_matches=sum(item.weight for item in samples) / len(picks),
                               known_count=len(samples), unknown_count=len(picks) - len(samples))
        return dict(heroes=_rates(picks, self.heroes),
                    allied_pairs=_rates(tuple(combinations(sorted(picks), 2)), self.allies),
                    matchups=_rates(tuple(product(picks, opposing_picks)), self.opponents),
                    team_hero_familiarity=familiarity)


def _context_picks(context):
    if not isinstance(context, Mapping) or context.get("provenance") != PROVENANCE:
        raise ValueError("Expected a validated OpenDota post-draft context.")
    picks = {"RADIANT": [], "DIRE": []}
    for action in context["picks_bans"] or ():
        if action["is_pick"]:
            picks[action["team"]].append(action["hero_id"])
    if any(len(side) != 5 for side in picks.values()) or len(set(picks["RADIANT"] + picks["DIRE"])) != 10:
        return None
    return picks


def build_historical_draft_statistics(
    target_context: Mapping, history: Iterable[Mapping], contexts_by_match_id: Mapping[int, Mapping],
) -> dict:
    """Summarize past results for the target draft as of its match start.

    Contexts use the output of load_historical_match_context. Catalog rows use
    opendota_pro_matches fields. Both matchup directions describe historical
    associations, without identifying a causal counterpick effect.
    Completion is estimated from catalog timestamps and duration. The
    24-hour buffer does not establish when a result was published.
    """
    target_picks = _context_picks(target_context)
    target, results, coverage = _historical_results(target_context, history)
    statistics = _DraftHistory()
    draft_counts = Counter(used=0, missing_context=0, incomplete_draft=0)
    for row, weight in results:
        match_id = row["match_id"]
        context = contexts_by_match_id.get(match_id)
        if context is None:
            draft_counts["missing_context"] += 1
            continue
        picks = _context_picks(context)
        if context["match_id"] != match_id:
            raise ValueError(f"Draft context match_id mismatch: {match_id}")
        for field in ("start_time", "radiant_team_id", "dire_team_id"):
            observed = _positive(context[field], field)
            if observed is not None and observed != row[field]:
                raise ValueError(f"Draft context {field} mismatch: {match_id}")
        if picks is None:
            draft_counts["incomplete_draft"] += 1
            continue
        statistics.add(picks["RADIANT"], picks["DIRE"], row["radiant_team_id"],
                       row["dire_team_id"], row["radiant_win"], weight=weight)
        draft_counts["used"] += 1
    if target["start_time"] is None:
        status = "UNKNOWN_TARGET_START_TIME"
    elif target_picks is None:
        status = "INCOMPLETE_TARGET_DRAFT"
    else:
        status = "AVAILABLE" if draft_counts["used"] else "NO_OBSERVED_HISTORY"
    teams = None
    if target_picks is not None and target["start_time"] is not None:
        teams = {
            side: statistics.summarize(target_picks[side], target_picks[other],
                                       target[f"{side.lower()}_team_id"])
            for side, other in (("RADIANT", "DIRE"), ("DIRE", "RADIANT"))
        }
    return dict(match_id=target["match_id"], start_time=target["start_time"],
                status=status, teams=teams, coverage=dict(coverage, drafts=dict(draft_counts)),
                half_life_days=HALF_LIFE_DAYS, result_buffer_seconds=DEFAULT_BUFFER_SECONDS)
