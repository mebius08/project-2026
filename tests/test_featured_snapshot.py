from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
import hashlib
import json

import pytest

from app.analytics.featured_snapshot import validate_historical_features
from app.analytics.historical_snapshot import (
    ECONOMY_FIELDS, HERO_METRICS, HistoricalObservation, MatchIdentity, build_historical_snapshot,
)
from tools.export_historical_features import build_records, load_contexts


@pytest.fixture
def inputs(tmp_path):
    mid = 8960991322
    players = [dict(player_slot=i, opendota_player_slot=i if i < 5 else 128+i-5,
                    team="RADIANT" if i < 5 else "DIRE", hero_id=i+1, account_id=2**53+i+1)
               for i in range(10)]
    cache = dict(schema_version=1, match_id=mid, replay_sha256="a" * 64,
        start_time=1787486918, league_id=19719, radiant_team_id=101, dire_team_id=202,
        players=players, picks_bans=[dict(is_pick=True, team="DIRE", hero_id=6, order=1),
                                   dict(is_pick=False, team="RADIANT", hero_id=20, order=0)],
        patch=60, provenance=dict(kind="HISTORICAL_MATCH_CONTEXT", metadata_source="LOCAL_JSON",
            metadata_path="saved/opendota.json", metadata_payload_sha256="b" * 64,
            compact_path="saved/match.compact.json", compact_sha256="c" * 64,
            endpoint=f"https://api.opendota.com/api/matches/{mid}", retrieved_at_utc=None,
            availability="HISTORICAL; LIVE/PREDRAFT availability not established"))
    def save():
        cache["content_sha256"] = hashlib.sha256(json.dumps(
            {k: v for k, v in cache.items() if k != "content_sha256"},
            sort_keys=True, allow_nan=False,
        ).encode()).hexdigest()
        (tmp_path / f"{mid}.context.json").write_text(json.dumps(cache))
    save()
    time = Decimal("2280.000200000000000000000000001")
    observed = Decimal("2270.033400000000000000000000001")
    heroes = [dict(player_slot=p["player_slot"], team=p["team"], hero_id=p["hero_id"],
                   hero_name=f"hero_{p['hero_id']}", items=None,
                   **{name: None for name in HERO_METRICS}) for p in players]
    spatial = [dict(player_slot=p["player_slot"], team=p["team"], hero_id=p["hero_id"],
                    x=None, y=None, position_status="HERO_NOT_ALIVE", life_state=2)
               for p in players]
    economy = dict(actual_game_time_seconds=observed, replay_tick=100335,
                   **{name: None for name in ECONOMY_FIELDS})
    snapshot = build_historical_snapshot(
        MatchIdentity("replay_clarity", str(mid)), time, [economy], [],
        hero_records=[dict(source_game_time_seconds=observed, replay_tick=100335, players=heroes)],
        spatial_records=[dict(source_game_time_seconds=observed, replay_tick=100335,
                              replay_sha256="a" * 64, players=spatial)],
        enemy_records=[], requested_replay_tick=100634, replay_sha256="a" * 64,
    )
    return mid, snapshot, cache, save, tmp_path


@pytest.fixture
def example(request):
    mid, snapshot, cache, save, folder = request.getfixturevalue("inputs")
    (record,), _ = build_records(load_contexts(folder), [mid], [])
    return snapshot, record, cache, save, folder


def validate(example):
    snapshot, record, _, _, folder = example
    return validate_historical_features(snapshot, record, phase="POST_DRAFT", cache_dir=folder)


