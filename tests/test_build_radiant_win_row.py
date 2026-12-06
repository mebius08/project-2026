from copy import deepcopy
from dataclasses import replace
from decimal import Decimal, localcontext
import hashlib
import json

import pytest

from app.analytics.historical_snapshot import (
    HistoricalObservation, POV_FIELDS, prepare_historical_observations, select_historical_snapshot,
)
from app.replay_snapshot_sources import MATCH_SOURCES, load_snapshot_sources
from tests.test_export_snapshot_timeline import write_sources
from tests.test_featured_snapshot import example, inputs  # noqa: F401 -- local cache/snapshot fixtures
from tools import build_radiant_win_row as module


@pytest.fixture
def data(request):
    snapshot, features, cache, save, folder = request.getfixturevalue("example")
    def label(value=False, **extra):
        payload = dict(match_id=features["match_id"], radiant_win=value,
                       radiant_team_id=cache["radiant_team_id"], dire_team_id=cache["dire_team_id"],
                       final_kda=999, final_net_worth=9999999, **extra)
        cache["provenance"]["metadata_payload_sha256"] = hashlib.sha256(
            json.dumps(payload, sort_keys=True, allow_nan=False).encode()).hexdigest()
        save()
        return payload
    return snapshot, features, cache, folder, label


def row(data, **kwargs):
    snapshot, features, _, folder, _ = data
    return module.build_radiant_win_row(snapshot, features, phase="POST_DRAFT",
        view="HISTORICAL_GLOBAL", requested_replay_tick=100634, cache_dir=folder, **kwargs)


def keys(tree):
    if isinstance(tree, dict):
        return set(tree) | set().union(*(keys(v) for v in tree.values()))
    if isinstance(tree, list):
        return set().union(*(keys(v) for v in tree))
    return set()


@pytest.mark.parametrize("result", [True, False])
def test_confirmed_boolean_y_and_explicit_X_allowlist_without_label_or_ids(data, result):
    payload = data[4](result)
    built = row(data, opendota_match=payload)
    assert type(built["y"]) is bool and built["y"] is result
    assert built["metadata"]["label"]["status"] == "AVAILABLE"
    assert built["metadata"]["label"]["source"] == "OPENDOTA_MATCH_JSON"
    assert not keys(built["X"]) & {
        "radiant_win", "winner", "y", "final_kda", "final_net_worth", "match_id", "replay_sha256",
        "account_id", "team_id", "hero_id", "player_slot", "start_time", "provenance", "coverage",
        "game_time_seconds", "replay_tick", "requested_replay_tick", "status", "hero_status",
        "opponent_strength", "draft", "roster", "hero_performance", "weighted_win_rate", "completed_match_count",
    }
    assert len(built["X"]["historical"]["players"]) == 10
    assert built["metadata"]["player_identity"][0]["account_id"] == 2**53+1
    assert built["metadata"]["game_time_seconds"] == Decimal("2280.000200000000000000000000001")
    assert built["metadata"]["availability"]["observations"]["heroes"]["replay_tick"] == 100335


@pytest.mark.parametrize("provided", [False, True])
def test_unknown_label_is_null_not_false(data, provided):
    payload = data[4](None) if provided else None
    built = row(data, opendota_match=payload)
    assert built["y"] is None
    assert built["metadata"]["label"]["status"] == ("UNKNOWN_RESULT" if provided else "NOT_PROVIDED")


def test_label_and_final_statistics_never_change_X(data):
    first = row(data, opendota_match=data[4](True))
    second = row(data, opendota_match=data[4](False, final_rating=12345))
    assert first["X"] == second["X"]
    assert first["y"] is True and second["y"] is False


def test_multiple_snapshots_keep_same_match_id_and_distinct_time_tick(data):
    snapshot, features, _, folder, label = data
    payload = label(False)
    first = row(data, opendota_match=payload)
    with localcontext() as context:
        context.prec = 80
        later = replace(snapshot, requested_game_time_seconds=snapshot.requested_game_time_seconds+Decimal(10),
                        observations={name: replace(obs, age_seconds=obs.age_seconds+Decimal(10))
                                      if obs.age_seconds is not None else obs for name, obs in snapshot.observations.items()})
    second = module.build_radiant_win_row(later, features, phase="POST_DRAFT", view="HISTORICAL_GLOBAL",
        requested_replay_tick=100934, opendota_match=payload, cache_dir=folder)
    assert first["metadata"]["match_id"] == second["metadata"]["match_id"]
    assert first["metadata"]["game_time_seconds"] != second["metadata"]["game_time_seconds"]
    assert first["metadata"]["requested_replay_tick"] != second["metadata"]["requested_replay_tick"]
    assert first["y"] is second["y"] is False


