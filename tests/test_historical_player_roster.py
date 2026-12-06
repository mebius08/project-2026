from types import SimpleNamespace

import pytest

from app.analytics.historical_match_context import load_historical_match_context
from app.analytics.historical_player_roster import build_historical_player_roster_features
from app.analytics.historical_team_performance import prepare_historical_results
from tests.test_historical_experience import TARGET, contexts as contexts
from tests.test_historical_team_performance import (
    DEFAULT_BUFFER_SECONDS,
    HALF_LIFE_SECONDS,
    NOW,
    match,
)


RADIANT = list(range(100, 105))
DIRE = list(range(105, 110))


def _cache(contexts, row, **fields):
    contexts[0](row["match_id"], row["start_time"],
                teams=(row["radiant_team_id"], row["dire_team_id"]), **fields)


def _build(contexts, rows):
    folder = contexts[1]
    target = load_historical_match_context(TARGET, cache_dir=folder)

    def load_previous(mid):
        try:
            return load_historical_match_context(mid, cache_dir=folder)
        except FileNotFoundError:
            return None

    prepared = prepare_historical_results(target, rows, SimpleNamespace(get=load_previous))
    return build_historical_player_roster_features(prepared)


@pytest.mark.parametrize("replacement", [False, True])
def test_five_and_pairs_follow_players_but_stability_follows_team(contexts, replacement):
    other_org = match(1, end=NOW - 2*HALF_LIFE_SECONDS, radiant=30, dire=40)
    latest = match(2, radiant=20, dire=10)
    _cache(contexts, other_org, accounts=DIRE + list(reversed(RADIANT)))
    lineup = RADIANT[:4] + [900] if replacement else RADIANT
    _cache(contexts, latest, accounts=DIRE + lineup)
    rows = [latest, latest, other_org]
    result = _build(contexts, rows)
    assert result == _build(contexts, rows[::-1])
    assert result["coverage"]["duplicate_rows"] == 1
    radiant = result["teams"]["RADIANT"]
    assert radiant["five_together"]["prior_match_count"] == (1 if replacement else 2)
    assert radiant["five_together"]["decayed_prior_match_count"] == (0.25 if replacement else 0.75)
    pairs = {entry["account_ids"]: entry for entry in radiant["pairs"]}
    assert pairs[100, 101]["prior_match_count"] == 2
    assert pairs[100, 104]["prior_match_count"] == (1 if replacement else 2)
    assert radiant["pair_aggregates"]["prior_match_count"] == dict(
        mean=1.6 if replacement else 2.0, min=1 if replacement else 2, max=2,
    )
    assert radiant["pair_aggregates"]["decayed_prior_match_count"]["mean"] == pytest.approx(
        0.55 if replacement else 0.75,
    )
    assert radiant["stability"] == dict(
        status="AVAILABLE", previous_match_id=2, previous_start_time=latest["start_time"],
        overlap_count=4 if replacement else 5, overlap_fraction=0.8 if replacement else 1.0,
    )


def test_rates_use_actual_side_and_hero_and_exclude_unknown_outcomes_from_denominator(contexts):
    win = match(1)
    loss = match(2, end=NOW-2*HALF_LIFE_SECONDS, radiant=20, dire=10)
    unresolved = match(3, end=NOW-3*HALF_LIFE_SECONDS, win=None)
    _cache(contexts, win)
    _cache(contexts, loss, accounts=DIRE + RADIANT)
    _cache(contexts, unresolved)
    player = _build(contexts, [win, loss, unresolved])["players"][0]
    assert player["performance"] == pytest.approx({
        "completed_match_count": 3, "weighted_completed_matches": 0.875,
        "result_match_count": 2, "wins": 1, "win_rate": 0.5,
        "weighted_result_matches": 0.75, "weighted_wins": 0.5,
        "weighted_win_rate": 2/3, "status": "AVAILABLE",
    })
    hero = player["hero_performance"]
    assert hero["completed_match_count"] == 2
    assert hero["weighted_completed_matches"] == 0.625
    assert hero["result_match_count"] == hero["wins"] == 1
    assert hero["win_rate"] == hero["weighted_win_rate"] == 1.0