def test_preserves_snapshot_features_provenance_decimal_and_read_only_inputs(example):
    snapshot, record, _, _, folder = example
    original_snapshot, original_record = deepcopy(snapshot), deepcopy(record)
    files = {p.name: p.read_bytes() for p in folder.iterdir()}
    context = validate(example)
    assert context["provenance"] == "HISTORICAL_POST_DRAFT_CONTEXT"
    assert context["players"][0]["account_id"] == 2**53 + 1
    assert snapshot.requested_game_time_seconds == Decimal("2280.000200000000000000000000001")
    assert snapshot.observations["heroes"].replay_tick == 100335
    assert snapshot.observations["heroes"].age_seconds == Decimal("9.9668")
    assert snapshot.observations["heroes"].origin == "HISTORICAL_ORACLE"
    assert snapshot.observations["pov"].origin == "HISTORICAL_TEAM_POV"
    assert snapshot.observations["pov"].values is None
    assert "account_id" not in snapshot.observations["heroes"].values["players"][0]
    context["players"][0]["account_id"] = 999
    assert snapshot == original_snapshot and record == original_record
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == files


def test_reads_context_once_and_requires_explicit_phase(example, monkeypatch):
    from app.analytics import featured_snapshot as module
    snapshot, record, _, _, folder = example
    with pytest.raises(TypeError, match="phase"):
        validate_historical_features(snapshot, record, cache_dir=folder)
    with pytest.raises(TypeError, match="positional"):
        validate_historical_features(snapshot, record, "POST_DRAFT", cache_dir=folder)
    calls = []
    original = module.load_historical_match_context

    def load(mid, *, cache_dir):
        calls.append((mid, cache_dir))
        return original(mid, cache_dir=cache_dir)

    monkeypatch.setattr(module, "load_historical_match_context", load)
    validate(example)
    assert calls == [(record["match_id"], folder)]


@pytest.mark.parametrize("phase", [None, True, "LIVE", "DRAFT", "PRE_DRAFT"])
def test_wrong_phase_is_rejected_before_cache_access(example, phase):
    snapshot, record, _, _, folder = example
    with pytest.raises(ValueError, match="POST_DRAFT"):
        validate_historical_features(snapshot, record, phase=phase, cache_dir=folder / "absent")


@pytest.mark.parametrize("damage", ["match_id", "sha", "time", "team", "player_team", "side", "hero", "account", "duplicate_slot", "live", "outcome", "nested_outcome", "policy"])
def test_incompatible_records_fail_without_changing_snapshot(example, damage):
    snapshot, record, _, _, _ = example
    before = deepcopy(snapshot)
    if damage == "match_id":
        record["match_id"] += 1
    elif damage == "sha":
        record["replay_sha256"] = "d"*64
    elif damage == "time":
        record["start_time"] += 1
    elif damage == "team":
        record["team_features"]["RADIANT"]["team_id"] = 999
    elif damage == "player_team":
        record["player_features"][0]["team_id"] = 999
    elif damage == "side":
        record["player_features"][0]["team"] = "DIRE"
    elif damage == "hero":
        record["player_features"][0]["hero_id"] = 999
    elif damage == "account":
        record["player_features"][0]["account_id"] = 999
    elif damage == "duplicate_slot":
        record["player_features"][1]["player_slot"] = 0
    elif damage == "live":
        record["context_provenance"] = "LIVE"
    elif damage == "outcome":
        record["radiant_win"] = True
    elif damage == "nested_outcome":
        record["team_features"]["RADIANT"]["performance"]["future_target"] = 1
    else:
        record["metadata"]["performance"]["temporal_policy"]["result_availability_proven"] = True
    with pytest.raises(ValueError):
        validate(example)
    assert snapshot == before


def test_nulls_and_statuses_are_retained_without_borrowing_known_values(example):
    _, record, _, _, _ = example
    record["team_features"]["RADIANT"]["team_id"] = None
    for player in record["player_features"][:5]:
        player["team_id"] = None
    record["player_features"][0].update(account_id=None, hero_id=None, prior_match_count=None,
                                       decayed_prior_match_count=None, status="UNKNOWN_ID")
    record["team_features"]["RADIANT"]["performance"].update(weighted_win_fraction=None,
                                                               status="NO_OBSERVED_HISTORY")
    before = deepcopy(record)
    validate(example)
    assert record == before


