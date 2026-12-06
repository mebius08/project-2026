import pytest

from app.analytics.historical_draft import build_historical_draft_statistics
from app.analytics.historical_match_context import PROVENANCE
from app.analytics.historical_team_performance import confirmed_historical_results, prepare_historical_results
from tests.test_historical_team_performance import (
    DEFAULT_BUFFER_SECONDS, HALF_LIFE_SECONDS, NOW, TARGET, match,
)


RADIANT = (1, 2, 3, 4, 5)
DIRE = (6, 7, 8, 9, 10)


def context(row, radiant=RADIANT, dire=DIRE, *, bans=()):
    return {
        **{field: row[field] for field in TARGET},
        "provenance": PROVENANCE,
        "picks_bans": [
            {"team": side, "hero_id": hero, "is_pick": True, "order": None}
            for side, picks in (("RADIANT", radiant), ("DIRE", dire))
            for hero in picks
        ] + list(bans),
    }


def draft_statistics(target, rows, contexts):
    return build_historical_draft_statistics(confirmed_historical_results(prepare_historical_results(target, rows, contexts)))


def test_weighted_hero_pair_and_matchup_rates_preserve_side_direction_and_coverage():
    swapped = match(1, radiant=20, dire=10, win=False)
    normal = match(2, end=NOW-2*HALF_LIFE_SECONDS, win=False)
    prior_picks = (1, 2, 3, 4, 15)
    contexts = {
        1: context(swapped, DIRE, tuple(reversed(prior_picks))),
        2: context(normal, prior_picks, DIRE, bans=(
            {"team": "DIRE", "hero_id": 5, "is_pick": False, "order": None},
        )),
    }
    stats = draft_statistics(context(TARGET), [swapped, normal], contexts)
    assert stats == draft_statistics(context(TARGET), [normal, swapped], contexts)
    radiant, dire = stats["teams"]["RADIANT"], stats["teams"]["DIRE"]
    assert radiant["heroes"]["mean_win_rate"] == pytest.approx(19/30)
    assert radiant["heroes"]["unknown_count"] == 1
    assert radiant["allied_pairs"] == pytest.approx(dict(
        mean_win_rate=0.6, min_win_rate=2/3, max_win_rate=2/3,
        sample_count=12, weighted_sample_count=4.5, known_count=6, unknown_count=4,
    ))
    assert radiant["matchups"]["mean_win_rate"] == pytest.approx(19/30)
    assert dire["matchups"]["mean_win_rate"] == pytest.approx(11/30)
    assert radiant["matchups"]["min_win_rate"] == pytest.approx(2/3)
    assert radiant["matchups"]["known_count"] == 20
    assert radiant["matchups"]["sample_count"] == 40
    assert radiant["matchups"]["weighted_sample_count"] == 15
    assert radiant["team_hero_familiarity"] == pytest.approx(dict(
        mean_matches=1.6, mean_weighted_matches=0.6, known_count=4, unknown_count=1,
    ))
    assert stats["coverage"]["drafts"]["used"] == 2


def test_draft_history_does_not_read_current_future_or_buffered_contexts():
    rows = [
        match(TARGET["match_id"], win=object()),
        match(1, end=NOW-DEFAULT_BUFFER_SECONDS),
        match(2, end=NOW-1),
        match(3, end=NOW+7200),
        dict(match(4), start_time=None),
        match(5),
        match(6),
    ]
    contexts = {row["match_id"]: object() for row in rows[:5]}
    contexts[6] = context(rows[-1], radiant=RADIANT[:-1])
    target = dict(context(TARGET), radiant_win=object())
    stats = draft_statistics(target, rows, contexts)
    assert stats["status"] == "NO_OBSERVED_HISTORY"
    assert stats["teams"]["RADIANT"]["matchups"] == dict(
        mean_win_rate=0.5, min_win_rate=None, max_win_rate=None,
        sample_count=0, weighted_sample_count=0, known_count=0, unknown_count=25,
    )
    assert stats["coverage"]["drafts"] == dict(used=0, missing_context=1, incomplete_draft=1)


@pytest.mark.parametrize("field", ["match_id", "start_time", "radiant_team_id", "dire_team_id"])
def test_conflicting_context_identity_is_rejected(field):
    row = match(1)
    prior = dict(context(row), **{field: 888})
    with pytest.raises(ValueError, match=field):
        draft_statistics(context(TARGET), [row], {1: prior})


def test_incomplete_target_draft_is_unavailable():
    incomplete = context(TARGET, dire=DIRE[:-1])
    stats = draft_statistics(incomplete, [], {})
    assert stats["status"] == "INCOMPLETE_TARGET_DRAFT"
    assert stats["teams"] is None
