from collections import Counter
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.analytics.historical_experience import HALF_LIFE_SECONDS
from tests.history_test_helpers import load_postgres_schema
from tests.test_historical_experience import NOW, contexts  # noqa: F401 -- shared local-cache fixture
from tests.test_historical_team_performance import match
from tools import export_historical_features as cli


@pytest.fixture
def local(request, tmp_path_factory, monkeypatch):
    make, cache = request.getfixturevalue("contexts")
    output = tmp_path_factory.mktemp("feature-output")
    checkpoint = cache / "manifest.json"
    state = dict(matches={})

    def add(mid, time=NOW, *, status="PARSE_OK", **kwargs):
        value = make(mid, time, **kwargs)
        state["matches"][str(mid)] = dict(match_id=mid, status=status, dem_sha256=value["replay_sha256"])
        checkpoint.write_text(json.dumps(state))
        return value

    add(1000)
    monkeypatch.setattr(cli, "OUTPUT", output)
    monkeypatch.setattr(cli, "CHECKPOINT", checkpoint)
    monkeypatch.setattr(cli, "DEFAULT_CACHE_DIR", cache)
    return add, cache, output, state, checkpoint


@pytest.fixture
def database(monkeypatch):
    rows = [match(1, win=False), match(2, end=NOW-12*3600)]
    connections, queries = [], []

    @contextmanager
    def connect(**options):
        connections.append(options)

        def execute(query):
            queries.append(query)
            return SimpleNamespace(fetchall=lambda: list(rows))

        yield SimpleNamespace(execute=execute)

    monkeypatch.setattr(cli, "postgres_connection_options_from_env", lambda: dict(host="unused"))
    monkeypatch.setattr(cli.psycopg, "connect", connect)
    return rows, connections, queries