@pytest.mark.parametrize("omit", [True, False])
def test_absent_feature_sha_remains_unverified_and_is_not_filled(example, omit):
    _, record, _, _, _ = example
    if omit:
        del record["replay_sha256"]
    else:
        record["replay_sha256"] = None
    before = deepcopy(record)
    validate(example)
    assert record == before


def test_direct_game_feature_conflict_is_checked_even_if_context_hero_unknown(example):
    _, record, cache, save, _ = example
    cache["players"][0]["hero_id"] = None
    save()
    record["player_features"][0]["hero_id"] = 999
    with pytest.raises(ValueError, match="hero_id mismatch"):
        validate(example)


def test_snapshot_sha_and_side_are_checked_by_existing_composer(example):
    snapshot, _, _, _, _ = example
    snapshot.observations["spatial_global"].values["replay_sha256"] = "e"*64
    with pytest.raises(ValueError, match="SHA mismatch"):
        validate(example)


@pytest.mark.parametrize("location", ["frame", "hero"])
def test_optional_snapshot_team_ids_cannot_contradict_features(example, location):
    snapshot, _, _, _, _ = example
    values = snapshot.observations["heroes"].values
    if location == "frame":
        values["radiant_team_id"] = 999
    else:
        values["players"][0]["team_id"] = 999
    with pytest.raises(ValueError, match="team_id mismatch"):
        validate(example)


def test_foreign_snapshot_source_cannot_be_used_as_live_or_another_namespace(example):
    snapshot, record, _, _, folder = example
    foreign = replace(snapshot, match=MatchIdentity("live", str(record["match_id"])))
    with pytest.raises(ValueError, match="source mismatch"):
        validate_historical_features(foreign, record, phase="POST_DRAFT", cache_dir=folder)


def test_unknown_or_live_channel_is_not_promoted_to_historical(example):
    snapshot, record, _, _, _ = example
    snapshot.observations["outcome"] = HistoricalObservation("POST_GAME", "AVAILABLE", None, None, None, {})
    with pytest.raises(ValueError, match="channel or provenance"):
        validate(example)


@pytest.mark.parametrize("channel, field, value", [
    ("heroes", "hero_id", 999), ("heroes", "team", "DIRE"),
    ("heroes", "player_slot", 99), ("heroes", "account_id", 999),
    ("heroes", "source_match_id", "1"), ("spatial_global", "hero_id", 999),
])
def test_actor_links_must_agree_without_fallback(example, channel, field, value):
    snapshot, record, _, _, _ = example
    snapshot.observations[channel].values["players"][0][field] = value
    with pytest.raises(ValueError, match="mismatch|not present"):
        validate(example)


def test_enemy_identity_and_observer_sides_are_checked_without_adding_accounts(example):
    snapshot, record, _, _, _ = example
    row = dict(source="replay_clarity", source_match_id=str(record["match_id"]), replay_sha256="a" * 64,
               pov_team="RADIANT", enemy_player_slot=5, enemy_hero_id=6, enemy_team="DIRE",
               current_x=None, current_y=None, last_seen_x=Decimal("1.01"),
               last_seen_y=Decimal("2.02"), last_seen_game_time_seconds=Decimal("2260.0001"))
    observation = HistoricalObservation("HISTORICAL_TEAM_POV", "AVAILABLE", Decimal("2270.0334"),
                                        100335, Decimal("9.9668"), {"RADIANT": [row], "DIRE": []})
    snapshot.observations["pov_enemy_positions"] = observation
    validate(example)
    assert snapshot.observations["pov_enemy_positions"] == observation
    assert "account_id" not in row
    row["enemy_hero_id"] = 999
    with pytest.raises(ValueError, match="hero_id mismatch"):
        validate(example)
    row["enemy_hero_id"], row["pov_team"] = 6, "DIRE"
    with pytest.raises(ValueError, match="observer side mismatch"):
        validate(example)
