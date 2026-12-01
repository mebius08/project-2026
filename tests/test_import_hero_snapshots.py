from decimal import Decimal
import json

import psycopg
import pytest

from tests.history_test_helpers import load_postgres_schema, seed_match_parents
from tests.test_import_replay_batch import sources as sources
from tools import import_hero_snapshots as cli


@pytest.fixture
def inputs(sources, tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setattr(cli, "OUTPUT", tmp_path / "output")

    def make(mid=1):
        entry = sources(mid)
        artifact = next(a for a in entry["artifacts"] if a["path"].endswith(".compact.json"))
        path = tmp_path / artifact["path"]
        raw = json.loads(path.read_text())
        raw["radiant_team_id"] = None
        for frame in raw["snapshots"]:
            for hero in frame["players"]:
                hero["items"] = [dict(inventory_slot=0, item_name="CDOTA_Item_IronwoodBranch")]
        # Keep a high-precision source literal through fixture serialization.
        path.write_text(json.dumps(raw).replace('"source_game_time_seconds": 0.0002',
                                                '"source_game_time_seconds": 0.000200000000000000123456789'))
        artifact["sha256"] = cli.sha256(path)
        return entry, (mid, entry["dem_sha256"], artifact)
    return make


def test_exact_decimal_identity_null_provenance_and_slot_values(inputs):
    _, record = inputs()
    data = cli.prepare(record)
    first = dict(zip(cli.HERO_COLUMNS, data.heroes[0], strict=True))
    assert first["actual_game_time_seconds"] == Decimal("0.000200000000000000123456789")
    assert first["player_slot"] == 0 and first["hero_id"] == 1 and first["team"] == "RADIANT"
    assert first["team_source_id"] is None
    assert first["provenance"] == "HISTORICAL_ORACLE"
    assert first["clock_normalization_status"] == "PROVEN"
    assert first["current_gold_status"] == "COMPONENT_COMPLETENESS_UNVERIFIED"
    assert len(data.heroes) == len(data.items) == 20
    assert data.items[0] == ("replay_clarity", "1", 1000, 0, 0, "CDOTA_Item_IronwoodBranch")
    assert data.items[10][2] == 2800  # Same item presence in another snapshot, not a purchase.
    assert "item_id" not in cli.ITEM_COLUMNS


@pytest.mark.parametrize("damage", ["duplicate_slot", "team", "roster", "item_slot", "sha", "null_stat"])
def test_invalid_sources_never_become_valid_snapshots(inputs, tmp_path, damage):
    _, record = inputs()
    path = tmp_path / record[2]["path"]
    raw = json.loads(path.read_text())
    if damage == "duplicate_slot":
        raw["snapshots"][0]["players"][1]["player_slot"] = 0
    elif damage == "team":
        raw["snapshots"][0]["players"][0]["team"] = "DIRE"
    elif damage == "roster":
        raw["snapshots"][1]["players"][0]["hero_id"] = 111
    elif damage == "item_slot":
        raw["snapshots"][0]["players"][0]["items"].append(
            dict(inventory_slot=0, item_name="CDOTA_Item_Tango"))
    elif damage == "null_stat":
        raw["snapshots"][0]["players"][0]["level"] = None
    else:
        raw["replay_sha256"] = "f" * 64
    path.write_text(json.dumps(raw))
    record[2]["sha256"] = cli.sha256(path)
    with pytest.raises(ValueError):
        cli.prepare(record)


def test_missing_inventory_entry_is_not_filled_or_called_empty(inputs, tmp_path):
    _, record = inputs()
    path = tmp_path / record[2]["path"]
    raw = json.loads(path.read_text())
    raw["snapshots"][0]["players"][0]["items"] = []
    path.write_text(json.dumps(raw))
    record[2]["sha256"] = cli.sha256(path)
    data = cli.prepare(record)
    assert len(data.items) == 19
    assert data.heroes[0][-1] == "EXPORTED_ENTRIES_ONLY"
    assert not any(r[:4] == data.heroes[0][:4] for r in data.items)


def test_manifests_include_original_references_and_deduplicate_batches(inputs, tmp_path):
    one, _ = inputs(1)
    two, _ = inputs(2)
    p1, p2 = tmp_path / "output/first.json", tmp_path / "output/second.json"
    p1.write_text(json.dumps(dict(matches=[dict(one, status="PASSED")])))
    p2.write_text(json.dumps(dict(matches={
        "1": dict(one, existing=True), "2": dict(two, existing=True),
        "3": dict(match_id=3, status="PARSE_ERROR"),
    })))
    records, excluded, protected = cli.discover([p1, p2])
    assert [r[0] for r in records] == [1, 2]
    assert excluded == [dict(match_id=3, status="PARSE_ERROR")]
    assert p1 in protected and tmp_path / one["dem_path"] in protected
    doc = json.loads(p2.read_text())
    doc["matches"]["1"]["dem_sha256"] = "f" * 64
    p2.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="Conflicting"):
        cli.discover([p1, p2])


