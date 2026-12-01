from dataclasses import replace
from datetime import datetime, timezone, timedelta
import csv
import json
from pathlib import Path
import subprocess
import sys

import psycopg
import pytest

from app.replay_pov_features import extract_pov_features
from tests.history_test_helpers import compact_fixture, load_postgres_schema
from tests.test_replay_pov_features import _inputs
from tools import import_replay_batch as cli


def test_replay_entry_points_do_not_load_sqlite_storage():
    subprocess.run(
        [sys.executable, "-B", "-c", """
import sys
import app.cli
import tools.import_replay_batch

for name in ("sqlite3", "_sqlite3"):
    assert name not in sys.modules, name
"""],
        check=True,
    )


AT = datetime(2026, 10, 26, tzinfo=timezone.utc)
PER_MATCH_COUNTS = [1, 2, 4, 20, 0, 2, 20, 20]


@pytest.fixture
def sources(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setattr(cli, "OUTPUT", tmp_path / "output")

    def make(mid):
        folder = tmp_path / "output" / str(mid)
        folder.mkdir(parents=True)
        dem = folder / f"{mid}.dem"
        dem.write_bytes(b"PBDEMS2\0" + str(mid).encode())
        sha = cli.sha256(dem)
        compact = compact_fixture(mid)
        compact["replay_sha256"] = sha
        spatial, visibility = _inputs(0.0002, 60.0003)
        clocks = ("clock_normalization_method", "zero_replay_tick", "pause_ticks",
                  "pause_seconds", "pause_witnessed", "game_end_time_seconds")
        for doc in (spatial, visibility):
            doc.update(match_id=mid, replay_sha256=sha,
                       **{k: compact[k] for k in clocks})
        spatial["coordinate_system"]["units"] = "Source 2 world units"
        metadata = dict(match_id=mid, leagueid=19719, start_time=1780000000,
                        duration=65, radiant_team_id=101, dire_team_id=202,
                        radiant_win=True, series_id=123,
                        league=dict(leagueid=19719, name="Selected league"))
        for name, doc in ((f"{mid}.compact.json", compact),
                          (f"{mid}.compact.spatial.json", spatial),
                          (f"{mid}.compact.visibility.json", visibility),
                          ("opendota.json", metadata)):
            (folder / name).write_text(json.dumps(doc))
        extract_pov_features(folder / f"{mid}.compact.spatial.json",
                             folder / f"{mid}.compact.visibility.json", folder / "pov")
        files = sorted(p for p in folder.rglob("*") if p.is_file())
        return dict(match_id=mid, league_id=19719, status="PARSE_OK", existing=False,
                    dem_path=str(dem.relative_to(tmp_path)), dem_sha256=sha,
                    channels=dict(economy_snapshots=2, pov_team_rows=4),
                    artifacts=[dict(path=str(p.relative_to(tmp_path)), sha256=cli.sha256(p))
                               for p in files])
    return make


def prepare_channel(record, channel):
    mid, sha, *artifacts = record
    entry = dict(match_id=mid, league_id=19719, dem_path=cli.OUTPUT / str(mid) / f"{mid}.dem",
                 dem_sha256=sha, artifacts=artifacts)
    return getattr(cli.prepare(entry, AT, channel=channel), channel)


def manifest(path, entries):
    path.write_text(json.dumps(dict(matches={str(e["match_id"]): e for e in entries})))
    return path


def refresh(entry, root, suffix):
    item = next(a for a in entry["artifacts"] if a["path"].endswith(suffix))
    item["sha256"] = cli.sha256(root / item["path"])


def test_manifest_status_filter_and_identity_conflicts(sources, tmp_path):
    one, two = sources(1), sources(2)
    first = manifest(tmp_path / "output/first.json", [one])
    second = manifest(tmp_path / "output/second.json", [dict(one, existing=True), two,
        dict(match_id=3, status="PARSE_ERROR"), dict(match_id=4, status="RETRYABLE_ERROR")])
    entries, excluded = cli.discover([first, second])
    assert [e["match_id"] for e in entries] == [1, 2]
    assert len(excluded) == 3
    second = manifest(second, [dict(one, existing=True, dem_sha256="f" * 64)])
    with pytest.raises(ValueError, match="Conflicting manifest"):
        cli.discover([first, second])


def test_prepare_preserves_actual_time_null_and_original_sources(sources, tmp_path, monkeypatch):
    entry = sources(1)
    hashes = {a["path"]: a["sha256"] for a in entry["artifacts"]}
    reads = []
    read_bytes = Path.read_bytes

    def record_read(path):
        reads.append(path)
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", record_read)
    bundle = cli.prepare(entry, AT)
    assert len(reads) == len(set(reads)) == 6
    assert bundle.match.source_match_id == "1"
    assert bundle.match.team_a_name == "RAD" and bundle.match.winner_side == "team_a"
    assert bundle.match.ended_at is None and bundle.match.best_of is None
    assert bundle.match.series_source_id == "123"
    assert bundle.economy[0]["actual_game_time_seconds"] == 0.0002
    assert bundle.economy[1]["actual_game_time_seconds"] == 60.0003
    assert [r["pov_team"] for r in bundle.pov[:2]] == ["RADIANT", "DIRE"]
    assert all(r["nearest_visible_enemy_distance"] is None for r in bundle.pov)
    assert all(r["replay_sha256"] == entry["dem_sha256"] for r in bundle.pov)
    assert bundle.retained["hero_rows"] == 20
    assert bundle.retained["spatial_snapshots"] == 2
    assert bundle.retained["enemy_observation_rows"] == 20
    assert all(cli.sha256(tmp_path / path) == digest for path, digest in hashes.items())


def test_selected_channel_ignores_unneeded_artifacts_but_checks_its_own_sha(sources, tmp_path):
    entry = sources(1)
    (tmp_path / "output/1/pov/enemy_observations.csv").unlink()
    assert len(cli.prepare(entry, AT, channel="heroes").heroes.heroes) == 20
    with pytest.raises(ValueError, match="enemy_observations.csv"):
        cli.prepare(entry, AT)
    (tmp_path / "output/1/1.compact.json").write_text("{}")
    with pytest.raises(ValueError, match="Artifact SHA mismatch"):
        cli.prepare(entry, AT, channel="heroes")


@pytest.mark.parametrize("damage", ["sha", "match", "sidecar", "pov"])
def test_bad_sources_are_rejected_before_database_use(sources, tmp_path, damage):
    entry = sources(1)
    folder = tmp_path / "output/1"
    if damage == "sha":
        (folder / "1.compact.json").write_text("{}")
    elif damage == "match":
        path = folder / "opendota.json"
        doc = json.loads(path.read_text())
        doc["match_id"] = 2
        path.write_text(json.dumps(doc))
        refresh(entry, tmp_path, "/opendota.json")
    elif damage == "sidecar":
        path = folder / "1.compact.spatial.json"
        doc = json.loads(path.read_text())
        doc["replay_sha256"] = "f" * 64
        path.write_text(json.dumps(doc))
        refresh(entry, tmp_path, ".compact.spatial.json")
    else:
        path = folder / "pov/team_pov_features.csv"
        with path.open() as stream:
            reader = csv.DictReader(stream)
            rows = list(reader)
            columns = reader.fieldnames
        rows[0]["own_team_spread"] = "12345"
        with path.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=columns)
            writer.writeheader()
            writer.writerows(rows)
        refresh(entry, tmp_path, "/team_pov_features.csv")
    with pytest.raises(ValueError):
        cli.prepare(entry, AT)


