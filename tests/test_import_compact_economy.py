"""Economy source contracts; writes are exercised by the replay batch tests."""

import pytest

from app.replay_trajectory import validate_replay_trajectory
from tests.history_test_helpers import compact_fixture
from tools import import_compact_economy as economy


def test_preserves_both_teams_and_actual_callback_clocks():
    rows = economy.build_snapshots(validate_replay_trajectory(compact_fixture(1)))
    assert [row["actual_game_time_seconds"] for row in rows] == [0.0002, 60.0003]
    assert [row["replay_tick"] for row in rows] == [1000, 2800]
    assert rows[0]["radiant_net_worth"] == sum(500 + slot for slot in range(5))
    assert rows[0]["dire_current_gold"] == sum(20 + slot for slot in range(5, 10))
    assert rows[1]["radiant_total_xp"] == sum(100 + slot for slot in range(5))
    assert rows[0]["replay_sha256"] == f"{1:064x}"
    assert "game_time_seconds" not in rows[0]


@pytest.mark.parametrize("problem", [
    "missing_metric", "null_metric", "duplicate_tick", "duplicate_time",
    "unproven_clock", "overflow_tick",
])
def test_bad_compact_observations_are_rejected(problem):
    doc = compact_fixture(1)
    first, second = doc["snapshots"]
    if problem == "missing_metric":
        del first["teams"][0]["net_worth"]
    elif problem == "null_metric":
        first["teams"][0]["net_worth"] = None
    elif problem == "duplicate_tick":
        second["replay_tick"] = first["replay_tick"]
    elif problem == "duplicate_time":
        second["source_game_time_seconds"] = first["source_game_time_seconds"]
    elif problem == "unproven_clock":
        doc["clock_normalization_status"] = "UNPROVEN"
    else:
        second["replay_tick"] = 2**63
    with pytest.raises(ValueError):
        economy.build_snapshots(validate_replay_trajectory(doc))