@pytest.mark.parametrize("view, team", [("HISTORICAL_RADIANT_POV", "RADIANT"), ("HISTORICAL_DIRE_POV", "DIRE")])
def test_team_view_isolation_and_absent_pov_vs_real_zero(data, view, team):
    snapshot, features, _, folder, _ = data
    def build(game):
        return module.build_radiant_win_row(game, features, phase="POST_DRAFT", view=view,
                                            requested_replay_tick=100634, cache_dir=folder)
    missing = build(snapshot)
    assert missing["X"]["game"]["visible_enemy_count"] is None
    assert missing["metadata"]["availability"]["observations"]["pov"]["status"] == "NO_PRECEDING_SNAPSHOT"
    values = {side: dict.fromkeys(POV_FIELDS) for side in ("RADIANT", "DIRE")}
    for side, pov in values.items():
        pov.update(visible_enemy_count=0 if side == team else 5,
                   visible_enemy_with_position_count=0 if side == team else 5,
                   hidden_enemy_count=5 if side == team else 0, own_team_spread=None,
                   nearest_visible_enemy_distance=None, own_team_spread_status="MISSING_POSITION",
                   nearest_visible_enemy_status="NO_VISIBLE_ENEMY_POSITION")
    observation = HistoricalObservation("HISTORICAL_TEAM_POV", "AVAILABLE", snapshot.requested_game_time_seconds,
                                        100634, Decimal(0), values)
    updated = replace(snapshot, observations=snapshot.observations | {"pov": observation})
    observed = build(updated)
    assert observed["X"]["game"]["visible_enemy_count"] == 0
    assert observed["X"]["game"]["own_team_spread"] is None
    assert "radiant_net_worth" not in observed["X"]["game"]
    assert set(observed["X"]["historical"]["teams"]) == {team}
    assert len(observed["X"]["historical"]["players"]) == 5
    assert set(observed["metadata"]["availability"]["observations"]) == {"pov", "pov_enemy_positions"}
    assert all(p["team"] == team for p in observed["metadata"]["player_identity"])


def test_null_historical_features_and_availability_stay_distinct(data):
    data[1]["player_features"][0].update(prior_hero_match_count=None, hero_status="UNKNOWN_ID")
    data[1]["team_features"]["RADIANT"]["performance"]["weighted_win_fraction"] = None
    built = row(data)
    assert built["X"]["historical"]["players"][0]["prior_hero_match_count"] is None
    assert built["X"]["historical"]["teams"]["RADIANT"]["performance"]["weighted_win_fraction"] is None
    assert built["metadata"]["availability"]["players"][0]["hero_status"] == "UNKNOWN_ID"


@pytest.mark.parametrize("damage", ["match", "side", "not_bool", "payload_hash", "feature_match", "feature_sha"])
def test_wrong_identifiers_sides_and_unconfirmed_labels_fail(data, damage):
    payload = data[4](False)
    if damage == "match":
        payload["match_id"] += 1
    elif damage == "side":
        payload["radiant_team_id"], payload["dire_team_id"] = payload["dire_team_id"], payload["radiant_team_id"]
    elif damage == "not_bool":
        payload["radiant_win"] = 0
    elif damage == "payload_hash":
        payload["radiant_win"] = True
    elif damage == "feature_match":
        data[1]["match_id"] += 1
    else:
        data[1]["replay_sha256"] = "e"*64
    with pytest.raises(ValueError):
        row(data, opendota_match=payload)


@pytest.mark.parametrize("phase, view", [("PRE_DRAFT", "HISTORICAL_GLOBAL"), ("LIVE", "HISTORICAL_GLOBAL"),
                                        ("POST_DRAFT", "LIVE"), (None, "HISTORICAL_GLOBAL")])
def test_wrong_phase_and_live_view_are_rejected(data, phase, view):
    snapshot, features, _, folder, _ = data
    with pytest.raises(ValueError):
        module.build_radiant_win_row(snapshot, features, phase=phase, view=view,
                                    requested_replay_tick=100634, cache_dir=folder / "missing")
    with pytest.raises(TypeError, match="phase"):
        module.build_radiant_win_row(snapshot, features, view="HISTORICAL_GLOBAL", requested_replay_tick=100634)