def seed_hero_parents(database, data):
    source, mid = "replay_clarity", str(data.match_id)
    seed_match_parents(database, source, [mid])
    frames = sorted({(row[2], float(row[4])) for row in data.heroes})
    with database.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO historical_match_economy_snapshots "
            "(source,source_match_id,actual_game_time_seconds,replay_tick,replay_sha256,"
            "radiant_net_worth,radiant_current_gold,radiant_total_xp,"
            "dire_net_worth,dire_current_gold,dire_total_xp) "
            "VALUES (%s,%s,%s,%s,%s,0,0,0,0,0,0)",
            [(source, mid, at, tick, data.replay_sha256) for tick, at in frames],
        )
    tick, at = frames[0]
    database.execute(
        "INSERT INTO historical_match_pov_snapshots "
        "(source,source_match_id,replay_sha256,actual_game_time_seconds,replay_tick,pov_team,"
        "visible_enemy_count,visible_enemy_with_position_count,hidden_enemy_count,"
        "own_team_spread_status,nearest_visible_enemy_status) "
        "VALUES (%s,%s,%s,%s,%s,'DIRE',0,0,0,'INSUFFICIENT_OWN_POSITIONS','NO_OWN_POSITION')",
        (source, mid, data.replay_sha256, at, tick),
    )
    database.execute(
        "INSERT INTO historical_match_death_predictions "
        "(source,source_match_id,replay_tick,game_time_seconds,pov_team,horizon_seconds,"
        "constant_probability,logistic_probability,target) "
        "VALUES (%s,%s,%s,%s,'DIRE',30,0.5,0.5,0)",
        (source, mid, tick, data.heroes[0][4]),
    )


@pytest.fixture
def database(postgres_db):
    load_postgres_schema(postgres_db, "postgres_economy_schema.sql", "postgres_pov_schema.sql",
                         "postgres_death_predictions_schema.sql", "postgres_pro_matches_schema.sql")
    postgres_db.execute("INSERT INTO opendota_pro_matches (match_id, raw_metadata) VALUES (999, '{}')")
    return postgres_db


def counts(database):
    return [database.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
            for table, _, _ in cli.TABLES]


def test_atomic_write_bulk_inserts_and_idempotence(inputs, database, monkeypatch):
    _, record = inputs()
    data = cli.prepare(record)
    seed_hero_parents(database, data)
    database.execute(cli.SCHEMA.read_text())
    monkeypatch.setattr(cli, 'PAGE_SIZE', 7)
    old = {t: database.execute(f'SELECT * FROM {t}').fetchall() for t in
           ('historical_matches','historical_match_economy_snapshots','historical_match_pov_snapshots','historical_match_death_predictions','opendota_pro_matches')}
    database.events.clear()
    assert list(cli.apply_match(database, data).values()) == [20, 20]
    writes = [e for e in database.events if e.startswith('INSERT')]
    assert len(writes) == 6  # Three multi-row statements per table, not 40 individual inserts.
    assert list(cli.apply_match(database, data).values()) == [0, 0]
    assert counts(database) == [20, 20]
    at, team_id = database.execute('SELECT actual_game_time_seconds,team_source_id FROM historical_match_hero_snapshots WHERE player_slot=0 AND replay_tick=1000').fetchone()
    assert Decimal(at) == Decimal('0.000200000000000000123456789') and team_id is None
    for table, values in old.items():
        assert database.execute(f'SELECT * FROM {table}').fetchall() == values


def test_inventory_error_rolls_back_heroes_and_preserves_previous_match(inputs, database):
    first, second = cli.prepare(inputs(1)[1]), cli.prepare(inputs(2)[1])
    seed_hero_parents(database, first)
    seed_hero_parents(database, second)
    database.execute(cli.SCHEMA.read_text())
    cli.apply_match(database, first)
    database.execute("ALTER TABLE historical_match_hero_items "
                     "ADD CONSTRAINT test_reject_match CHECK (source_match_id <> '2')")
    with pytest.raises(psycopg.IntegrityError):
        cli.apply_match(database, second)
    assert counts(database) == [20, 20]
    assert database.execute('SELECT DISTINCT source_match_id FROM historical_match_hero_snapshots').fetchall() == [('1',)]


def test_foreign_key_and_conflicting_values_are_not_overwritten(inputs, database):
    data = cli.prepare(inputs()[1])
    seed_hero_parents(database, data)
    database.execute(cli.SCHEMA.read_text())
    bad_items = [(*data.items[0][:2], 9999, *data.items[0][3:])]
    with pytest.raises(psycopg.IntegrityError), database.transaction():
        with database.cursor() as cursor:
            cli.insert_pages(cursor, cli.ITEM_TABLE, cli.ITEM_COLUMNS, (*cli.KEY, 'inventory_slot'), bad_items)
    cli.apply_match(database, data)
    database.execute('UPDATE historical_match_hero_items SET item_name=%s', ('changed',))
    with pytest.raises(ValueError, match='conflict'):
        cli.apply_match(database, data)
    assert counts(database) == [20, 20]


def test_preflight_is_read_only_and_does_not_create_tables(inputs, database, tmp_path, monkeypatch):
    entry, record = inputs()
    data = cli.prepare(record)
    seed_hero_parents(database, data)
    manifest = tmp_path / 'output/manifest.json'
    manifest.write_text(json.dumps(dict(matches=[entry])))
    monkeypatch.setattr(cli, 'MANIFESTS', (manifest,))
    database.events.clear()
    assert cli.main([]) == 0
    assert len(database.calls) == 1 and database.calls[0]['options'] == '-c default_transaction_read_only=on'
    assert all(text.startswith(('SELECT', 'SET TRANSACTION')) for text in database.events)
    assert database.execute("SELECT to_regclass(%s)", (cli.HERO_TABLE,)).fetchone() == (None,)
    assert cli.main(['--apply','--limit','1']) == 0
    assert counts(database) == [20, 20]
    assert cli.main(['--apply','--limit','1']) == 0
    report = json.loads((tmp_path / 'output/postgres-hero-import/report.json').read_text())
    assert report['matches'] == [dict(match_id=1,status='SKIPPED')]
