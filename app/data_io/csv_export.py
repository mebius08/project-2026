from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from app.history import HistoricalMatch

if TYPE_CHECKING:
    from collections.abc import Iterable

    from app.storage.repositories import SQLiteRepository


HISTORY_COLUMNS = [
    "id",
    "source",
    "source_match_id",
    "started_at",
    "ended_at",
    "team_a_name",
    "team_b_name",
    "team_a_source_id",
    "team_b_source_id",
    "winner_name",
    "winner_source_id",
    "winner_side",
    "tournament_name",
    "tournament_source_id",
    "league_name",
    "league_source_id",
    "series_name",
    "series_source_id",
    "raw_stage_label",
    "competitive_stage",
    "normalized_round",
    "best_of",
    "status",
    "usable_for_match_winner_training",
    "ingested_at",
]


@dataclass(frozen=True)
class ExportResult:
    output_path: Path
    row_count: int


def export_history_to_csv(
    repository: SQLiteRepository,
    output_path: str | Path,
) -> ExportResult:
    rows = [
        _historical_match_to_row(match)
        for match in repository.list_historical_matches()
    ]
    return _write_csv(output_path, HISTORY_COLUMNS, rows)


def _write_csv(
    output_path: str | Path,
    columns: list[str],
    rows: Iterable[dict[str, object]],
) -> ExportResult:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    row_list = list(rows)

    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        writer.writerows(row_list)

    return ExportResult(output_path=path, row_count=len(row_list))


def _historical_match_to_row(match: HistoricalMatch) -> dict[str, object]:
    return {
        "id": match.id,
        "source": match.source,
        "source_match_id": match.source_match_id,
        "started_at": _datetime_value(match.started_at),
        "ended_at": _datetime_value(match.ended_at),
        "team_a_name": match.team_a_name,
        "team_b_name": match.team_b_name,
        "team_a_source_id": _optional_value(match.team_a_source_id),
        "team_b_source_id": _optional_value(match.team_b_source_id),
        "winner_name": _optional_value(match.winner_name),
        "winner_source_id": _optional_value(match.winner_source_id),
        "winner_side": _optional_value(match.winner_side),
        "tournament_name": _optional_value(match.tournament_name),
        "tournament_source_id": _optional_value(match.tournament_source_id),
        "league_name": _optional_value(match.league_name),
        "league_source_id": _optional_value(match.league_source_id),
        "series_name": _optional_value(match.series_name),
        "series_source_id": _optional_value(match.series_source_id),
        "raw_stage_label": _optional_value(match.raw_stage_label),
        "competitive_stage": match.competitive_stage.value,
        "normalized_round": match.normalized_round.value,
        "best_of": _optional_value(match.best_of),
        "status": match.status,
        "usable_for_match_winner_training": int(
            match.usable_for_match_winner_training
        ),
        "ingested_at": _datetime_value(match.ingested_at),
    }


def _datetime_value(value: datetime | None) -> str:
    if value is None:
        return ""
    return value.isoformat()


def _optional_value(value: object | None) -> object:
    if value is None:
        return ""
    return value