def test_different_source_durations_are_diagnostic_not_invented_end_time(sources, tmp_path):
    entry = sources(1)
    path = tmp_path / "output/1/opendota.json"
    doc = json.loads(path.read_text())
    doc["duration"] = 64
    path.write_text(json.dumps(doc))
    refresh(entry, tmp_path, "/opendota.json")
    bundle = cli.prepare(entry, AT)
    assert bundle.match.ended_at is None
    assert bundle.retained["duration_disagreement"]["opendota_duration_seconds"] == 64
    assert bundle.retained["duration_disagreement"]["compact_game_end_time_seconds"] == "65.0"
    assert bundle.economy[-1]["actual_game_time_seconds"] == 60.0003


@pytest.mark.parametrize(("field", "value", "message"), [
    ("best_of", 2**40, "PostgreSQL INTEGER"),
    ("winner_side", "unknown", "winner_side"),
    ("started_at", datetime(2026, 1, 1), "timezone"),
    ("status", "bad\x00text", "NUL"),
])
def test_invalid_catalog_values_fail_before_writing(sources, field, value, message):
    match = cli.prepare(sources(1), AT, channel="core").match
    with pytest.raises(ValueError, match=message):
        cli.validate_matches([replace(match, **{field: value})])


@pytest.fixture
def database(postgres_db):
    load_postgres_schema(postgres_db, "postgres_economy_schema.sql", "postgres_pov_schema.sql",
                         "postgres_heroes_schema.sql", "postgres_spatial_schema.sql",
                         "postgres_enemy_observations_schema.sql")
    postgres_db.events.clear()
    return postgres_db


