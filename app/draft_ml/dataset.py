from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd

from app.analytics.historical_draft import _DraftHistory
from app.draft_history import (
    HistoricalDotaGame,
    HistoricalDraftAction,
    has_complete_5v5_picks,
    is_draft_game_scope_eligible,
)

if TYPE_CHECKING:
    from app.storage.repositories import SQLiteRepository


DRAFT_FEATURE_SCHEMA_VERSION = 1
DRAFT_PREDICTION_MODE = "POST_DRAFT_MAP"
DRAFT_MISSING_HERO = "missing_hero"
DRAFT_MISSING_PATCH = "missing_patch"
DRAFT_UNKNOWN_SIDE = "unknown"
DRAFT_PICK_SLOTS = 5
DRAFT_BAN_SLOTS = 7

DRAFT_PICK_FEATURE_NAMES: tuple[str, ...] = tuple(
    f"{team}_pick_{index}"
    for team in ("team_a", "team_b")
    for index in range(1, DRAFT_PICK_SLOTS + 1)
)
DRAFT_BAN_FEATURE_NAMES: tuple[str, ...] = tuple(
    f"{team}_ban_{index}"
    for team in ("team_a", "team_b")
    for index in range(1, DRAFT_BAN_SLOTS + 1)
)
DRAFT_CATEGORICAL_FEATURE_NAMES: tuple[str, ...] = (
    *DRAFT_PICK_FEATURE_NAMES,
    *DRAFT_BAN_FEATURE_NAMES,
    "team_a_side",
    "patch",
)
DRAFT_NUMERIC_FEATURE_NAMES: tuple[str, ...] = (
    "game_number",
    "best_of",
    "team_a_series_wins_before",
    "team_b_series_wins_before",
    "team_a_hero_prior_win_rate_mean",
    "team_b_hero_prior_win_rate_mean",
    "team_a_unseen_hero_count",
    "team_b_unseen_hero_count",
    "hero_history_sample_total",
    "team_a_synergy_mean_win_rate",
    "team_b_synergy_mean_win_rate",
    "team_a_unseen_synergy_pair_count",
    "team_b_unseen_synergy_pair_count",
    "synergy_sample_total",
    "cross_team_matchup_mean_win_rate",
    "cross_team_matchup_min_win_rate",
    "cross_team_matchup_max_win_rate",
    "cross_team_matchup_sample_total",
    "unseen_cross_team_matchup_count",
    "team_a_hero_familiarity_mean_matches",
    "team_b_hero_familiarity_mean_matches",
    "team_a_hero_familiarity_unavailable",
    "team_b_hero_familiarity_unavailable",
)
DRAFT_FEATURE_NAMES: tuple[str, ...] = (
    *DRAFT_CATEGORICAL_FEATURE_NAMES,
    *DRAFT_NUMERIC_FEATURE_NAMES,
)


@dataclass(frozen=True)
class DraftMapRowMetadata:
    source: str
    source_game_id: str
    prediction_timestamp: datetime
    team_a_source_id: str | None
    team_b_source_id: str | None


@dataclass(frozen=True)
class DraftMapFeatureRow:
    metadata: DraftMapRowMetadata
    target: int
    features: Mapping[str, object]


@dataclass(frozen=True)
class DraftMapDataset:
    x: pd.DataFrame
    y: np.ndarray
    metadata: tuple[DraftMapRowMetadata, ...]
    categorical_feature_names: tuple[str, ...] = DRAFT_CATEGORICAL_FEATURE_NAMES
    numeric_feature_names: tuple[str, ...] = DRAFT_NUMERIC_FEATURE_NAMES
    feature_schema_version: int = DRAFT_FEATURE_SCHEMA_VERSION

    def __len__(self) -> int:
        return len(self.y)