def read_records(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_dry_run_reads_contexts_checkpoint_and_catalog_only_once(local, database, capsys, monkeypatch):
    add, cache, output, _, checkpoint = local
    add(2000, NOW+10)
    add(3000, NOW+20)
    add(4000, NOW+30)
    add(5, NOW-HALF_LIFE_SECONDS, status="PARSE_ERROR")
    reads = Counter()
    read = Path.read_text

    def record_read(path, *args, **kwargs):
        reads[path] += 1
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", record_read)
    assert cli.main(["--limit", "3"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["mode"] == "DRY_RUN" and report["out"] is None
    assert report["target_matches"] == 3 and report["available_context_matches"] == 5
    assert [row["match_id"] for row in report["targets"]] == [1000, 2000, 3000]
    assert report["targets"][0]["eligible_prior_matches"] == 1  # Limit does not truncate history.
    assert reads == Counter([checkpoint, *cache.glob("*.context.json")])
    _, connections, queries = database
    assert queries == [cli.QUERY]
    assert len(connections) == 1 and "default_transaction_read_only=on" in connections[0]["options"]
    assert list(output.iterdir()) == []


def test_export_matches_legacy_jsonl_byte_for_byte(local, database):
    add, _, output, _, _ = local
    add(1001, NOW-HALF_LIFE_SECONDS)
    add(1002, NOW)
    add(1003, NOW+1)
    add(1004, None, teams=(None, 20), accounts=[None, *range(101, 110)])
    database[0][:] = [match(1, win=False), match(2, end=NOW-86400), match(3, win=None),
                      dict(match(1000), start_time=NOW), match(1, win=False)]
    path = output / "historical-match-features.jsonl"
    assert cli.main(["--out", str(path), "--match-id", "1004", "--match-id", "1000", "--match-id", "1000"]) == 0
    record, unknown = read_records(path)
    assert record["match_id"] == 1000 and unknown["match_id"] == 1004
    assert record["half_life_days"] == 45
    assert record["player_features"][0]["decayed_prior_hero_match_count"] == 0.5
    assert record["team_features"]["RADIANT"]["performance"]["weighted_matches"] == 0.5
    assert record["team_features"]["RADIANT"]["performance"]["weighted_win_fraction"] == 0
    assert record["team_features"]["DIRE"]["performance"]["weighted_win_fraction"] == 1
    assert record["metadata"]["experience"]["coverage"]["excluded"]["same_start_time"] == 1
    assert record["metadata"]["performance"]["buffer_coverage"]["excluded"]["within_buffer"] == 1
    assert record["metadata"]["performance"]["coverage"]["excluded"]["unknown_result"] == 1
    assert unknown["start_time"] is unknown["player_features"][0]["prior_match_count"] is None
    assert unknown["team_features"]["RADIANT"]["performance"]["weighted_win_fraction"] is None
    # Captured from the three-stage export/merge code at ad18d7d on these inputs.
    assert sha256(path.read_bytes()).hexdigest() == "023a301f14c0550f1442792fe8be7a902146fab228cacc018cb65695db7e29cd"


def test_strict_result_cutoff_and_distinct_start_based_experience(local, database):
    add, _, output, _, _ = local
    add(900, NOW-1)  # Known participant before target start, but the result is ineligible.
    database[0][:] = [match(1, end=NOW-86400), match(2, end=NOW-86401, win=False), match(900, end=NOW+1)]
    path = output / "subset.jsonl"
    assert cli.main(["--match-id", "1000", "--out", str(path)]) == 0
    record, = read_records(path)
    radiant = record["team_features"]["RADIANT"]
    assert radiant["experience"]["prior_match_count"] == 1
    assert radiant["performance"]["prior_match_count"] == radiant["performance"]["losses"] == 1
    assert record["metadata"]["performance"]["buffer_coverage"]["excluded"] == dict(
        target_match=0, unknown_timing=0, estimated_end_not_before_target=1, within_buffer=1,
    )


def test_deterministic_order_and_unchanged_sources(local, database):
    add, cache, output, state, checkpoint = local
    add(50, None)
    add(10, NOW)
    add(20, NOW-1)
    path = output / "result.jsonl"
    original_cache = {p: p.read_bytes() for p in cache.glob("*.context.json")}
    assert cli.main(["--out", str(path)]) == 0
    first = path.read_bytes()
    assert [r["match_id"] for r in read_records(path)] == [20, 10, 1000, 50]
    state["matches"] = dict(reversed(list(state["matches"].items())))
    checkpoint.write_text(json.dumps(state))
    original_checkpoint = checkpoint.read_bytes()
    database[0].reverse()
    assert cli.main(["--out", str(path)]) == 0
    assert path.read_bytes() == first
    assert checkpoint.read_bytes() == original_checkpoint
    assert {p: p.read_bytes() for p in original_cache} == original_cache


@pytest.mark.parametrize("damage", ["key", "sha", "missing_cache", "duplicate", "checksum", "side", "account",
                                     "catalog_start_time", "catalog_radiant_team_id", "catalog_dire_team_id",
                                     "historical_result", "non_boolean"])
def test_invalid_sources_do_not_replace_existing_result(local, database, capsys, damage):
    add, cache, output, state, checkpoint = local
    target = output / "result.jsonl"
    target.write_text("previous result\n")
    cached = cache / "1000.context.json"
    if damage in ("key", "sha"):
        if damage == "key":
            state["matches"]["1"] = state["matches"].pop("1000")
        else:
            state["matches"]["1000"]["dem_sha256"] = "d" * 64
        checkpoint.write_text(json.dumps(state))
    elif damage == "missing_cache":
        cached.unlink()
    elif damage == "duplicate":
        entry = json.dumps(state["matches"]["1000"])
        checkpoint.write_text(f'{{"matches":{{"1000":{entry},"1000":{entry}}}}}')
    elif damage in ("checksum", "side"):
        data = json.loads(cached.read_text())
        data["players"][0]["team"] = "DIRE"
        if damage == "side":
            del data["content_sha256"]
            data["content_sha256"] = sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
        cached.write_text(json.dumps(data))
    elif damage == "account":
        add(1000, accounts=[100] * 10)
    elif damage.startswith("catalog_"):
        field = damage.removeprefix("catalog_")
        catalog_match = dict(match(1000), start_time=NOW)
        catalog_match[field] += 1
        database[0].append(catalog_match)
    else:
        database[0].append(match(1, win=True) if damage == "historical_result" else match(3, win=1))
    assert cli.main(["--out", str(target)]) == 1
    assert "stopped" in capsys.readouterr().err
    assert target.read_text() == "previous result\n"
    assert list(output.iterdir()) == [target]


@pytest.mark.parametrize("name", ["historical-experience.jsonl", "historical-team-performance.jsonl", "manifest.jsonl"])
def test_cli_protects_old_exports_and_checkpoint(local, database, name):
    path = local[2] / name
    path.write_text("preserve\n")
    args = ["--out", str(path)]
    if name == "manifest.jsonl":
        args += ["--checkpoint", str(path)]
    assert cli.main(args) == 1
    assert not database[1]
    assert path.read_text() == "preserve\n"


@pytest.mark.parametrize("args", [["--limit", "0"], ["--match-id", "999"]])
def test_invalid_selection_fails_before_database(local, database, args):
    assert cli.main(args) == 1
    assert not database[1]


def test_query_failure_keeps_previous_result(local, monkeypatch):
    path = local[2] / "result.jsonl"
    path.write_text("previous\n")

    def unavailable():
        raise cli.psycopg.OperationalError("Database is unavailable")

    monkeypatch.setattr(cli, "read_catalog", unavailable)
    assert cli.main(["--out", str(path)]) == 1 and path.read_text() == "previous\n"


def test_atomic_replace_failure_cleans_temp_file(local, database, monkeypatch):
    path = local[2] / "result.jsonl"
    path.write_text("previous\n")

    def fail(source, destination):
        raise OSError("atomic replacement failed")

    monkeypatch.setattr(cli.os, "replace", fail)
    assert cli.main(["--out", str(path)]) == 1 and path.read_text() == "previous\n"
    assert list(local[2].iterdir()) == [path]


def test_read_only_export_against_temporary_postgres(local, postgres_db):
    load_postgres_schema(postgres_db, "postgres_pro_matches_schema.sql")
    postgres_db.execute("INSERT INTO opendota_pro_matches "
                        "(match_id, start_time, duration_seconds, radiant_team_id, dire_team_id, radiant_win, raw_metadata) "
                        "VALUES (%s, %s, 3600, 10, 20, false, '{}'::jsonb)", (1, NOW-HALF_LIFE_SECONDS-3600))
    postgres_db.events.clear()
    path = local[2] / "result.jsonl"
    assert cli.main(["--out", str(path)]) == 0
    record, = read_records(path)
    assert record["team_features"]["RADIANT"]["performance"]["losses"] == 1
    assert record["team_features"]["DIRE"]["performance"]["weighted_wins"] == 0.5
    assert postgres_db.events == [cli.QUERY]
    assert "default_transaction_read_only=on" in postgres_db.calls[0]["options"]
