import csv

import pytest

from tools import import_pov_features as importer


def write_csv(path, rows, columns=importer.TEAM_COLUMNS):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


@pytest.fixture
def inputs(tmp_path):
    rows = []
    for mid, count in ((1, 4),):
        for frame in range(count // 2):
            for team in importer.TEAMS:
                row = dict(
                    match_id=str(mid), replay_sha256=f"{mid:064x}",
                    game_time_seconds=str(frame * 10 + (0.0334 if frame else 0)),
                    replay_tick=str(1000 + frame * 300), pov_team=team,
                    own_alive_hero_count="5", own_valid_position_count="5",
                    own_unknown_life_state_count="0", own_team_spread="1234.56789",
                    visible_enemy_count="3", visible_enemy_with_position_count="2",
                    hidden_enemy_count="2", unknown_enemy_count="0",
                    nearest_visible_enemy_distance="2345.67891",
                    own_team_spread_status="OK", nearest_visible_enemy_status="OK",
                )
                if team == "DIRE":
                    row.update(
                        visible_enemy_count="0", visible_enemy_with_position_count="0",
                        hidden_enemy_count="4", unknown_enemy_count="1",
                        nearest_visible_enemy_distance="",
                        nearest_visible_enemy_status="NO_VISIBLE_ENEMY_POSITION",
                    )
                elif frame == 0:
                    row.update(own_team_spread="0", nearest_visible_enemy_distance="0")
                elif frame == 1:
                    # Retained flags with no verified living own/enemy positions.
                    row.update(
                        own_alive_hero_count="0", own_valid_position_count="0",
                        visible_enemy_with_position_count="0", own_team_spread="",
                        nearest_visible_enemy_distance="",
                        own_team_spread_status="INSUFFICIENT_OWN_POSITIONS",
                        nearest_visible_enemy_status="NO_OWN_POSITION",
                    )
                rows.append(row)
    path = tmp_path / "pov-features.csv"
    write_csv(path, rows)
    return path, rows


def test_pov_preserves_observed_zero_and_unknown_positions(inputs):
    path, _ = inputs
    with path.open(newline="") as stream:
        first, _, later, _ = importer.build_pov_rows(stream, match_id=1, expected_count=4)
    assert first["own_team_spread"] == first["nearest_visible_enemy_distance"] == 0
    assert later["actual_game_time_seconds"] == 10.0334
    assert later["visible_enemy_count"] == 3 and later["visible_enemy_with_position_count"] == 0
    assert later["own_team_spread"] is later["nearest_visible_enemy_distance"] is None


@pytest.mark.parametrize("problem", [
    "empty", "truncated", "duplicate", "missing_pair", "time_disagreement",
    "tick_order", "wrong_sha", "sha_disagreement", "wrong_team", "overflow_tick",
    "null_count", "position_exceeds_flags", "null_with_ok", "nan", "wrong_status",
    "global_column", "future_column",
])
def test_invalid_or_incomplete_source_is_rejected(inputs, problem):
    path, rows = inputs
    columns = importer.TEAM_COLUMNS
    if problem == "empty":
        rows = []
    elif problem == "truncated":
        rows = rows[:-2]
    elif problem == "duplicate":
        rows.append(rows[0].copy())
    elif problem == "missing_pair":
        rows[1]["replay_tick"] = "1001"
    elif problem == "time_disagreement":
        rows[1]["game_time_seconds"] = "0.0001"
    elif problem == "tick_order":
        for row in rows[2:4]:
            row["replay_tick"] = "999"
    elif problem == "wrong_sha":
        rows[0]["replay_sha256"] = "z" * 64
    elif problem == "sha_disagreement":
        rows[1]["replay_sha256"] = "b" * 64
    elif problem == "wrong_team":
        rows[0]["pov_team"] = "GLOBAL"
    elif problem == "overflow_tick":
        rows[0]["replay_tick"] = str(2**63)
    elif problem == "null_count":
        rows[0]["visible_enemy_count"] = ""
    elif problem == "position_exceeds_flags":
        rows[0]["visible_enemy_with_position_count"] = "4"
    elif problem == "null_with_ok":
        rows[0]["nearest_visible_enemy_distance"] = ""
    elif problem == "nan":
        rows[0]["own_team_spread"] = "NaN"
    elif problem == "wrong_status":
        rows[0]["own_team_spread_status"] = "UNVERIFIED"
    else:
        extra = "global_enemy_x" if problem == "global_column" else "own_deaths_next_30s"
        columns = (*columns, extra)
        rows = [dict(row, **{extra: "1"}) for row in rows]
    write_csv(path, rows, columns)
    with path.open(newline="") as stream, pytest.raises(ValueError):
        importer.build_pov_rows(stream, match_id=1, expected_count=4)