def counts(database):
    return [database.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for tables in cli.CHANNELS.values() for table in tables]


def test_shared_transaction_and_idempotence_preserve_first_ingestion(sources, database):
    bundle = cli.prepare(sources(1), AT)
    inserted = cli.apply_bundle(database, bundle)
    assert list(inserted.values()) == PER_MATCH_COUNTS
    repeat = replace(bundle, match=replace(bundle.match, ingested_at=AT + timedelta(days=1)))
    assert list(cli.apply_bundle(database, repeat).values()) == [0] * 8
    assert counts(database) == PER_MATCH_COUNTS
    assert not any("CREATE" in e for e in database.events)
    actual = database.execute("SELECT ingested_at FROM historical_matches").fetchone()[0]
    assert actual == AT


def test_enemy_failure_rolls_back_every_channel_and_preserves_previous(sources, database):
    first, second = cli.prepare(sources(1), AT), cli.prepare(sources(2), AT)
    cli.apply_bundle(database, first)
    database.execute(f"ALTER TABLE {cli.enemy.TABLE} "
                     "ADD CONSTRAINT test_reject_match CHECK (source_match_id <> '2')")
    with pytest.raises(psycopg.IntegrityError):
        cli.apply_bundle(database, second)
    assert counts(database) == PER_MATCH_COUNTS
    assert database.execute("SELECT source_match_id FROM historical_matches").fetchall() == [("1",)]


def test_conflicting_data_is_not_overwritten(sources, database):
    bundle = cli.prepare(sources(1), AT)
    cli.apply_bundle(database, bundle)
    database.execute("UPDATE historical_match_economy_snapshots SET radiant_net_worth=99999")
    with pytest.raises(ValueError, match="conflict"):
        cli.apply_bundle(database, bundle)
    assert counts(database) == PER_MATCH_COUNTS
    assert database.execute("SELECT MIN(radiant_net_worth) FROM historical_match_economy_snapshots").fetchone()[0] == 99999


def configure_main(monkeypatch, database, source_manifest):
    monkeypatch.setattr(cli, "MANIFESTS", (source_manifest,))
    return database.calls


def test_cli_preflight_is_database_read_only(sources, database, tmp_path, monkeypatch):
    path = manifest(tmp_path / "output/manifest.json", [sources(1)])
    calls = configure_main(monkeypatch, database, path)
    assert cli.main([]) == 0
    assert calls[0]["options"] == "-c default_transaction_read_only=on"
    assert len(calls) == 1 and counts(database) == [0] * len(PER_MATCH_COUNTS)
    assert all(e.startswith(("SELECT", "SET TRANSACTION")) for e in database.events)


