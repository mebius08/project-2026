from datetime import datetime, timezone
from pathlib import Path
from typing import TypeVar, cast

from app.replay_trajectory import AGGREGATE_FIELDS
from app.history.domain import HistoricalMatch, WinnerSide
from app.tournaments import CompetitiveStage, TournamentRound


def load_postgres_schema(connection, *names):
    schema_dir = Path(__file__).resolve().parents[1] / "app" / "storage"
    for name in names:
        connection.execute((schema_dir / name).read_text(encoding="utf-8"))


def seed_match_parents(connection, source, match_ids):
    with connection.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO historical_matches "
            "(id, source, source_match_id, started_at, team_a_name, team_b_name) "
            "VALUES (%s, %s, %s, '2026-01-01', 'RAD', 'DIR')",
            [(f"{source}:{mid}", source, str(mid)) for mid in match_ids],
        )


T = TypeVar("T")


def make_historical_match(
    match_id: str = "match-1",
    *,
    source_match_id: str | None = None,
    started_at: datetime | None = None,
    ended_at: datetime | None = None,
    team_a_name: str = "Team Spirit",
    team_b_name: str = "PARIVISION",
    team_a_source_id: str | None = "10",
    team_b_source_id: str | None = "20",
    winner_side: str | None = "team_a",
    status: str = "finished",
    tournament_name: str | None = "DreamLeague",
    tournament_source_id: str | None = "100",
    league_name: str | None = "DreamLeague",
    league_source_id: str | None = "200",
    series_name: str | None = "Season 25",
    series_source_id: str | None = "300",
    competitive_stage: CompetitiveStage = CompetitiveStage.GROUP,
    normalized_round: TournamentRound = TournamentRound.GROUP,
    raw_stage_label: str | None = "Group Stage",
    ingested_at: datetime | None = None,
) -> HistoricalMatch:
    return HistoricalMatch(
        id=match_id,
        source="pandascore",
        source_match_id=source_match_id or match_id,
        started_at=started_at
        or datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc),
        ended_at=ended_at
        if ended_at is not None
        else datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
        team_a_name=team_a_name,
        team_b_name=team_b_name,
        team_a_source_id=team_a_source_id,
        team_b_source_id=team_b_source_id,
        winner_name=_winner_value(winner_side, team_a_name, team_b_name),
        winner_source_id=_winner_value(
            winner_side,
            team_a_source_id,
            team_b_source_id,
        ),
        winner_side=cast(WinnerSide | None, winner_side),
        tournament_name=tournament_name,
        tournament_source_id=tournament_source_id,
        league_name=league_name,
        league_source_id=league_source_id,
        series_name=series_name,
        series_source_id=series_source_id,
        raw_stage_label=raw_stage_label,
        competitive_stage=competitive_stage,
        normalized_round=normalized_round,
        best_of=3,
        status=status,
        ingested_at=ingested_at
        or datetime(2026, 1, 2, 0, 0, tzinfo=timezone.utc),
    )


def _winner_value(
    winner_side: str | None,
    team_a_value: T,
    team_b_value: T,
) -> T | None:
    if winner_side == "team_a":
        return team_a_value
    if winner_side == "team_b":
        return team_b_value
    return None


def compact_fixture(mid):
    snapshots = []
    for minute in range(2):
        players = []
        for slot in range(10):
            player = dict(
                player_slot=slot,
                team="RADIANT" if slot < 5 else "DIRE",
                hero_id=slot + 1,
                hero_name=f"hero_{slot + 1}",
                level=1,
                items=[],
                **{name: 0 for name in AGGREGATE_FIELDS},
            )
            player.update(
                net_worth=500 + slot + minute,
                current_gold=20 + slot,
                total_xp=100 * minute + slot,
            )
            players.append(player)
        teams = [
            dict(
                team=side,
                **{
                    name: sum(p[name] for p in players if p["team"] == side)
                    for name in AGGREGATE_FIELDS
                },
            )
            for side in ("DIRE", "RADIANT")
        ]
        snapshots.append(
            dict(
                game_time_seconds=minute * 60,
                source_game_time_seconds=minute * 60 + (0.0003 if minute else 0.0002),
                replay_tick=1000 + minute * 1800,
                game_state=5,
                teams=teams,
                players=players,
            )
        )
    return dict(
        schema_version=1,
        match_id=mid,
        replay_sha256=f"{mid:064x}",
        clarity_version="4.0.1",
        game_mode=2,
        league_id=19719,
        winner=2,
        radiant_team_id=101,
        dire_team_id=202,
        radiant_team_tag="RAD",
        dire_team_tag="DIR",
        picks_bans=[],
        clock_normalization_status="PROVEN",
        clock_normalization_method="GAME_START_TIME_AND_PAUSE_TICKS",
        zero_replay_tick=1000,
        game_end_time_seconds=65.0,
        pause_ticks=0,
        pause_seconds=0.0,
        pause_witnessed=False,
        snapshots=snapshots,
    )
