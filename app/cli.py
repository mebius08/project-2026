from argparse import ArgumentParser, ArgumentTypeError, Namespace
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, time as datetime_time, timezone
from functools import partial
import os
from pathlib import Path
import sys
import time
from typing import TYPE_CHECKING, Any, TextIO, cast

if TYPE_CHECKING:
    from app.replay_fetcher import LeagueDiscoveryProgress, ReplayDownloadProgress


class _LeagueDiscoveryProgressRenderer:
    def __init__(self, stream: TextIO, *, bar_width: int = 20) -> None:
        self._stream = stream
        self._bar_width = bar_width
        self._active = False
        self._finished = False

    def update(self, progress: "LeagueDiscoveryProgress") -> None:
        if self._finished or progress.total <= 1:
            return
        completed = min(progress.completed, progress.total)
        filled = self._bar_width * completed // progress.total
        bar = "#" * filled + "-" * (self._bar_width - filled)
        self._stream.write(
            f"\rDISCOVERY [{bar}] {completed}/{progress.total} "
            f"league_id={progress.league_id} outcome={progress.outcome}"
        )
        self._stream.flush()
        self._active = True
        if completed >= progress.total or progress.outcome == "rate_limited":
            self.finish()

    def finish(self) -> None:
        if self._active and not self._finished:
            self._stream.write("\n")
            self._stream.flush()
        self._finished = True