def build_draft_map_dataset(repository: "SQLiteRepository") -> DraftMapDataset:
    games = tuple(repository.list_historical_dota_games())
    actions_by_game = {
        game.id: tuple(repository.list_historical_draft_actions(game.id))
        for game in games
    }
    rows = tuple(
        sorted(
            (
                row
                for game in games
                if (
                    row := build_draft_map_feature_row(
                        game,
                        actions_by_game[game.id],
                        historical_games=games,
                        actions_by_game=actions_by_game,
                    )
                )
                is not None
            ),
            key=lambda row: (
                row.metadata.prediction_timestamp,
                row.metadata.source,
                row.metadata.source_game_id,
            ),
        )
    )
    frame = pd.DataFrame(
        [row.features for row in rows],
        columns=list(DRAFT_FEATURE_NAMES),
    )
    for column in DRAFT_CATEGORICAL_FEATURE_NAMES:
        if column in frame:
            frame[column] = frame[column].astype("object")
    for column in DRAFT_NUMERIC_FEATURE_NAMES:
        if column in frame:
            frame[column] = frame[column].astype("float64")
    return DraftMapDataset(
        x=frame,
        y=np.asarray([row.target for row in rows], dtype=np.int_),
        metadata=tuple(row.metadata for row in rows),
    )


def build_draft_map_feature_row(
    game: HistoricalDotaGame,
    actions: Sequence[HistoricalDraftAction],
    *,
    historical_games: Sequence[HistoricalDotaGame],
    actions_by_game: Mapping[str, Sequence[HistoricalDraftAction]],
) -> DraftMapFeatureRow | None:
    if (
        not game.usable_for_draft_training
        or not is_draft_game_scope_eligible(game)
        or not has_complete_5v5_picks(game, actions)
    ):
        return None
    side_picks = _side_pick_heroes(game, actions)
    team_a_picks = side_picks["team_a"]
    team_b_picks = side_picks["team_b"]
    if len(team_a_picks) != 5 or len(team_b_picks) != 5:
        return None

    prior_games = tuple(
        prior
        for prior in historical_games
        if prior.id != game.id
        and prior.completed_before(game.started_at)
        and prior.usable_for_draft_training
        and is_draft_game_scope_eligible(prior)
        and has_complete_5v5_picks(prior, actions_by_game.get(prior.id, ()))
    )
    statistics = _DraftHistory()
    for prior in prior_games:
        picks = _side_pick_heroes(prior, actions_by_game[prior.id])
        statistics.add(
            picks["team_a"], picks["team_b"], _team_key(prior, "team_a"),
            _team_key(prior, "team_b"), prior.winner_side == "team_a",
        )

    features: dict[str, object] = {}
    features.update(_target_draft_categorical_features(game, actions))
    features.update(
        {
            "game_number": float(game.game_number or 0),
            "best_of": float(game.best_of or 0),
            "team_a_series_wins_before": float(
                game.team_a_series_wins_before or 0
            ),
            "team_b_series_wins_before": float(
                game.team_b_series_wins_before or 0
            ),
        }
    )
    team_a = statistics.summarize(team_a_picks, team_b_picks, _team_key(game, "team_a"))
    team_b = statistics.summarize(team_b_picks, team_a_picks, _team_key(game, "team_b"))
    features.update(_legacy_history_features(team_a, team_b))
    return DraftMapFeatureRow(
        metadata=DraftMapRowMetadata(
            source=game.source,
            source_game_id=game.source_game_id,
            prediction_timestamp=game.started_at,
            team_a_source_id=game.team_a_source_id,
            team_b_source_id=game.team_b_source_id,
        ),
        target=1 if game.winner_side == "team_a" else 0,
        features={name: features[name] for name in DRAFT_FEATURE_NAMES},
    )


def draft_categorical_feature_indices() -> tuple[int, ...]:
    return tuple(
        index
        for index, name in enumerate(DRAFT_FEATURE_NAMES)
        if name in DRAFT_CATEGORICAL_FEATURE_NAMES
    )