def test_future_observation_and_unconfirmed_requested_tick_are_rejected(data):
    snapshot, features, _, folder, _ = data
    with pytest.raises(ValueError, match="tick or age"):
        module.build_radiant_win_row(snapshot, features, phase="POST_DRAFT", view="HISTORICAL_GLOBAL",
                                    requested_replay_tick=100000, cache_dir=folder)
    future = replace(snapshot, requested_game_time_seconds=Decimal(2200))
    with pytest.raises(ValueError, match="time, tick or age"):
        module.build_radiant_win_row(future, features, phase="POST_DRAFT", view="HISTORICAL_GLOBAL",
                                    requested_replay_tick=100634, cache_dir=folder)
    with pytest.raises(ValueError, match="requested replay tick"):
        module.build_radiant_win_row(snapshot, features, phase="POST_DRAFT", view="HISTORICAL_GLOBAL",
                                    requested_replay_tick=None, cache_dir=folder)


def test_validates_once_and_is_read_only(data, monkeypatch):
    payload = data[4](False)
    snapshot, features, _, folder, _ = data
    before = deepcopy((snapshot, features, payload))
    files = {p.name: p.read_bytes() for p in folder.iterdir()}
    original, calls = module.validate_historical_features, []
    original_projection, projections = module.project_snapshot, []

    def validate(game, record, *, phase, cache_dir):
        calls.append(phase)
        return original(game, record, phase=phase, cache_dir=cache_dir)

    def project(game, view, **kwargs):
        projections.append(game)
        return original_projection(game, view, **kwargs)

    monkeypatch.setattr(module, "validate_historical_features", validate)
    monkeypatch.setattr(module, "project_snapshot", project)
    built = row(data, opendota_match=payload)
    assert calls == ["POST_DRAFT"] and len(projections) == 1 and projections[0] is snapshot
    built["X"]["historical"]["players"][0]["prior_match_count"] = 999
    built["metadata"]["historical_metadata"]["experience"]["coverage"].clear()
    assert (snapshot, features, payload) == before
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == files


@pytest.mark.parametrize("time,tick,expected", [
    (Decimal("12.0334000000000000000000000001"), 201, (
        "0bfff7ca0f7ff605e3c0131893c0234d3ccfcbf1507629c879157a97dd25b725",
        "2d1513b09d1937a0f41d5fe5355d2455074d2878db4bda3c6646768d169feeac",
        "f9307f91235d81665eeb82efeb6664507ec1b02f162a7b785acc8969428ebb0d",
    )),
    (Decimal("20.0334"), 200, (
        "f662fecb8a6c5353ee1a60403da1ef0ef2c93daaaeccc2ed1db486d81ce4d3e5",
        "a1ddbd5229430e5369b4280b6d701ff1f616d54929f14dabbe519efa84daa90c",
        "dcec66961eb0917128d6ad90510842e8db6f1187e5de18ef9a9d4ff5efd20c1c",
    )),
])
def test_direct_row_matches_original_pipeline(data, time, tick, expected):
    _, features, _, folder, label = data
    write_sources(folder)
    mid = str(features["match_id"])
    match, economy, pov, sources = load_snapshot_sources(folder, mid, MATCH_SOURCES[mid])
    economy.extend([
        dict(economy[0], actual_game_time_seconds=Decimal("5"), replay_tick=301, radiant_net_worth=9000),
        dict(economy[0], actual_game_time_seconds=Decimal("25"), replay_tick=190, radiant_net_worth=9999),
    ])
    prepared = prepare_historical_observations(match, economy, pov, **sources)
    snapshot = select_historical_snapshot(prepared, time, requested_replay_tick=tick)
    assert snapshot.observations["economy"].replay_tick == 100
    payload = label(False)
    for (view, observer), digest in zip(module.VIEWS.items(), expected, strict=True):
        built = module.build_radiant_win_row(snapshot, features, phase="POST_DRAFT", view=view,
            requested_replay_tick=tick, opendota_match=payload, cache_dir=folder)
        assert built["y"] is False and built["metadata"]["game_time_seconds"] == time
        if observer:
            assert set(built["metadata"]["availability"]["observations"]) == {"pov", "pov_enemy_positions"}
            assert set(built["X"]["historical"]["teams"]) == {observer}
            assert "radiant_net_worth" not in built["X"]["game"]
        else:
            assert built["X"]["game"]["radiant_net_worth"] == 500
        # Full X/y/metadata from d6ea584, with exact Decimal values serialized as strings.
        encoded = json.dumps(built, sort_keys=True, default=str, separators=(",", ":"), allow_nan=False).encode()
        assert hashlib.sha256(encoded).hexdigest() == digest


def test_direct_features_still_reject_inexact_source_numbers(data):
    snapshot, *_ = data
    snapshot.observations["economy"].values["radiant_current_gold"] = 1.1
    with pytest.raises(ValueError, match="exact finite number"):
        row(data)