class _ReplayDownloadProgressRenderer:
    def __init__(self, stream: TextIO, *, bar_width: int = 20) -> None:
        self._stream = stream
        self._bar_width = bar_width
        self._active = False
        self._match_id: int | None = None

    def update(self, progress: "ReplayDownloadProgress") -> None:
        if self._active and self._match_id != progress.match_id:
            self.finish()

        downloaded_mib = progress.downloaded_bytes / (1024 * 1024)
        if progress.total_bytes is not None:
            fraction = min(progress.downloaded_bytes / progress.total_bytes, 1.0)
            filled = int(self._bar_width * fraction)
            bar = "#" * filled + "-" * (self._bar_width - filled)
            total_mib = progress.total_bytes / (1024 * 1024)
            percent = int(fraction * 100)
            measurement = (
                f"{downloaded_mib:.1f}/{total_mib:.1f} MiB {percent}%"
            )
        else:
            position = (progress.downloaded_bytes // (1024 * 1024)) % self._bar_width
            bar = "-" * position + "#" + "-" * (self._bar_width - position - 1)
            measurement = f"{downloaded_mib:.1f} MiB"

        self._stream.write(
            f"\rDOWNLOAD [{bar}] {measurement} match_id={progress.match_id}"
        )
        self._stream.flush()
        self._active = True
        self._match_id = progress.match_id
        if progress.outcome in ("success", "failure"):
            self.finish()

    def finish(self) -> None:
        if self._active:
            self._stream.write("\n")
            self._stream.flush()
        self._active = False
        self._match_id = None


def create_parser(
    *, sleep_func: Callable[[float], None] = time.sleep
) -> ArgumentParser:
    parser = ArgumentParser(
        prog="python -m app.cli",
        description="Tools for Dota 2 match data, replay analysis and prediction research.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    fetch_opendota_live_parser = subparsers.add_parser(
        "fetch-opendota-live",
        help="Fetch the current bounded OpenDota live-game snapshot.",
    )
    fetch_opendota_live_parser.set_defaults(
        _handler=partial(_fetch_opendota_live_command, sleep_func=sleep_func)
    )
    fetch_opendota_live_parser.add_argument(
        "--league-id",
        action="append",
        type=_non_negative_int,
        default=[],
        help="Optional repeatable OpenDota league ID filter.",
    )
    fetch_opendota_live_parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Deterministic live-match JSON output path.",
    )

    fetch_pro_replays_parser = subparsers.add_parser(
        "fetch-pro-replays",
        help="Download replays only from the exact tournament allowlist.",
    )
    fetch_pro_replays_parser.set_defaults(
        _handler=partial(_fetch_pro_replays_command, sleep_func=sleep_func)
    )
    fetch_pro_replays_parser.add_argument(
        "--league-id",
        type=int,
        help="Optional exact allowlisted OpenDota league ID.",
    )
    fetch_pro_replays_parser.add_argument(
        "--all-league-matches",
        action="store_true",
        help=(
            "Process every eligible match for the exact --league-id within the "
            "18-calendar-month as_of_utc window; ignores --count."
        ),
    )
    fetch_pro_replays_parser.add_argument(
        "--count",
        type=_replay_download_count,
        default=10,
        help="Successful downloads to target (default: 10, maximum: 25).",
    )
    fetch_pro_replays_parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("local-data") / "replays",
        help="Replay output directory (default: local-data/replays).",
    )
    fetch_pro_replays_parser.add_argument(
        "--max-details",
        type=_positive_int,
        default=25,
        help="Maximum match-detail requests (default: 25).",
    )
    fetch_pro_replays_parser.add_argument(
        "--as-of-utc",
        type=_utc_datetime,
        help=(
            "ISO-8601 UTC reference time for the 18-month cutoff "
            "(default: current UTC)."
        ),
    )
    fetch_pro_replays_parser.add_argument(
        "--status",
        action="store_true",
        help=(
            "Inspect allowlisted league activity and exclusions without "
            "downloading replays."
        ),
    )

    sync_history_parser = subparsers.add_parser(
        "sync-history",
        help="Sync bounded historical Dota match data from a provider.",
    )
    sync_history_parser.set_defaults(_handler=_sync_history_command)
    sync_history_parser.add_argument(
        "--provider",
        choices=("pandascore",),
        required=True,
    )
    sync_history_parser.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "autopilot.db",
        help="SQLite database path.",
    )
    sync_history_parser.add_argument(
        "--since",
        type=_utc_start_date,
        required=True,
        help="UTC start date for provider history, YYYY-MM-DD.",
    )
    sync_history_parser.add_argument(
        "--until",
        type=_utc_end_date,
        required=True,
        help="UTC end date for provider history, YYYY-MM-DD.",
    )
    sync_history_parser.add_argument(
        "--page-size",
        type=_pandascore_page_size,
        default=50,
        help="Provider page size, 1-100.",
    )
    sync_history_parser.add_argument(
        "--max-pages",
        type=_positive_int,
        default=None,
        help=(
            "Maximum provider pages to read. Omit to continue until provider "
            "completion inside the explicit date window."
        ),
    )
    sync_history_parser.add_argument(
        "--timeout",
        type=_positive_float,
        default=10.0,
        help="HTTP timeout in seconds.",
    )

    sync_drafts_parser = subparsers.add_parser(
        "sync-drafts",
        help="Sync a bounded OpenDota draft history window.",
    )
    sync_drafts_parser.set_defaults(_handler=_sync_drafts_command)
    sync_drafts_parser.add_argument(
        "--provider",
        choices=("opendota",),
        required=True,
    )
    sync_drafts_parser.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "autopilot.db",
        help="SQLite database path.",
    )
    sync_drafts_parser.add_argument(
        "--since",
        type=_utc_start_date,
        help="UTC start date for provider game history, YYYY-MM-DD.",
    )
    sync_drafts_parser.add_argument(
        "--until",
        type=_utc_end_date,
        help="UTC end date for provider game history, YYYY-MM-DD.",
    )
    sync_drafts_parser.add_argument(
        "--page-size",
        type=_pandascore_page_size,
        default=100,
        help="Provider page size, 1-100.",
    )
    sync_drafts_parser.add_argument(
        "--max-pages",
        type=_positive_int,
        default=None,
        help="Maximum provider pages to read.",
    )
    sync_drafts_parser.add_argument(
        "--timeout",
        type=_positive_float,
        default=10.0,
        help="HTTP timeout in seconds.",
    )
    sync_rosters_parser = subparsers.add_parser(
        "sync-rosters",
        help="Sync bounded historical Dota roster data from a provider.",
    )
    sync_rosters_parser.set_defaults(_handler=_sync_rosters_command)
    sync_rosters_parser.add_argument(
        "--provider",
        choices=("pandascore",),
        required=True,
    )
    sync_rosters_parser.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "autopilot.db",
        help="SQLite database path.",
    )
    sync_rosters_parser.add_argument(
        "--max-tournaments",
        type=_positive_int,
        default=25,
        help="Maximum persisted historical tournaments to request.",
    )
    sync_rosters_parser.add_argument(
        "--timeout",
        type=_positive_float,
        default=10.0,
        help="HTTP timeout in seconds.",
    )

    history_status_parser = subparsers.add_parser(
        "history-status",
        help="Show offline historical Dota dataset status.",
    )
    history_status_parser.set_defaults(_handler=_history_status_command)
    history_status_parser.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "autopilot.db",
        help="SQLite database path.",
    )

    draft_history_status_parser = subparsers.add_parser(
        "draft-history-status",
        help="Show offline historical Dota game/draft dataset status.",
    )
    draft_history_status_parser.set_defaults(_handler=_draft_history_status_command)
    draft_history_status_parser.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "autopilot.db",
        help="SQLite database path.",
    )
    draft_history_status_parser.add_argument(
        "--provider",
        choices=("opendota",),
        default="opendota",
        help="Draft data provider namespace to inspect.",
    )

    roster_status_parser = subparsers.add_parser(
        "roster-status",
        help="Show offline historical Dota roster dataset status.",
    )
    roster_status_parser.set_defaults(_handler=_roster_status_command)
    roster_status_parser.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "autopilot.db",
        help="SQLite database path.",
    )

    lineage_status_parser = subparsers.add_parser(
        "lineage-status",
        help="Show offline derived roster lineage status.",
    )
    lineage_status_parser.set_defaults(_handler=_lineage_status_command)
    lineage_status_parser.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "autopilot.db",
        help="SQLite database path.",
    )
    lineage_status_parser.add_argument(
        "--as-of",
        type=_utc_datetime,
        help=(
            "ISO-8601 UTC-aware cutoff timestamp, for example "
            "2026-07-07T12:00:00Z."
        ),
    )

    feature_status_parser = subparsers.add_parser(
        "feature-status",
        help="Show offline point-in-time historical feature readiness.",
    )
    feature_status_parser.set_defaults(_handler=_feature_status_command)
    feature_status_parser.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "autopilot.db",
        help="SQLite database path.",
    )
    feature_status_parser.add_argument(
        "--as-of",
        type=_utc_datetime,
        help=(
            "ISO-8601 UTC-aware cutoff timestamp, for example "
            "2026-07-07T12:00:00Z."
        ),
    )
    feature_status_parser.add_argument(
        "--decay-days",
        type=_positive_float,
        default=90.0,
        help="Recency exponential decay baseline in days.",
    )

    export_history_parser = subparsers.add_parser(
        "export-history",
        help="Export persisted historical Dota matches to CSV.",
    )
    export_history_parser.set_defaults(_handler=_export_history_command)
    export_history_parser.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "autopilot.db",
        help="SQLite database path.",
    )
    export_history_parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Output CSV path.",
    )

    import_replay_trajectory_parser = subparsers.add_parser(
        "import-replay-trajectory",
        help="Validate and store one compact replay trajectory JSON artifact.",
    )
    import_replay_trajectory_parser.set_defaults(_handler=_import_replay_trajectory_command)
    import_replay_trajectory_parser.add_argument(
        "--input",
        type=Path,
        required=True,
        help="Compact replay trajectory JSON path.",
    )
    import_replay_trajectory_parser.add_argument(
        "--local-data-dir",
        type=Path,
        required=True,
        help="Directory for canonical replay trajectory artifacts.",
    )

    build_replay_trajectory_dataset_parser = subparsers.add_parser(
        "build-replay-trajectory-dataset",
        help="Build deterministic team-level replay trajectory CSV files.",
    )
    build_replay_trajectory_dataset_parser.set_defaults(
        _handler=_build_replay_trajectory_dataset_command
    )
    build_replay_trajectory_dataset_parser.add_argument(
        "--input-dir",
        type=Path,
        required=True,
        help="Directory containing canonical <match_id>.json artifacts.",
    )
    build_replay_trajectory_dataset_parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Directory for team decisions, outcomes, and manifest outputs.",
    )

    build_replay_state_training_set_parser = subparsers.add_parser(
        "build-replay-state-training-set",
        help="Build deterministic replay state-alpha training features.",
    )
    build_replay_state_training_set_parser.set_defaults(
        _handler=_build_replay_state_training_set_command
    )
    build_replay_state_training_set_parser.add_argument(
        "--dataset-dir",
        type=Path,
        required=True,
        help="Directory containing the replay trajectory dataset.",
    )
    build_replay_state_training_set_parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Directory for the replay state training CSV and manifest.",
    )

    evaluate_replay_state_baseline_parser = subparsers.add_parser(
        "evaluate-replay-state-baseline",
        help="Evaluate deterministic replay state-alpha baselines.",
    )
    evaluate_replay_state_baseline_parser.set_defaults(
        _handler=_evaluate_replay_state_baseline_command
    )
    evaluate_replay_state_baseline_parser.add_argument(
        "--training-dir",
        type=Path,
        required=True,
        help="Directory containing replay state training CSV and manifest files.",
    )
    evaluate_replay_state_baseline_parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Directory for replay state baseline evaluation outputs.",
    )

    evaluate_replay_state_tournament_holdout_parser = subparsers.add_parser(
        "evaluate-replay-state-tournament-holdout",
        help="Evaluate replay state alpha with an explicit tournament holdout.",
    )
    evaluate_replay_state_tournament_holdout_parser.set_defaults(
        _handler=_evaluate_replay_state_tournament_holdout_command
    )
    evaluate_replay_state_tournament_holdout_parser.add_argument(
        "--training-dir",
        type=Path,
        required=True,
        help="Directory containing replay state training CSV and manifest files.",
    )
    evaluate_replay_state_tournament_holdout_parser.add_argument(
        "--trajectory-dir",
        type=Path,
        required=True,
        help="Directory containing canonical replay trajectory JSON artifacts.",
    )
    evaluate_replay_state_tournament_holdout_parser.add_argument(
        "--train-league-id",
        type=_positive_int,
        action="append",
        required=True,
        help="Training league ID; repeat for each selected tournament.",
    )
    evaluate_replay_state_tournament_holdout_parser.add_argument(
        "--test-league-id",
        type=_positive_int,
        action="append",
        required=True,
        help="Test league ID; repeat for each held-out tournament.",
    )
    evaluate_replay_state_tournament_holdout_parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Directory for tournament-holdout evaluation outputs.",
    )

    build_replay_state_model_parser = subparsers.add_parser(
        "build-replay-state-model",
        help="Build a deterministic replay state-alpha CatBoost model bundle.",
    )
    build_replay_state_model_parser.set_defaults(_handler=_build_replay_state_model_command)
    build_replay_state_model_parser.add_argument(
        "--training-dir",
        type=Path,
        required=True,
        help="Directory containing replay state training CSV and manifest files.",
    )
    build_replay_state_model_parser.add_argument(
        "--trajectory-dir",
        type=Path,
        required=True,
        help="Directory containing canonical replay trajectory JSON artifacts.",
    )
    build_replay_state_model_parser.add_argument(
        "--league-id",
        type=_positive_int,
        action="append",
        required=True,
        help="Training league ID; repeat for each selected tournament.",
    )
    build_replay_state_model_parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Directory for the replay state model bundle.",
    )

    score_replay_state_model_parser = subparsers.add_parser(
        "score-replay-state-model",
        help="Score one replay state with a validated model bundle.",
    )
    score_replay_state_model_parser.set_defaults(_handler=_score_replay_state_model_command)
    score_replay_state_model_parser.add_argument(
        "--model-dir",
        type=Path,
        required=True,
        help="Directory containing the replay state model bundle.",
    )
    score_replay_state_model_parser.add_argument(
        "--input",
        type=Path,
        required=True,
        help="Replay state scoring request JSON path.",
    )
    score_replay_state_model_parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Replay state scoring response JSON path.",
    )

    score_replay_state_history_parser = subparsers.add_parser(
        "score-replay-state-history",
        help="Score normalized replay state history with a validated model bundle.",
    )
    score_replay_state_history_parser.set_defaults(_handler=_score_replay_state_history_command)
    score_replay_state_history_parser.add_argument(
        "--model-dir",
        type=Path,
        required=True,
        help="Directory containing the replay state model bundle.",
    )
    score_replay_state_history_parser.add_argument(
        "--input",
        type=Path,
        required=True,
        help="Normalized replay state history request JSON path.",
    )
    score_replay_state_history_parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Replay state history response JSON path.",
    )

    ingest_live_state_snapshot_parser = subparsers.add_parser(
        "ingest-live-state-snapshot",
        help="Persist one normalized live state and emit the current raw signal.",
    )
    ingest_live_state_snapshot_parser.set_defaults(_handler=_ingest_live_state_snapshot_command)
    ingest_live_state_snapshot_parser.add_argument(
        "--model-dir",
        type=Path,
        required=True,
        help="Directory containing the replay state model bundle.",
    )
    ingest_live_state_snapshot_parser.add_argument(
        "--state-dir",
        type=Path,
        required=True,
        help="Directory containing deterministic per-match live state history.",
    )
    ingest_live_state_snapshot_parser.add_argument(
        "--input",
        type=Path,
        required=True,
        help="Single normalized live state snapshot request JSON path.",
    )
    ingest_live_state_snapshot_parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Current live state signal response JSON path.",
    )

    ingest_dota_gsi_payload_parser = subparsers.add_parser(
        "ingest-dota-gsi-payload",
        help="Normalize and ingest one sanitized Dota spectator GSI payload.",
    )
    ingest_dota_gsi_payload_parser.set_defaults(_handler=_ingest_dota_gsi_payload_command)
    ingest_dota_gsi_payload_parser.add_argument(
        "--model-dir",
        type=Path,
        required=True,
        help="Directory containing the replay state model bundle.",
    )
    ingest_dota_gsi_payload_parser.add_argument(
        "--state-dir",
        type=Path,
        required=True,
        help="Directory containing deterministic per-match live state history.",
    )
    ingest_dota_gsi_payload_parser.add_argument(
        "--input",
        type=Path,
        required=True,
        help="Single sanitized Dota spectator GSI payload JSON path.",
    )
    ingest_dota_gsi_payload_parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Current live state signal response JSON path.",
    )

    run_dota_gsi_live_parser = subparsers.add_parser(
        "run-dota-gsi-live",
        help="Run a bounded local Dota GSI live state listener.",
    )
    run_dota_gsi_live_parser.set_defaults(_handler=_run_dota_gsi_live_command)
    run_dota_gsi_live_parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Loopback bind host (default: 127.0.0.1).",
    )
    run_dota_gsi_live_parser.add_argument(
        "--port",
        type=_port_number,
        default=3000,
        help="Local listener port (default: 3000).",
    )
    run_dota_gsi_live_parser.add_argument(
        "--model-dir",
        type=Path,
        required=True,
        help="Directory containing the replay state model bundle.",
    )
    run_dota_gsi_live_parser.add_argument(
        "--state-dir",
        type=Path,
        required=True,
        help="Directory containing deterministic per-match live state history.",
    )
    run_dota_gsi_live_parser.add_argument(
        "--signal-dir",
        type=Path,
        required=True,
        help="Directory containing one latest signal file per match.",
    )
    run_dota_gsi_live_parser.add_argument(
        "--auth-token-env",
        type=_non_empty_text,
        required=True,
        help="Required environment variable containing the expected GSI token.",
    )
    run_dota_gsi_live_parser.add_argument(
        "--max-payloads",
        type=_positive_int,
        default=10_000,
        help="Maximum valid payloads to accept (default: 10000).",
    )
    run_dota_gsi_live_parser.add_argument(
        "--idle-timeout-seconds",
        type=_positive_float,
        default=600.0,
        help="Exit after this many seconds without a valid payload (default: 600).",
    )

    sync_live_state_jsonl_parser = subparsers.add_parser(
        "sync-live-state-jsonl",
        help="Process newly appended complete normalized live state JSONL records.",
    )
    sync_live_state_jsonl_parser.set_defaults(_handler=_sync_live_state_jsonl_command)
    sync_live_state_jsonl_parser.add_argument(
        "--model-dir",
        type=Path,
        required=True,
        help="Directory containing the replay state model bundle.",
    )
    sync_live_state_jsonl_parser.add_argument(
        "--state-dir",
        type=Path,
        required=True,
        help="Directory containing deterministic per-match live state history.",
    )
    sync_live_state_jsonl_parser.add_argument(
        "--input",
        type=Path,
        required=True,
        help="Append-only normalized live state JSONL path.",
    )
    sync_live_state_jsonl_parser.add_argument(
        "--signal-dir",
        type=Path,
        required=True,
        help="Directory containing one current signal file per match.",
    )
    sync_live_state_jsonl_parser.add_argument(
        "--cursor",
        type=Path,
        required=True,
        help="Persistent live state JSONL cursor path.",
    )
    sync_live_state_jsonl_parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Deterministic synchronization summary JSON path.",
    )

    capture_dota_gsi_probe_parser = subparsers.add_parser(
        "capture-dota-gsi-probe",
        help="Capture a bounded set of local Dota GSI spectator payloads.",
    )
    capture_dota_gsi_probe_parser.set_defaults(_handler=_capture_dota_gsi_probe_command)
    capture_dota_gsi_probe_parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Loopback bind host (default: 127.0.0.1).",
    )
    capture_dota_gsi_probe_parser.add_argument(
        "--port",
        type=_port_number,
        default=3000,
        help="Local listener port (default: 3000).",
    )
    capture_dota_gsi_probe_parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Directory for sanitized payloads and the structural audit.",
    )
    capture_dota_gsi_probe_parser.add_argument(
        "--max-payloads",
        type=_positive_int,
        default=20,
        help="Maximum valid payloads to accept (default: 20).",
    )
    capture_dota_gsi_probe_parser.add_argument(
        "--idle-timeout-seconds",
        type=_positive_float,
        default=180.0,
        help="Exit after this many seconds without a valid payload (default: 180).",
    )
    capture_dota_gsi_probe_parser.add_argument(
        "--auth-token-env",
        type=_non_empty_text,
        required=True,
        help="Required environment variable containing the expected GSI token.",
    )

    train_historical_ml_parser = subparsers.add_parser(
        "train-historical-ml",
        help="Train Historical ML v2 match winner model from historical matches.",
    )
    train_historical_ml_parser.set_defaults(_handler=_train_historical_ml_command)
    train_historical_ml_parser.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "autopilot.db",
        help="SQLite database path.",
    )
    train_historical_ml_parser.add_argument(
        "--model-path",
        type=Path,
        default=Path("data") / "models" / "historical_match_win.joblib",
        help="Path where the Historical ML v2 artifact is saved.",
    )
    train_historical_ml_parser.add_argument(
        "--decay-days",
        type=_positive_float,
        default=90.0,
        help="Recency exponential decay baseline in days.",
    )

    historical_ml_status_parser = subparsers.add_parser(
        "historical-ml-status",
        help="Show Historical ML v2 data and artifact readiness.",
    )
    historical_ml_status_parser.set_defaults(_handler=_historical_ml_status_command)
    historical_ml_status_parser.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "autopilot.db",
        help="SQLite database path.",
    )
    historical_ml_status_parser.add_argument(
        "--model-path",
        type=Path,
        default=Path("data") / "models" / "historical_match_win.joblib",
        help="Historical ML v2 model artifact path.",
    )
    historical_ml_status_parser.add_argument(
        "--decay-days",
        type=_positive_float,
        default=90.0,
        help="Recency exponential decay baseline in days.",
    )

    evaluate_historical_ml_parser = subparsers.add_parser(
        "evaluate-historical-ml",
        help="Evaluate an existing Historical ML v2 model on current data.",
    )
    evaluate_historical_ml_parser.set_defaults(_handler=_evaluate_historical_ml_command)
    evaluate_historical_ml_parser.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "autopilot.db",
        help="SQLite database path.",
    )
    evaluate_historical_ml_parser.add_argument(
        "--model-path",
        type=Path,
        default=Path("data") / "models" / "historical_match_win.joblib",
        help="Historical ML v2 model artifact path.",
    )
    evaluate_historical_ml_parser.add_argument(
        "--decay-days",
        type=_positive_float,
        default=90.0,
        help="Recency exponential decay baseline in days.",
    )

    diagnose_historical_ml_parser = subparsers.add_parser(
        "diagnose-historical-ml",
        help="Run read-only Historical ML baseline and CatBoost diagnostics.",
    )
    diagnose_historical_ml_parser.set_defaults(_handler=_diagnose_historical_ml_command)
    diagnose_historical_ml_parser.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "autopilot.db",
        help="SQLite database path.",
    )
    diagnose_historical_ml_parser.add_argument(
        "--model-path",
        type=Path,
        default=Path("data") / "models" / "historical_match_win.joblib",
        help="Existing logistic artifact path. It is not overwritten.",
    )

    draft_ml_status_parser = subparsers.add_parser(
        "draft-ml-status",
        help="Show POST_DRAFT map ML readiness and artifact status.",
    )
    draft_ml_status_parser.set_defaults(_handler=_draft_ml_status_command)
    draft_ml_status_parser.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "autopilot.db",
        help="SQLite database path.",
    )
    draft_ml_status_parser.add_argument(
        "--model-path",
        type=Path,
        default=Path("data") / "models" / "historical_draft_map_win_catboost.joblib",
        help="POST_DRAFT map model artifact path.",
    )

    train_draft_ml_parser = subparsers.add_parser(
        "train-draft-ml",
        help="Train only the POST_DRAFT map CatBoost model.",
    )
    train_draft_ml_parser.set_defaults(_handler=_train_draft_ml_command)
    train_draft_ml_parser.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "autopilot.db",
        help="SQLite database path.",
    )
    train_draft_ml_parser.add_argument(
        "--model-path",
        type=Path,
        default=Path("data") / "models" / "historical_draft_map_win_catboost.joblib",
        help="Path where the POST_DRAFT map model artifact is saved.",
    )

    evaluate_draft_ml_parser = subparsers.add_parser(
        "evaluate-draft-ml",
        help="Evaluate an existing POST_DRAFT map model without retraining.",
    )
    evaluate_draft_ml_parser.set_defaults(_handler=_evaluate_draft_ml_command)
    evaluate_draft_ml_parser.add_argument(
        "--db",
        type=Path,
        default=Path("data") / "autopilot.db",
        help="SQLite database path.",
    )
    evaluate_draft_ml_parser.add_argument(
        "--model-path",
        type=Path,
        default=Path("data") / "models" / "historical_draft_map_win_catboost.joblib",
        help="POST_DRAFT map model artifact path.",
    )

    return parser