def _target_draft_categorical_features(
    game: HistoricalDotaGame,
    actions: Sequence[HistoricalDraftAction],
) -> dict[str, object]:
    side_picks = _side_pick_heroes(game, actions)
    side_bans = _side_ban_heroes(game, actions)
    features: dict[str, object] = {}
    for team, heroes in side_picks.items():
        for index, hero_identity in enumerate(_hero_slots(heroes, DRAFT_PICK_SLOTS), start=1):
            features[f"{team}_pick_{index}"] = hero_identity
    for team, heroes in side_bans.items():
        for index, hero_identity in enumerate(_hero_slots(heroes, DRAFT_BAN_SLOTS), start=1):
            features[f"{team}_ban_{index}"] = hero_identity
    features["team_a_side"] = game.team_a_side or DRAFT_UNKNOWN_SIDE
    features["patch"] = f"{game.source}:patch:{game.patch}" if game.patch else DRAFT_MISSING_PATCH
    return features


def _side_pick_heroes(
    game: HistoricalDotaGame,
    actions: Sequence[HistoricalDraftAction],
) -> dict[str, tuple[str, ...]]:
    return _side_heroes(game, actions, action_kind="pick")


def _side_ban_heroes(
    game: HistoricalDotaGame,
    actions: Sequence[HistoricalDraftAction],
) -> dict[str, tuple[str, ...]]:
    return _side_heroes(game, actions, action_kind="ban")


def _side_heroes(
    game: HistoricalDotaGame,
    actions: Sequence[HistoricalDraftAction],
    *,
    action_kind: str,
) -> dict[str, tuple[str, ...]]:
    team_a_side = game.team_a_side
    team_b_side = "dire" if team_a_side == "radiant" else "radiant"
    team_a: list[str] = []
    team_b: list[str] = []
    for action in sorted(actions, key=lambda item: item.action_order):
        if action.action_kind != action_kind:
            continue
        hero_identity = _hero_identity(action.source, action.hero_id)
        if action.team_side == team_a_side:
            team_a.append(hero_identity)
        elif action.team_side == team_b_side:
            team_b.append(hero_identity)
    return {"team_a": tuple(team_a), "team_b": tuple(team_b)}


def _hero_slots(heroes: Sequence[str], slot_count: int) -> tuple[str, ...]:
    return tuple(heroes[:slot_count]) + (DRAFT_MISSING_HERO,) * max(
        0,
        slot_count - len(heroes),
    )


def _team_key(game: HistoricalDotaGame, side: str) -> tuple[str, str] | None:
    team_id = game.team_a_source_id if side == "team_a" else game.team_b_source_id
    return (game.source, team_id) if team_id is not None else None


def _legacy_history_features(team_a, team_b):
    matchup = team_a["matchups"]
    features = {
        "cross_team_matchup_mean_win_rate": matchup["mean_win_rate"],
        "cross_team_matchup_min_win_rate": 0.5 if matchup["min_win_rate"] is None else matchup["min_win_rate"],
        "cross_team_matchup_max_win_rate": 0.5 if matchup["max_win_rate"] is None else matchup["max_win_rate"],
        "cross_team_matchup_sample_total": float(matchup["sample_count"]),
        "unseen_cross_team_matchup_count": float(matchup["unknown_count"]),
        "hero_history_sample_total": float(team_a["heroes"]["sample_count"] + team_b["heroes"]["sample_count"]),
        "synergy_sample_total": float(team_a["allied_pairs"]["sample_count"] + team_b["allied_pairs"]["sample_count"]),
    }
    for side, stats in (("team_a", team_a), ("team_b", team_b)):
        familiarity = stats["team_hero_familiarity"]
        features.update({
            f"{side}_hero_prior_win_rate_mean": stats["heroes"]["mean_win_rate"],
            f"{side}_unseen_hero_count": float(stats["heroes"]["unknown_count"]),
            f"{side}_synergy_mean_win_rate": stats["allied_pairs"]["mean_win_rate"],
            f"{side}_unseen_synergy_pair_count": float(stats["allied_pairs"]["unknown_count"]),
            f"{side}_hero_familiarity_mean_matches": familiarity["mean_matches"] if familiarity is not None else 0.0,
            f"{side}_hero_familiarity_unavailable": float(familiarity is None),
        })
    return features


def _hero_identity(source: str, hero_id: int) -> str:
    return f"{source}:hero:{hero_id}"