def test_missing_channel_tables_are_created_only_on_apply(sources, postgres_db, tmp_path, monkeypatch):
    path = manifest(tmp_path / "output/manifest.json", [sources(1)])
    configure_main(monkeypatch, postgres_db, path)
    assert cli.main([]) == 0
    assert postgres_db.execute("SELECT to_regclass(%s)", (cli.enemy.TABLE,)).fetchone() == (None,)
    assert cli.main(["--apply"]) == 0
    assert counts(postgres_db) == PER_MATCH_COUNTS


@pytest.mark.parametrize("destination", ["manifest", "compact", "dem"])
def test_report_never_overwrites_source_files(sources, database, tmp_path, monkeypatch, destination):
    entry = sources(1)
    path = manifest(tmp_path / "output/manifest.json", [entry])
    calls = configure_main(monkeypatch, database, path)
    target = path if destination == "manifest" else tmp_path / "output/1" / (
        "1.compact.json" if destination == "compact" else "1.dem"
    )
    before = target.read_bytes()
    with pytest.raises(SystemExit) as exc:
        cli.main(["--apply", "--report", str(target)])
    assert exc.value.code == 2
    assert target.read_bytes() == before
    assert not calls and counts(database) == [0] * len(PER_MATCH_COUNTS)


def test_cli_limit_resume_and_repeated_import(sources, database, tmp_path, monkeypatch):
    path = manifest(tmp_path / "output/manifest.json", [sources(1), sources(2)])
    configure_main(monkeypatch, database, path)
    for _ in range(2):
        assert cli.main(["--apply", "--limit", "1"]) == 0
    assert counts(database) == [2 * count for count in PER_MATCH_COUNTS]
    assert cli.main(["--apply"]) == 0
    report = json.loads((tmp_path / "output/postgres-replay-import/report.json").read_text())
    assert all(r["status"] == "SKIPPED" for r in report["matches"])


def test_cli_records_failure_but_commits_later_match(sources, database, tmp_path, monkeypatch):
    path = manifest(tmp_path / "output/manifest.json", [sources(1), sources(2)])
    configure_main(monkeypatch, database, path)
    database.execute("ALTER TABLE historical_match_pov_snapshots "
                     "ADD CONSTRAINT test_reject_match CHECK (source_match_id <> '1')")
    assert cli.main(["--apply"]) == 1
    assert counts(database) == PER_MATCH_COUNTS
    assert database.execute("SELECT source_match_id FROM historical_matches").fetchall() == [("2",)]
    report = json.loads((tmp_path / "output/postgres-replay-import/report.json").read_text())
    assert report["errors"][0]["match_id"] == "1"
    assert report["matches"][0]["match_id"] == "2"


def test_early_match_recovers_core_with_local_metadata_then_other_channels(sources, database, tmp_path, monkeypatch):
    entry = sources(1)
    entry["existing"] = True
    entry["artifacts"] = [a for a in entry["artifacts"]
                          if not a["path"].endswith(("opendota.json", cli.VISIBILITY, ".dem"))]
    dem = tmp_path / "local-data/replays/1.dem"
    dem.parent.mkdir(parents=True)
    (tmp_path / entry["dem_path"]).rename(dem)
    entry["dem_path"] = str(dem.relative_to(tmp_path))
    selection = tmp_path / "output/selection.json"
    selection.write_text(json.dumps({"selected": json.loads((tmp_path / "output/1/opendota.json").read_text())}))
    path = manifest(tmp_path / "output/manifest.json", [entry])
    configure_main(monkeypatch, database, path)
    assert cli.main(["--apply", "--match-id", "1", "--channel", "core"]) == 1
    assert cli.main(["--apply", "--match-id", "1", "--channel", "core", "--metadata", str(selection)]) == 0
    assert counts(database) == PER_MATCH_COUNTS[:3] + [0] * 5
    assert cli.main(["--apply", "--match-id", "1"]) == 0
    assert counts(database) == PER_MATCH_COUNTS