def main(
    argv: Sequence[str] | None = None,
    sleep_func: Callable[[float], None] = time.sleep,
) -> int:
    parser = create_parser(sleep_func=sleep_func)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        if isinstance(exc.code, int):
            return exc.code
        return 1

    try:
        return args._handler(args)
    except (NotImplementedError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _fetch_pro_replays_command(
    args: Namespace,
    sleep_func: Callable[[float], None],
) -> int:
    from app.replay_fetcher import (
        ReplayFetchError,
        fetch_tournament_allowlist_status,
        format_replay_fetch_failure,
        format_replay_fetch_result,
        format_replay_fetch_summary,
        format_tournament_allowlist_status,
        fetch_pro_replays,
    )

    if args.all_league_matches and args.league_id is None:
        print("--all-league-matches requires --league-id.", file=sys.stderr)
        return 2
    if args.status and args.all_league_matches:
        print("--status cannot be combined with --all-league-matches.", file=sys.stderr)
        return 2

    progress_renderer = (
        _LeagueDiscoveryProgressRenderer(sys.stderr)
        if args.league_id is None and sys.stderr.isatty()
        else None
    )
    progress_callback = (
        progress_renderer.update if progress_renderer is not None else None
    )

    if args.status:
        try:
            status = fetch_tournament_allowlist_status(
                league_id=args.league_id,
                as_of_utc=args.as_of_utc,
                sleep_func=sleep_func,
                progress_callback=progress_callback,
            )
        except ReplayFetchError as exc:
            print(f"FAILED reason={exc}")
            return 1
        finally:
            if progress_renderer is not None:
                progress_renderer.finish()
        for line in format_tournament_allowlist_status(status):
            print(line)
        return int(any(league.state == "unavailable" for league in status.leagues))

    download_progress_renderer = (
        _ReplayDownloadProgressRenderer(sys.stderr)
        if sys.stderr.isatty()
        else None
    )
    download_progress_callback = (
        download_progress_renderer.update
        if download_progress_renderer is not None
        else None
    )

    try:
        summary = fetch_pro_replays(
            league_id=args.league_id,
            all_league_matches=args.all_league_matches,
            count=args.count,
            output_dir=args.output_dir,
            max_details=args.max_details,
            sleep_func=sleep_func,
            as_of_utc=args.as_of_utc,
            progress_callback=progress_callback,
            download_progress_callback=download_progress_callback,
        )
    except ReplayFetchError as exc:
        print(f"FAILED match_id=- reason={exc}")
        print("SUMMARY DOWNLOADED=0 UNCHANGED=0 SKIPPED=0 FAILED=1")
        return 1
    finally:
        if progress_renderer is not None:
            progress_renderer.finish()
        if download_progress_renderer is not None:
            download_progress_renderer.finish()

    discovery_failures = summary.discovery_failures
    if not discovery_failures and summary.discovery_failure is not None:
        discovery_failures = (summary.discovery_failure,)
    for failure in discovery_failures:
        print(format_replay_fetch_failure(failure))
    for result in summary.results:
        print(format_replay_fetch_result(result))
    print(format_replay_fetch_summary(summary))
    return 1 if summary.failed else 0


def _fetch_opendota_live_command(
    args: Namespace,
    sleep_func: Callable[[float], None],
) -> int:
    from app.opendota_live import (
        deduplicate_and_sort_live_matches,
        fetch_live_games,
        filter_live_games,
        persist_live_matches,
    )

    records = fetch_live_games(sleep_func=sleep_func)
    selection = filter_live_games(records, args.league_id)
    matches = deduplicate_and_sort_live_matches(selection.matches)
    status = persist_live_matches(
        args.output,
        matches,
        skipped_source_record_count=selection.skipped_source_record_count,
    )
    print(status)
    return 0


def _sync_history_command(args: Namespace) -> int:
    import app.history as history

    if args.provider != "pandascore":
        print(f"Unsupported provider: {args.provider}")
        return 1
    if args.since > args.until:
        print("--since must be before or equal to --until.")
        return 1

    from app.storage.repositories import SQLiteRepository

    repository = SQLiteRepository(args.db)
    collector = history.PandaScoreHistoricalMatchCollector(timeout=args.timeout)
    try:
        result = history.sync_historical_matches(
            repository=repository,
            collector=collector,
            since=args.since,
            until=args.until,
            page_size=args.page_size,
            max_pages=args.max_pages,
        )
    except history.PandaScoreError as exc:
        print(str(exc))
        return 1

    print("Historical Dota sync")
    print()
    print("Provider: pandascore")
    print(f"Since: {_format_history_date(args.since)}")
    print(f"Until: {_format_history_date(args.until)}")
    if args.max_pages is None:
        print("Max pages: provider completion")
    else:
        print(f"Max pages: {args.max_pages}")
    print()
    print(f"Fetched provider rows: {result.fetched_rows}")
    print(f"Mapped historical matches: {result.mapped_matches}")
    print(f"Usable winner records: {result.usable_matches}")
    print(f"Skipped malformed/unresolved: {result.skipped}")
    print()
    print(f"Inserted: {result.inserted}")
    print(f"Updated: {result.updated}")
    print(f"Unchanged: {result.unchanged}")
    if result.warnings:
        print()
        print(f"Warnings: {len(result.warnings)}")
        for warning in result.warnings[:10]:
            print(f"Warning: {warning}")
    return 0


def _sync_drafts_command(args: Namespace) -> int:
    import app.draft_history as draft_history

    if args.since is None or args.until is None:
        print("--since and --until are required for provider opendota.")
        return 1
    if args.since > args.until:
        print("--since must be before or equal to --until.")
        return 1

    from app.storage.repositories import SQLiteRepository

    repository = SQLiteRepository(args.db)
    collector = draft_history.OpenDotaDraftCollector(timeout=args.timeout)
    try:
        result = draft_history.sync_draft_history(
            repository=repository,
            collector=collector,
            since=args.since,
            until=args.until,
            page_size=args.page_size,
            max_pages=args.max_pages,
        )
    except (
        draft_history.OpenDotaRequestError,
        draft_history.OpenDotaResponseError,
        ValueError,
    ) as exc:
        print(str(exc))
        return 1

    print("Historical Dota draft sync")
    print()
    print("Provider: opendota")
    print(f"Since: {_format_history_date(args.since)}")
    print(f"Until: {_format_history_date(args.until)}")
    print("Schema source: OpenDota structured API /matches/{match_id}")
    print("PandaScore draft data: insufficient in current match mapping")
    if args.max_pages is None:
        print("Max pages: provider completion")
    else:
        print(f"Max pages: {args.max_pages}")
    print()
    print(f"Fetched provider rows: {result.fetched_rows}")
    print(f"Mapped historical games: {result.mapped_games}")
    print(f"Skipped malformed/incomplete: {result.skipped}")
    print()
    print(f"Inserted: {result.inserted}")
    print(f"Updated: {result.updated}")
    print(f"Unchanged: {result.unchanged}")
    if result.warnings:
        print()
        print(f"Warnings: {len(result.warnings)}")
        for warning in result.warnings[:10]:
            print(f"Warning: {warning}")
    return 0


def _sync_rosters_command(args: Namespace) -> int:
    import app.history as history

    if args.provider != "pandascore":
        print(f"Unsupported provider: {args.provider}")
        return 1

    from app.storage.repositories import SQLiteRepository

    repository = SQLiteRepository(args.db)
    collector = history.PandaScoreRosterCollector(timeout=args.timeout)
    try:
        result = history.sync_roster_history(
            repository=repository,
            collector=collector,
            max_tournaments=args.max_tournaments,
        )
    except history.PandaScoreError as exc:
        print(str(exc))
        return 1

    print("Roster history sync")
    print()
    print("Provider: pandascore")
    print(f"Max tournaments: {args.max_tournaments}")
    print()
    print(f"Tournaments requested: {result.tournaments_requested}")
    print(f"Rosters fetched: {result.rosters_fetched}")
    print(f"Unique players seen: {result.unique_players_seen}")
    print(f"Unique organizations seen: {result.unique_organizations_seen}")
    print(f"Skipped incomplete records: {result.skipped_records}")
    print()
    print(f"Snapshots inserted: {result.snapshots_inserted}")
    print(f"Snapshots updated: {result.snapshots_updated}")
    print(f"Snapshots unchanged: {result.snapshots_unchanged}")
    if result.warnings:
        print()
        print(f"Warnings: {len(result.warnings)}")
        for warning in result.warnings[:10]:
            print(f"Warning: {warning}")
    return 0


def _history_status_command(args: Namespace) -> int:
    import app.history as history

    db_path = Path(args.db)
    print("Historical Dota dataset")
    print(f"Database: {db_path.as_posix()}")

    if not db_path.exists():
        _print_empty_history_status()
        return 0
    if not _sqlite_table_exists(db_path, "historical_matches"):
        _print_empty_history_status()
        return 0

    from app.storage.repositories import SQLiteRepository

    repository = SQLiteRepository(db_path)
    status = history.build_historical_status(repository)

    print(f"Historical matches: {status.total_matches}")
    print(f"Usable winner records: {status.usable_winner_records}")
    print(f"Point-in-time ready matches: {status.point_in_time_ready_matches}")
    print(
        "Started range: "
        f"{_format_datetime_range(status.started_at_min, status.started_at_max)}"
    )
    print(
        "Completed range: "
        f"{_format_datetime_range(status.completed_at_min, status.completed_at_max)}"
    )
    print(f"Unique teams: {status.unique_teams}")
    print(f"Unique tournaments: {status.unique_tournaments}")
    print("Competitive stages:")
    for stage, count in status.stage_counts.items():
        print(f"  {stage.value}: {count}")

    if status.total_matches == 0:
        print()
        print("No historical matches found.")
    return 0


def _draft_history_status_command(args: Namespace) -> int:
    import app.draft_history as draft_history

    db_path = Path(args.db)
    print("Historical Dota draft dataset")
    print(f"Database: {db_path.as_posix()}")
    print(f"Provider: {args.provider}")
    print("PandaScore draft data: insufficient in current match fixture mapping")
    print("Fallback draft provider: OpenDota structured API")
    print("Patch provenance: trusted provider patch only; no date inference")

    if not db_path.exists():
        _print_empty_draft_history_status()
        return 0
    if not _sqlite_table_exists(db_path, "historical_dota_games"):
        _print_empty_draft_history_status()
        return 0

    from app.storage.repositories import SQLiteRepository

    repository = SQLiteRepository(db_path)
    status = draft_history.build_draft_history_status(
        repository,
        provider=args.provider,
    )
    print(f"Historical games: {status.historical_games}")
    print(f"Games with usable winner: {status.games_with_usable_winner}")
    print(
        "Games with complete 5v5 picks: "
        f"{status.games_with_complete_5v5_picks}"
    )
    print(f"Games with bans: {status.games_with_bans}")
    print(
        "Games with ordered draft actions: "
        f"{status.games_with_ordered_draft_actions}"
    )
    print(
        "Games with patch/version provenance: "
        f"{status.games_with_patch_provenance}"
    )
    print(f"Unique heroes: {status.unique_heroes}")
    print(
        "Source-link coverage: "
        f"{status.linked_games}/{status.historical_games} "
        f"({status.source_link_coverage:.1%})"
    )
    print(
        "Scope-eligible post-draft target games: "
        f"{status.scope_eligible_post_draft_target_games}"
    )
    print(
        "Started range: "
        f"{_format_datetime_range(status.started_at_min, status.started_at_max)}"
    )
    print(
        "Completed range: "
        f"{_format_datetime_range(status.completed_at_min, status.completed_at_max)}"
    )
    if status.historical_games == 0:
        print()
        print("No historical draft games found.")
    return 0


def _roster_status_command(args: Namespace) -> int:
    import app.history as history

    db_path = Path(args.db)
    print("Roster history dataset")
    print(f"Database: {db_path.as_posix()}")

    if not db_path.exists():
        _print_empty_roster_status()
        return 0
    if not _sqlite_table_exists(db_path, "roster_snapshots"):
        _print_empty_roster_status()
        return 0

    from app.storage.repositories import SQLiteRepository

    repository = SQLiteRepository(db_path)
    status = history.build_roster_history_status(repository)

    print(f"Players: {status.players}")
    print(f"Organizations: {status.organizations}")
    print(f"Roster snapshots: {status.roster_snapshots}")
    print(f"Player memberships: {status.player_memberships}")
    print(f"Coach memberships: {status.coach_memberships}")
    print(
        "Snapshots with temporal validity: "
        f"{status.snapshots_with_temporal_validity}"
    )
    print(
        "Snapshots without explicit validity: "
        f"{status.snapshots_without_explicit_validity}"
    )
    print(
        "Observed range: "
        f"{_format_datetime_range(status.observed_at_min, status.observed_at_max)}"
    )
    print(
        "Unique player-roster fingerprints: "
        f"{status.unique_player_roster_fingerprints}"
    )

    if status.roster_snapshots == 0:
        print()
        print("No roster snapshots found.")
    return 0


def _lineage_status_command(args: Namespace) -> int:
    import app.history as history

    db_path = Path(args.db)
    as_of = args.as_of or datetime.now(timezone.utc)
    print("Roster lineage status")
    print(f"Database: {db_path.as_posix()}")
    print(f"As of: {as_of.isoformat()}")

    if not db_path.exists():
        _print_empty_lineage_status()
        return 0
    if not _sqlite_table_exists(db_path, "roster_snapshots"):
        _print_empty_lineage_status()
        return 0

    from app.storage.repositories import SQLiteRepository

    repository = SQLiteRepository(db_path)
    status = history.build_roster_lineage_status(repository, as_of=as_of)
    _print_lineage_status(status)

    if status.available_roster_snapshots == 0:
        print()
        print("No roster snapshots found.")
    return 0


def _feature_status_command(args: Namespace) -> int:
    import app.history as history

    db_path = Path(args.db)
    as_of = args.as_of or datetime.now(timezone.utc)
    policy = history.HistoricalFeaturePolicy(
        recency=history.RecencyWeightingPolicy(decay_days=args.decay_days)
    )
    print("Historical feature status")
    print(f"Database: {db_path.as_posix()}")
    print(f"As of: {as_of.isoformat()}")
    print(f"Decay days: {policy.recency.decay_days:g}")

    if not db_path.exists():
        _print_empty_feature_status(policy)
        return 0
    if not _sqlite_table_exists(db_path, "historical_matches"):
        _print_empty_feature_status(policy)
        return 0

    from app.storage.repositories import SQLiteRepository

    repository = SQLiteRepository(db_path)
    status = history.build_historical_feature_status(
        repository,
        as_of=as_of,
        policy=policy,
    )
    _print_feature_status(status)

    if status.historical_matches_available == 0:
        print()
        print("No point-in-time historical matches available.")
    return 0


def _print_empty_history_status() -> None:
    from app.tournaments import CompetitiveStage

    print("Historical matches: 0")
    print("Usable winner records: 0")
    print("Point-in-time ready matches: 0")
    print("Started range: -")
    print("Completed range: -")
    print("Unique teams: 0")
    print("Unique tournaments: 0")
    print("Competitive stages:")
    for stage in CompetitiveStage:
        print(f"  {stage.value}: 0")
    print()
    print("No historical matches found.")


def _print_empty_draft_history_status() -> None:
    print("Historical games: 0")
    print("Games with usable winner: 0")
    print("Games with complete 5v5 picks: 0")
    print("Games with bans: 0")
    print("Games with ordered draft actions: 0")
    print("Games with patch/version provenance: 0")
    print("Unique heroes: 0")
    print("Source-link coverage: 0/0 (0.0%)")
    print("Scope-eligible post-draft target games: 0")
    print("Started range: -")
    print("Completed range: -")
    print()
    print("No historical draft games found.")


def _print_empty_roster_status() -> None:
    print("Players: 0")
    print("Organizations: 0")
    print("Roster snapshots: 0")
    print("Player memberships: 0")
    print("Coach memberships: 0")
    print("Snapshots with temporal validity: 0")
    print("Snapshots without explicit validity: 0")
    print("Observed range: -")
    print("Unique player-roster fingerprints: 0")
    print()
    print("No roster snapshots found.")


def _print_empty_feature_status(policy: object) -> None:
    import app.history as history

    feature_policy = cast(history.HistoricalFeaturePolicy, policy)
    print("Historical matches available: 0")
    print("Usable match-result records: 0")
    print("Stable teams in strength state: 0")
    print("Teams with no history: 0")
    print("Average raw history matches per team: 0.00")
    print("Average recency weighted history mass: 0.000")
    print("Opponent-adjusted strength range: -")
    print(
        "Cold-start policy: "
        f"raw_win_rate={feature_policy.neutral_win_rate:.2f}, "
        "recency_weighted_win_rate="
        f"{feature_policy.neutral_win_rate:.2f}, "
        "opponent_adjusted_strength="
        f"{feature_policy.neutral_strength:.3f}"
    )
    print()
    print("No point-in-time historical matches available.")


def _print_feature_status(status: object) -> None:
    import app.history as history

    feature_status = cast(history.HistoricalFeatureStatus, status)
    print(
        "Historical matches available: "
        f"{feature_status.historical_matches_available}"
    )
    print(
        "Usable match-result records: "
        f"{feature_status.usable_match_result_records}"
    )
    print(
        "Stable teams in strength state: "
        f"{feature_status.stable_teams_in_strength_state}"
    )
    print(f"Teams with no history: {feature_status.teams_with_no_history}")
    print(
        "Average raw history matches per team: "
        f"{feature_status.average_raw_history_matches_per_team:.2f}"
    )
    print(
        "Average recency weighted history mass: "
        f"{feature_status.average_recency_weighted_history_mass:.3f}"
    )
    print(
        "Opponent-adjusted strength range: "
        f"{_format_strength_range(feature_status)}"
    )
    print(
        "Cold-start policy: "
        f"raw_win_rate={feature_status.neutral_raw_win_rate:.2f}, "
        "recency_weighted_win_rate="
        f"{feature_status.neutral_recency_weighted_win_rate:.2f}, "
        "opponent_adjusted_strength="
        f"{feature_status.neutral_opponent_adjusted_strength:.3f}"
    )


def _format_strength_range(status: object) -> str:
    import app.history as history

    feature_status = cast(history.HistoricalFeatureStatus, status)
    min_strength = feature_status.min_opponent_adjusted_strength
    max_strength = feature_status.max_opponent_adjusted_strength
    if min_strength is None or max_strength is None:
        return "-"
    return f"{min_strength:.3f} to {max_strength:.3f}"


def _print_empty_lineage_status() -> None:
    import app.history as history

    print("Point-in-time available roster snapshots: 0")
    print("Chronology sources:")
    for source in history.RosterChronologySource:
        print(f"  {source.value}: 0")
    print("Exact continuity links: 0")
    print("Strong continuity links: 0")
    print("Coach-supported continuity links: 0")
    print("Ambiguous predecessor resolutions: 0")
    print("Unlinked/root snapshots: 0")
    print("Derived lineage components: 0")
    print("Cross-organization accepted links: 0")
    print("Same-organization accepted links: 0")
    print("Largest predecessor chain size: 0")
    print()
    print("No roster snapshots found.")


def _print_lineage_status(status: object) -> None:
    import app.history as history

    lineage_status = cast(history.RosterLineageStatus, status)
    print(
        "Point-in-time available roster snapshots: "
        f"{lineage_status.available_roster_snapshots}"
    )
    print("Chronology sources:")
    for source in history.RosterChronologySource:
        count = lineage_status.chronology_source_counts.get(source, 0)
        print(f"  {source.value}: {count}")
    print(f"Exact continuity links: {lineage_status.exact_continuity_links}")
    print(f"Strong continuity links: {lineage_status.strong_continuity_links}")
    print(
        "Coach-supported continuity links: "
        f"{lineage_status.coach_supported_continuity_links}"
    )
    print(
        "Ambiguous predecessor resolutions: "
        f"{lineage_status.ambiguous_predecessor_resolutions}"
    )
    print(f"Unlinked/root snapshots: {lineage_status.unlinked_root_snapshots}")
    print(
        "Derived lineage components: "
        f"{lineage_status.derived_lineage_components}"
    )
    print(
        "Cross-organization accepted links: "
        f"{lineage_status.cross_organization_accepted_links}"
    )
    print(
        "Same-organization accepted links: "
        f"{lineage_status.same_organization_accepted_links}"
    )
    print(
        "Largest predecessor chain size: "
        f"{lineage_status.largest_predecessor_chain_size}"
    )


def _sqlite_table_exists(db_path: Path, table_name: str) -> bool:
    from contextlib import closing

    from app.storage.database import get_connection

    with closing(get_connection(db_path)) as connection:
        row = connection.execute(
            """
            SELECT 1
            FROM sqlite_master
            WHERE type = 'table'
              AND name = ?
            """,
            (table_name,),
        ).fetchone()
    return row is not None


def _export_history_command(args: Namespace) -> int:
    from app.data_io import export_history_to_csv

    from app.storage.repositories import SQLiteRepository

    repository = SQLiteRepository(args.db)
    result = export_history_to_csv(repository, args.out)
    print(
        f"Exported {result.row_count} historical matches to "
        f"{result.output_path.as_posix()}"
    )
    return 0


def _import_replay_trajectory_command(args: Namespace) -> int:
    from app.replay_trajectory import (
        ReplayTrajectoryError,
        import_replay_trajectory,
    )

    try:
        result = import_replay_trajectory(args.input, args.local_data_dir)
    except ReplayTrajectoryError as exc:
        print(f"REJECTED {exc}", file=sys.stderr)
        return 1

    print(
        f"{result.status} match_id={result.match_id} "
        f"snapshots={result.snapshot_count} "
        f"replay_sha256={result.replay_sha256} "
        f"size_bytes={result.artifact_size_bytes} "
        f"artifact={result.destination.as_posix()}"
    )
    return 0


def _build_replay_trajectory_dataset_command(args: Namespace) -> int:
    from app.replay_trajectory_dataset import (
        ReplayTrajectoryDatasetError,
        build_replay_trajectory_dataset,
    )

    try:
        result = build_replay_trajectory_dataset(
            args.input_dir,
            args.output_dir,
        )
    except ReplayTrajectoryDatasetError as exc:
        print(f"REJECTED {exc}", file=sys.stderr)
        return 1

    horizons = result.outcome_rows_by_horizon
    print(
        f"{result.status} matches={result.match_count} "
        f"snapshots={result.snapshot_count} "
        f"decisions={result.decision_row_count} "
        f"outcomes={result.outcome_row_count} "
        f"horizon_120={horizons[120]} "
        f"horizon_180={horizons[180]} "
        f"horizon_300={horizons[300]} "
        f"output_dir={result.output_dir.as_posix()}"
    )
    return 0


def _build_replay_state_training_set_command(args: Namespace) -> int:
    from app.replay_state_training import (
        ReplayStateTrainingError,
        build_replay_state_training_set,
    )

    try:
        result = build_replay_state_training_set(
            args.dataset_dir,
            args.output_dir,
        )
    except ReplayStateTrainingError as exc:
        print(f"REJECTED {exc}", file=sys.stderr)
        return 1

    print(
        f"{result.status} matches={result.source_match_count} "
        f"snapshots={result.source_snapshot_count} "
        f"decisions={result.source_decision_row_count} "
        f"outcomes={result.source_outcome_row_count} "
        f"training_rows={result.training_row_count}"
    )
    return 0


def _evaluate_replay_state_baseline_command(args: Namespace) -> int:
    from app.replay_state_baseline import (
        ReplayStateBaselineError,
        evaluate_replay_state_baseline,
    )

    try:
        result = evaluate_replay_state_baseline(
            args.training_dir,
            args.output_dir,
        )
    except ReplayStateBaselineError as exc:
        print(f"REJECTED {exc}", file=sys.stderr)
        return 1

    print(result.status)
    return 0


def _evaluate_replay_state_tournament_holdout_command(args: Namespace) -> int:
    from app.replay_state_tournament_holdout import (
        ReplayStateTournamentHoldoutError,
        evaluate_replay_state_tournament_holdout,
    )

    try:
        result = evaluate_replay_state_tournament_holdout(
            args.training_dir,
            args.trajectory_dir,
            args.train_league_id,
            args.test_league_id,
            args.output_dir,
        )
    except ReplayStateTournamentHoldoutError as exc:
        print(f"REJECTED {exc}", file=sys.stderr)
        return 1

    print(result.status)
    return 0


def _build_replay_state_model_command(args: Namespace) -> int:
    from app.replay_state_model import (
        ReplayStateModelError,
        build_replay_state_model,
    )

    try:
        result = build_replay_state_model(
            args.training_dir,
            args.trajectory_dir,
            args.league_id,
            args.output_dir,
        )
    except ReplayStateModelError as exc:
        print(f"REJECTED {exc}", file=sys.stderr)
        return 1

    print(result.status)
    return 0


def _score_replay_state_model_command(args: Namespace) -> int:
    from app.replay_state_model import (
        ReplayStateModelError,
        score_replay_state_model,
    )

    try:
        result = score_replay_state_model(
            args.model_dir,
            args.input,
            args.output,
        )
    except ReplayStateModelError as exc:
        print(f"REJECTED {exc}", file=sys.stderr)
        return 1

    print(result.status)
    return 0


def _score_replay_state_history_command(args: Namespace) -> int:
    from app.replay_state_history import (
        ReplayStateHistoryError,
        score_replay_state_history,
    )
    from app.replay_state_model import ReplayStateModelError

    try:
        result = score_replay_state_history(
            args.model_dir,
            args.input,
            args.output,
        )
    except (ReplayStateHistoryError, ReplayStateModelError) as exc:
        print(f"REJECTED {exc}", file=sys.stderr)
        return 1

    print(result.status)
    return 0


def _ingest_live_state_snapshot_command(args: Namespace) -> int:
    from app.live_state_signal import LiveStateSignalError
    from app.live_state_signal import ingest_live_state_snapshot
    from app.replay_state_history import ReplayStateHistoryError
    from app.replay_state_model import ReplayStateModelError

    try:
        result = ingest_live_state_snapshot(
            args.model_dir,
            args.state_dir,
            args.input,
            args.output,
        )
    except (
        LiveStateSignalError,
        ReplayStateHistoryError,
        ReplayStateModelError,
    ) as exc:
        print(f"REJECTED {exc}", file=sys.stderr)
        return 1

    print(result.status)
    return 0


def _ingest_dota_gsi_payload_command(args: Namespace) -> int:
    from app.dota_gsi_live import DotaGSILiveError, ingest_dota_gsi_payload
    from app.live_state_signal import LiveStateSignalError
    from app.replay_state_history import ReplayStateHistoryError
    from app.replay_state_model import ReplayStateModelError

    try:
        result = ingest_dota_gsi_payload(
            args.model_dir,
            args.state_dir,
            args.input,
            args.output,
        )
    except (
        DotaGSILiveError,
        LiveStateSignalError,
        ReplayStateHistoryError,
        ReplayStateModelError,
    ) as exc:
        print(f"REJECTED {exc}", file=sys.stderr)
        return 1

    print(result.status)
    return 0


def _run_dota_gsi_live_command(args: Namespace) -> int:
    from app.dota_gsi_listener import DotaGSIListenerError, run_dota_gsi_live

    expected_token = os.environ.get(args.auth_token_env)
    if not expected_token:
        print("ERROR reason=auth_token_environment_missing", file=sys.stderr)
        return 1
    try:
        result = run_dota_gsi_live(
            host=args.host,
            port=args.port,
            model_dir=args.model_dir,
            state_dir=args.state_dir,
            signal_dir=args.signal_dir,
            max_payloads=args.max_payloads,
            idle_timeout_seconds=args.idle_timeout_seconds,
            expected_token=expected_token,
        )
    except DotaGSIListenerError as exc:
        print(f"ERROR reason={exc.reason}", file=sys.stderr)
        return 1

    print(result.summary)
    if result.accepted == 0 and result.termination_reason == "idle_timeout":
        print("NO_PAYLOADS")
    else:
        print("DONE")
    return 0


def _sync_live_state_jsonl_command(args: Namespace) -> int:
    from app.live_state_jsonl import LiveStateJsonlError, sync_live_state_jsonl

    try:
        result = sync_live_state_jsonl(
            args.model_dir,
            args.state_dir,
            args.input,
            args.signal_dir,
            args.cursor,
            args.output,
        )
    except LiveStateJsonlError as exc:
        print(f"REJECTED {exc}", file=sys.stderr)
        return 1

    print(result.status)
    return 0


def _capture_dota_gsi_probe_command(args: Namespace) -> int:
    from app.dota_gsi_probe import DotaGSIProbeError, capture_dota_gsi_probe

    expected_token = os.environ.get(args.auth_token_env)
    if not expected_token:
        print("ERROR reason=auth_token_environment_missing", file=sys.stderr)
        return 1
    try:
        result = capture_dota_gsi_probe(
            host=args.host,
            port=args.port,
            output_dir=args.output_dir,
            max_payloads=args.max_payloads,
            idle_timeout_seconds=args.idle_timeout_seconds,
            expected_token=expected_token,
        )
    except DotaGSIProbeError as exc:
        print(f"ERROR reason={exc.reason}", file=sys.stderr)
        return 1

    print(result.status)
    return 0


def _train_historical_ml_command(args: Namespace) -> int:
    db_path = Path(args.db)
    if not db_path.exists():
        print(
            f"Database not found: {db_path.as_posix()}. "
            "Run sync-history first."
        )
        return 1

    from app.history import DEFAULT_HISTORICAL_COMPETITION_SCOPE
    from app.historical_ml import train_historical_model_from_repository

    from app.storage.repositories import SQLiteRepository

    repository = SQLiteRepository(db_path)
    result = train_historical_model_from_repository(
        repository,
        model_path=args.model_path,
        decay_days=args.decay_days,
    )
    print("Historical ML v2 training")
    _print_historical_competition_scope(DEFAULT_HISTORICAL_COMPETITION_SCOPE)
    print(f"usable feature rows: {result.rows}")
    print(f"feature count: {result.feature_count}")
    print(f"decay days: {args.decay_days:g}")
    if result.split is not None:
        print(f"train rows: {result.split.train_rows}")
        print(f"validation rows: {result.split.validation_rows}")
        print(f"test rows: {result.split.test_rows}")
    _print_historical_metrics("train", result.train_metrics)
    _print_historical_metrics("validation", result.validation_metrics)
    _print_historical_metrics("test", result.test_metrics)
    print(f"model artifact path: {_format_optional_path(result.model_path)}")
    print(f"trained: {result.trained}")
    print(f"message: {result.message}")
    return 0 if result.trained else 1


def _historical_ml_status_command(args: Namespace) -> int:
    from app.history import DEFAULT_HISTORICAL_COMPETITION_SCOPE

    print("Historical ML v2 status")
    print(f"Database: {Path(args.db).as_posix()}")
    print(f"Model artifact: {Path(args.model_path).as_posix()}")
    print(f"Decay days: {args.decay_days:g}")
    _print_historical_competition_scope(DEFAULT_HISTORICAL_COMPETITION_SCOPE)

    db_path = Path(args.db)
    if not db_path.exists():
        from app.historical_ml import HISTORICAL_ML_FEATURE_NAMES

        print("Raw historical matches: 0")
        print("Raw usable winner records: 0")
        print("Scope-eligible feature-history matches: 0")
        print("Scope-eligible target matches: 0")
        print("Usable labeled feature rows: 0")
        print(f"Feature count: {len(HISTORICAL_ML_FEATURE_NAMES)}")
        print("Configured minimum rows: 100 total, 60 train, 15 validation, 15 test")
        print("Temporal split ready: no")
        print("Reason: Database not found. Run sync-history first.")
        _print_historical_artifact_status(Path(args.model_path))
        return 0

    from app.historical_ml import build_historical_ml_status

    from app.storage.repositories import SQLiteRepository

    repository = SQLiteRepository(db_path)
    status = build_historical_ml_status(
        repository,
        model_path=args.model_path,
        decay_days=args.decay_days,
    )
    minimums = status.minimum_rows_policy
    print(f"Raw historical matches: {status.historical_matches}")
    print(f"Raw usable winner records: {status.raw_usable_winner_records}")
    print(
        "Scope-eligible feature-history matches: "
        f"{status.scope_eligible_feature_history_matches}"
    )
    print(f"Scope-eligible target matches: {status.scope_eligible_target_matches}")
    print(f"Usable labeled feature rows: {status.usable_feature_rows}")
    print(f"Feature count: {status.feature_count}")
    print(
        "Configured minimum rows: "
        f"{minimums.minimum_total_rows} total, "
        f"{minimums.minimum_train_rows} train, "
        f"{minimums.minimum_validation_rows} validation, "
        f"{minimums.minimum_test_rows} test"
    )
    print(f"Temporal split ready: {'yes' if status.split_ready else 'no'}")
    print(f"Projected train rows: {status.split.train_rows}")
    print(f"Projected validation rows: {status.split.validation_rows}")
    print(f"Projected test rows: {status.split.test_rows}")
    print(f"Reason: {status.readiness_reason}")
    print(f"Model artifact exists: {'yes' if status.model_artifact_exists else 'no'}")
    print(
        "Artifact compatible: "
        f"{'yes' if status.model_artifact_compatible else 'no'}"
    )
    if status.artifact_incompatibility_reason is not None:
        print(f"Artifact reason: {status.artifact_incompatibility_reason}")
    print(
        "Artifact feature schema version: "
        f"{status.artifact_feature_schema_version or 'unknown'}"
    )
    print(
        "Artifact training timestamp: "
        f"{_format_optional_datetime(status.artifact_training_timestamp)}"
    )
    scope_id = (
        status.artifact_competition_scope_policy.get("scope_id")
        if status.artifact_competition_scope_policy is not None
        else None
    )
    feature_history_scope_id = (
        status.artifact_feature_history_scope_policy.get("scope_id")
        if status.artifact_feature_history_scope_policy is not None
        else None
    )
    print(f"Artifact competition scope: {scope_id or 'unknown'}")
    print(
        "Artifact feature history scope: "
        f"{feature_history_scope_id or 'unknown'}"
    )
    print(
        "Artifact feature history semantics: "
        f"{status.artifact_feature_history_scope_semantics or 'unknown'}"
    )
    _print_recorded_historical_metrics(status.artifact_recorded_metrics)
    return 0


def _evaluate_historical_ml_command(args: Namespace) -> int:
    db_path = Path(args.db)
    if not db_path.exists():
        print(
            f"Database not found: {db_path.as_posix()}. "
            "Run sync-history first."
        )
        return 1

    from app.history import DEFAULT_HISTORICAL_COMPETITION_SCOPE
    from app.historical_ml import (
        HistoricalModelCompatibilityError,
        evaluate_historical_model_from_repository,
    )

    from app.storage.repositories import SQLiteRepository

    repository = SQLiteRepository(db_path)
    try:
        result = evaluate_historical_model_from_repository(
            repository,
            model_path=args.model_path,
            decay_days=args.decay_days,
        )
    except (FileNotFoundError, HistoricalModelCompatibilityError) as exc:
        print(str(exc))
        return 1

    print("Historical ML v2 current-dataset evaluation")
    _print_historical_competition_scope(DEFAULT_HISTORICAL_COMPETITION_SCOPE)
    print(f"usable feature rows: {result.rows}")
    print(f"feature count: {result.feature_count}")
    print(f"decay days: {args.decay_days:g}")
    if result.split is not None:
        print(f"train rows: {result.split.train_rows}")
        print(f"validation rows: {result.split.validation_rows}")
        print(f"test rows: {result.split.test_rows}")
    print("Recorded artifact metrics:")
    _print_recorded_historical_metrics(result.recorded_metrics)
    print("Current dataset metrics:")
    _print_historical_metrics("train", result.train_metrics)
    _print_historical_metrics("validation", result.validation_metrics)
    _print_historical_metrics("test", result.test_metrics)
    print(f"evaluated: {result.evaluated}")
    print(f"message: {result.message}")
    return 0 if result.evaluated else 1


def _diagnose_historical_ml_command(args: Namespace) -> int:
    db_path = Path(args.db)
    if not db_path.exists():
        print(f"Database not found: {db_path.as_posix()}. Run sync-history first.")
        return 1

    from app.history import DEFAULT_HISTORICAL_COMPETITION_SCOPE
    from app.historical_ml import (
        diagnose_historical_ml_from_repository,
        rank_catboost_candidates,
    )

    from app.storage.repositories import SQLiteRepository

    repository = SQLiteRepository(db_path)
    result = diagnose_historical_ml_from_repository(
        repository,
        logistic_model_path=args.model_path,
    )
    print("Historical ML diagnostics")
    _print_historical_competition_scope(DEFAULT_HISTORICAL_COMPETITION_SCOPE)
    print("Prediction mode: PRE_MATCH series winner")
    print("Draft usage: forbidden for PRE_MATCH")
    print(f"Rows: {result.rows}")
    print(f"Feature count: {result.feature_count}")
    if result.split is not None:
        print(f"Train rows: {result.split.train_rows}")
        print(f"Validation rows: {result.split.validation_rows}")
        print(f"Test rows: {result.split.test_rows}")
    for partition, rate in result.split_positive_label_rates.items():
        print(f"{partition} positive label rate: {rate:.3f}")
    if not result.evaluated:
        print(f"message: {result.message}")
        return 1

    for baseline in result.baselines:
        print()
        print(f"Baseline: {baseline.name}")
        print(f"Train prior probability: {baseline.train_probability:.6f}")
        _print_historical_metrics("train", baseline.diagnostics.train_metrics)
        _print_historical_metrics(
            "validation",
            baseline.diagnostics.validation_metrics,
        )
        _print_historical_metrics("test", baseline.diagnostics.test_metrics)
    if result.logistic is not None:
        print()
        print("LOGISTIC baseline (in-memory, current pipeline)")
        _print_historical_metrics("train", result.logistic.train_metrics)
        _print_historical_metrics("validation", result.logistic.validation_metrics)
        _print_historical_metrics("test", result.logistic.test_metrics)
        _print_probability_buckets(result.logistic.test_probability_buckets)
        _print_chronological_buckets(result.logistic.test_chronological_buckets)
    print()
    if not result.catboost_available:
        print("CatBoost candidate comparison unavailable: CatBoost is not installed.")
    else:
        print("CatBoost deterministic configuration:")
        print("  loss_function=Logloss")
        print("  random_seed=42")
        print("  verbose=False")
        print("  allow_writing_files=False")
        print("  learning_rate=0.03")
        print("  iterations=300")
        print("Candidate selection: validation Brier, log loss, accuracy")
        print("Top CatBoost candidates:")
        top_candidates = rank_catboost_candidates(result.catboost_candidates)[:5]
        for candidate in top_candidates:
            config = candidate.config
            metrics = candidate.diagnostics.validation_metrics
            print(
                "  "
                f"decay={config.decay_days:g} depth={config.depth} "
                f"l2={config.l2_leaf_reg:g} "
                f"val_brier={metrics.brier_score:.6f} "
                f"val_log_loss={metrics.log_loss:.6f} "
                f"val_accuracy={metrics.accuracy:.3f}"
            )
        if result.selected_catboost is not None:
            selected = result.selected_catboost
            config = selected.config
            print("Selected CatBoost candidate:")
            print(
                f"  decay={config.decay_days:g} depth={config.depth} "
                f"l2={config.l2_leaf_reg:g}"
            )
            _print_historical_metrics("train", selected.diagnostics.train_metrics)
            _print_historical_metrics(
                "validation",
                selected.diagnostics.validation_metrics,
            )
            _print_historical_metrics("test", selected.diagnostics.test_metrics)
            print("CatBoost feature importance:")
            for name, importance in selected.feature_importance:
                print(f"  {name}: {importance:.6f}")
    print()
    _print_feature_drift("Validation feature drift", result.validation_feature_drift)
    _print_feature_drift("Test feature drift", result.test_feature_drift)
    print(f"message: {result.message}")
    return 0


def _draft_ml_status_command(args: Namespace) -> int:
    db_path = Path(args.db)
    print("Draft ML status")
    print(f"Database: {db_path.as_posix()}")
    print(f"Model artifact: {Path(args.model_path).as_posix()}")

    if not db_path.exists() or not _sqlite_table_exists(db_path, "historical_dota_games"):
        _print_empty_draft_ml_status(Path(args.model_path))
        return 0

    from app.draft_ml import build_draft_ml_status

    from app.storage.repositories import SQLiteRepository

    repository = SQLiteRepository(db_path)
    status = build_draft_ml_status(repository, model_path=args.model_path)
    print(f"Prediction mode: {status.prediction_mode}")
    print(f"Draft provider: {status.provider}")
    print(f"Raw historical games: {status.raw_historical_games}")
    print(f"Complete draft target games: {status.complete_draft_target_games}")
    print(f"Usable post-draft feature rows: {status.usable_post_draft_feature_rows}")
    print(f"Categorical feature count: {status.categorical_feature_count}")
    print(f"Numeric feature count: {status.numeric_feature_count}")
    print(f"Feature schema version: {status.feature_schema_version}")
    print(f"Projected train rows: {status.split.train_rows}")
    print(f"Projected validation rows: {status.split.validation_rows}")
    print(f"Projected test rows: {status.split.test_rows}")
    print(f"Temporal split ready: {'yes' if status.split_ready else 'no'}")
    print(f"Reason: {status.readiness_reason}")
    print(f"Patch semantics: {status.patch_semantics}")
    print(f"Source-link coverage: {status.source_link_coverage:.1%}")
    print(f"Artifact exists: {'yes' if status.artifact_exists else 'no'}")
    print(f"Artifact compatible: {'yes' if status.artifact_compatible else 'no'}")
    if status.artifact_reason is not None:
        print(f"Artifact reason: {status.artifact_reason}")
    return 0


def _train_draft_ml_command(args: Namespace) -> int:
    db_path = Path(args.db)
    if not db_path.exists():
        print(f"Database not found: {db_path.as_posix()}. Run sync-drafts first.")
        return 1

    from app.draft_ml import train_draft_model_from_repository
    from app.draft_ml.model import DraftModelCompatibilityError

    from app.storage.repositories import SQLiteRepository

    repository = SQLiteRepository(db_path)
    try:
        result = train_draft_model_from_repository(
            repository,
            model_path=args.model_path,
        )
    except DraftModelCompatibilityError as exc:
        print(str(exc))
        return 1

    print("POST_DRAFT map ML training")
    print("Prediction mode: POST_DRAFT_MAP")
    print("Provider: opendota")
    print(f"Usable rows: {result.rows}")
    print(f"Categorical feature count: {result.categorical_feature_count}")
    print(f"Numeric feature count: {result.numeric_feature_count}")
    if result.split is not None:
        print(f"Train rows: {result.split.train_rows}")
        print(f"Validation rows: {result.split.validation_rows}")
        print(f"Test rows: {result.split.test_rows}")
    if result.selected_candidate is not None:
        candidate = result.selected_candidate
        print(
            "Selected CatBoost parameters: "
            f"depth={candidate.config.depth}, "
            f"l2_leaf_reg={candidate.config.l2_leaf_reg:g}, "
            f"learning_rate={candidate.config.learning_rate:g}"
        )
        _print_historical_metrics("train", candidate.train_metrics)
        _print_historical_metrics("validation", candidate.validation_metrics)
        _print_historical_metrics("test", candidate.test_metrics)
    print(f"model artifact path: {_format_optional_path(result.model_path)}")
    print(f"trained: {result.trained}")
    print(f"message: {result.message}")
    return 0 if result.trained else 1


def _evaluate_draft_ml_command(args: Namespace) -> int:
    db_path = Path(args.db)
    if not db_path.exists():
        print(f"Database not found: {db_path.as_posix()}. Run sync-drafts first.")
        return 1

    from app.draft_ml import (
        DraftModelCompatibilityError,
        evaluate_draft_model_from_repository,
    )

    from app.storage.repositories import SQLiteRepository

    repository = SQLiteRepository(db_path)
    try:
        result = evaluate_draft_model_from_repository(
            repository,
            model_path=args.model_path,
        )
    except (FileNotFoundError, DraftModelCompatibilityError) as exc:
        print(str(exc))
        return 1

    print("POST_DRAFT map ML evaluation")
    print(f"Rows: {result.rows}")
    print("Recorded artifact metrics:")
    if isinstance(result.recorded_metrics, Mapping):
        _print_recorded_historical_metrics(
            cast(Mapping[str, Mapping[str, object]], result.recorded_metrics)
        )
    print("Current dataset metrics:")
    _print_historical_metrics("current", result.current_metrics)
    print(f"evaluated: {result.evaluated}")
    print(f"message: {result.message}")
    return 0 if result.evaluated else 1


def _format_optional_path(path: Path | None) -> str:
    if path is None:
        return "-"
    return path.as_posix()


def _print_historical_metrics(label: str, metrics: Any | None) -> None:
    if metrics is None:
        print(f"{label} metrics: unavailable")
        return

    print(
        f"{label} Brier / log loss / accuracy: "
        f"{metrics.brier_score:.6f} / {metrics.log_loss:.6f} / "
        f"{metrics.accuracy:.3f}"
    )
    print(f"{label} positive label rate: {metrics.positive_label_rate:.3f}")
    print(
        f"{label} average predicted probability: "
        f"{metrics.average_predicted_probability:.3f}"
    )


def _print_probability_buckets(buckets: Sequence[Any]) -> None:
    if not buckets:
        print("Test probability buckets: unavailable")
        return
    print("Test probability buckets:")
    for bucket in buckets:
        print(
            f"  [{bucket.lower:.1f}, {bucket.upper:.1f}): "
            f"rows={bucket.rows}, "
            f"mean_p={bucket.mean_predicted_probability:.3f}, "
            f"observed={bucket.observed_positive_rate:.3f}, "
            f"gap={bucket.absolute_calibration_gap:.3f}"
        )


def _print_chronological_buckets(buckets: Sequence[Any]) -> None:
    if not buckets:
        print("Test chronological buckets: unavailable")
        return
    print("Test chronological buckets:")
    for index, bucket in enumerate(buckets, start=1):
        metrics = bucket.metrics
        print(
            f"  {index}. rows={bucket.rows}, "
            f"range={bucket.timestamp_start.isoformat()} to "
            f"{bucket.timestamp_end.isoformat()}, "
            f"label_rate={metrics.positive_label_rate:.3f}, "
            f"avg_p={metrics.average_predicted_probability:.3f}, "
            f"brier={metrics.brier_score:.6f}, "
            f"log_loss={metrics.log_loss:.6f}, "
            f"accuracy={metrics.accuracy:.3f}"
        )


def _print_feature_drift(label: str, drifts: Sequence[Any]) -> None:
    print(label + ":")
    if not drifts:
        print("  unavailable")
        return
    for drift in drifts:
        print(
            f"  {drift.feature_name}: "
            f"shift={drift.standardized_mean_shift:.3f}, "
            f"train_mean={drift.train_mean:.3f}, "
            f"other_mean={drift.other_mean:.3f}, "
            f"train_std={drift.train_std:.3f}"
        )


def _print_empty_draft_ml_status(model_path: Path) -> None:
    print("Prediction mode: POST_DRAFT_MAP")
    print("Draft provider: opendota")
    print("Raw historical games: 0")
    print("Complete draft target games: 0")
    print("Usable post-draft feature rows: 0")
    print("Categorical feature count: 0")
    print("Numeric feature count: 0")
    print("Feature schema version: 1")
    print("Projected train rows: 0")
    print("Projected validation rows: 0")
    print("Projected test rows: 0")
    print("Temporal split ready: no")
    print("Reason: No draft history found. Run sync-drafts first.")
    print("Patch semantics: trusted provider patch when present; no date inference")
    print("Source-link coverage: 0.0%")
    print(f"Artifact exists: {'yes' if model_path.exists() else 'no'}")
    print("Artifact compatible: no")


def _print_recorded_historical_metrics(
    metrics: Mapping[str, Mapping[str, object]],
) -> None:
    if not metrics:
        print("Recorded metrics: unavailable")
        return

    for partition in ("train", "validation", "test"):
        partition_metrics = metrics.get(partition)
        if partition_metrics is None:
            continue
        brier = _metric_float(partition_metrics, "brier_score")
        logloss = _metric_float(partition_metrics, "log_loss")
        accuracy = _metric_float(partition_metrics, "accuracy")
        row_count = _metric_int(partition_metrics, "row_count")
        print(
            f"Recorded {partition}: rows={row_count}, "
            f"Brier={brier:.6f}, log_loss={logloss:.6f}, "
            f"accuracy={accuracy:.3f}"
        )


def _print_historical_competition_scope(policy: Any) -> None:
    from app.history import HISTORICAL_COMPETITION_CLASSIFICATION_PRECEDENCE

    ordered_families = [
        family
        for family in HISTORICAL_COMPETITION_CLASSIFICATION_PRECEDENCE
        if family in policy.allowed_families
    ]
    family_names = ", ".join(family.name for family in ordered_families)
    qualifier_policy = "excluded" if policy.exclude_qualifiers else "included"
    print(f"Competition scope: {policy.scope_id}")
    print(
        "Scope target start: "
        f"{policy.target_start_at.isoformat()} inclusive"
    )
    print(f"Allowed competition families: {family_names}")
    print(f"Qualifier policy: {qualifier_policy}")
    print(f"Match-history universe: {policy.scope_id} (same as target scope)")


def _print_historical_artifact_status(model_path: Path) -> None:
    from app.historical_ml import HistoricalModelCompatibilityError
    from app.historical_ml import load_historical_model

    if not model_path.exists():
        print("Model artifact exists: no")
        print("Artifact compatible: no")
        print("Artifact feature schema version: unknown")
        print("Artifact training timestamp: unavailable")
        print("Artifact competition scope: unknown")
        print("Artifact feature history scope: unknown")
        print("Artifact feature history semantics: unknown")
        return

    print("Model artifact exists: yes")
    try:
        artifact = load_historical_model(model_path)
    except (FileNotFoundError, HistoricalModelCompatibilityError) as exc:
        print("Artifact compatible: no")
        print(f"Artifact reason: {exc}")
        print("Artifact feature schema version: unknown")
        print("Artifact training timestamp: unavailable")
        print("Artifact competition scope: unknown")
        print("Artifact feature history scope: unknown")
        print("Artifact feature history semantics: unknown")
        return

    print("Artifact compatible: yes")
    print(f"Artifact feature schema version: {artifact.feature_schema_version}")
    print(
        "Artifact training timestamp: "
        f"{_format_optional_datetime(artifact.training_timestamp)}"
    )
    print(
        "Artifact competition scope: "
        f"{artifact.competition_scope_policy.get('scope_id', 'unknown')}"
    )
    print(
        "Artifact feature history scope: "
        f"{artifact.feature_history_scope_policy.get('scope_id', 'unknown')}"
    )
    print(
        "Artifact feature history semantics: "
        f"{artifact.feature_history_scope_semantics}"
    )
    _print_recorded_historical_metrics(artifact.evaluation_metrics)


def _metric_float(metrics: Mapping[str, object], key: str) -> float:
    value = metrics.get(key, 0.0)
    if isinstance(value, int | float | str):
        return float(value)
    return 0.0


def _metric_int(metrics: Mapping[str, object], key: str) -> int:
    value = metrics.get(key, 0)
    if isinstance(value, int | str):
        return int(value)
    return 0


def _format_optional_datetime(value: object) -> str:
    if value is None:
        return "-"
    return str(value)


def _format_datetime_range(
    start: datetime | None,
    end: datetime | None,
) -> str:
    if start is None or end is None:
        return "-"
    return f"{start.isoformat()} to {end.isoformat()}"


def _format_history_date(value: datetime) -> str:
    return value.date().isoformat()


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise ArgumentTypeError("must be an integer") from exc

    if parsed < 1:
        raise ArgumentTypeError("must be at least 1")
    return parsed


def _non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise ArgumentTypeError("must be an integer") from exc

    if parsed < 0:
        raise ArgumentTypeError("must not be negative")
    return parsed


def _port_number(value: str) -> int:
    parsed = _positive_int(value)
    if parsed > 65_535:
        raise ArgumentTypeError("must be at most 65535")
    return parsed


def _pandascore_page_size(value: str) -> int:
    parsed = _positive_int(value)
    if parsed > 100:
        raise ArgumentTypeError("must be at most 100")
    return parsed


def _replay_download_count(value: str) -> int:
    parsed = _positive_int(value)
    if parsed > 25:
        raise ArgumentTypeError("must be at most 25")
    return parsed


def _utc_start_date(value: str) -> datetime:
    parsed = _date_value(value)
    return datetime.combine(parsed, datetime_time.min, tzinfo=timezone.utc)


def _utc_end_date(value: str) -> datetime:
    parsed = _date_value(value)
    return datetime.combine(parsed, datetime_time.max, tzinfo=timezone.utc)


def _date_value(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ArgumentTypeError("must be a date in YYYY-MM-DD format") from exc


def _utc_datetime(value: str) -> datetime:
    raw_value = value.strip()
    if raw_value.endswith("Z"):
        raw_value = f"{raw_value[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(raw_value)
    except ValueError as exc:
        raise ArgumentTypeError(
            "must be an ISO-8601 timestamp with timezone, "
            "for example 2026-07-07T12:00:00Z"
        ) from exc

    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ArgumentTypeError(
            "must include a timezone, for example 2026-07-07T12:00:00Z"
        )
    return parsed.astimezone(timezone.utc)


def _non_empty_text(value: str) -> str:
    parsed = value.strip()
    if not parsed:
        raise ArgumentTypeError("must not be empty")
    return parsed


def _positive_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise ArgumentTypeError("must be a number") from exc

    if parsed <= 0:
        raise ArgumentTypeError("must be greater than 0")
    return parsed


if __name__ == "__main__":
    raise SystemExit(main())
