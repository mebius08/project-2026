from argparse import ArgumentParser, ArgumentTypeError, Namespace
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from functools import partial
import os
from pathlib import Path
import sys
import time
from typing import TYPE_CHECKING, TextIO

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


def _replay_download_count(value: str) -> int:
    parsed = _positive_int(value)
    if parsed > 25:
        raise ArgumentTypeError("must be at most 25")
    return parsed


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