def test_unresolved_incomplete_latest_roster_exposes_only_confirmed_pairs(contexts):
    old = match(1, end=NOW-2*HALF_LIFE_SECONDS)
    latest = match(2, win=None)
    _cache(contexts, old)
    _cache(contexts, latest, accounts=RADIANT[:4] + [None] + DIRE)
    result = _build(contexts, [old, latest])
    radiant = result["teams"]["RADIANT"]
    assert radiant["five_together"]["prior_match_count"] == 1
    assert radiant["pairs"][0]["prior_match_count"] == 2
    assert radiant["stability"]["previous_match_id"] == 2
    assert radiant["stability"]["status"] == "INCOMPLETE_PRIOR_ROSTER"
    assert radiant["stability"]["overlap_count"] is None
    assert result["coverage"]["contexts"]["unresolved_outcome"] == 1


def test_incomplete_target_keeps_unknown_ids_and_hero_history_unavailable(contexts):
    make, _ = contexts
    make(TARGET, accounts=[None] + RADIANT[1:] + DIRE, heroes=[1, None, *range(3, 11)])
    prior = match(1, win=None)
    _cache(contexts, prior)
    result = _build(contexts, [prior])
    radiant = result["teams"]["RADIANT"]
    assert radiant["five_together"]["prior_match_count"] is None
    assert radiant["pair_aggregates"] is None
    assert len(radiant["pairs"]) == 6 and radiant["pairs"][0]["prior_match_count"] == 1
    assert radiant["stability"]["status"] == "INCOMPLETE_TARGET_ROSTER"
    assert result["players"][0]["account_id"] is None
    assert result["players"][0]["performance"]["status"] == "UNKNOWN_ID"
    assert result["players"][1]["hero_performance"]["completed_match_count"] is None
    assert result["players"][1]["performance"]["status"] == "NO_KNOWN_RESULTS"
    assert result["players"][1]["performance"]["weighted_win_rate"] is None


def test_same_start_with_different_prior_lineups_is_ambiguous(contexts):
    first, second = match(1), match(2)
    _cache(contexts, first)
    _cache(contexts, second, accounts=RADIANT[:4] + [900] + DIRE)
    stability = _build(contexts, [second, first])["teams"]["RADIANT"]["stability"]
    assert stability["status"] == "AMBIGUOUS_PRIOR_ROSTER"
    assert stability["previous_match_id"] is stability["overlap_fraction"] is None


def test_time_filter_runs_before_loading_contexts_and_leaves_no_observations(contexts):
    _, folder = contexts
    blocked = [
        match(1, end=NOW-DEFAULT_BUFFER_SECONDS),
        match(2, end=NOW+7200),
        dict(match(3), duration_seconds=None),
        dict(match(TARGET), radiant_win=object()),
    ]
    for row in blocked[:-1]:
        (folder / f"{row['match_id']}.context.json").write_text("must not be read")
    missing = match(4, end=NOW-DEFAULT_BUFFER_SECONDS-1)
    result = _build(contexts, blocked + [missing])
    assert result["coverage"]["contexts"]["missing"] == 1
    assert result["coverage"]["excluded"]["within_buffer"] == 1
    assert result["coverage"]["excluded"]["target_match"] == 1
    player = result["players"][0]["performance"]
    assert player["status"] == "NO_OBSERVED_HISTORY" and player["completed_match_count"] == 0
    assert player["win_rate"] is None
    assert result["teams"]["RADIANT"]["stability"]["overlap_count"] is None


@pytest.mark.parametrize("damage", ["side_id", "time", "account", "hero"])
def test_conflicting_context_identity_fails(contexts, damage):
    row = match(1)
    make, _ = contexts
    if damage == "side_id":
        make(1, row["start_time"], teams=(20, 10))
    elif damage == "time":
        make(1, row["start_time"]+1)
    elif damage == "account":
        _cache(contexts, row, accounts=[100]*10)
    else:
        _cache(contexts, row, heroes=[1]*10)
    with pytest.raises(ValueError):
        _build(contexts, [row])
