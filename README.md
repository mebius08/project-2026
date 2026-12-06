# Dota 2 Analytics — project-2026

## About

This course project collects professional Dota 2 match data, parses replays and
builds historical game states for prediction research. The FastAPI site shows
the match archive, economy and team observations from PostgreSQL.
The course requirements and submission map are in
[Practices L2-L6](docs/university-practices.md).

The repository includes replay-state experiments and a prototype for building
one historical Radiant-win training row. LIVE adapters have limited coverage.

## Quick Start

For the existing match archive, use [Docker Compose](#postgresql-with-docker-compose).
To run the web app directly against a PostgreSQL instance reachable from your host:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-web-dev.txt
```

Export `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_USER` and
`POSTGRES_PASSWORD` for that instance, then start the web app:

```bash
python app.py --reload
```

Open http://127.0.0.1:5001/ or the server-rendered
http://127.0.0.1:5001/archive?team=Spirit&limit=20. The launcher uses the
environment of the current shell. Compose's database port is internal to Docker.

Install the extra libraries for replay processing, ML and tests into the same environment:

```bash
python -m pip install -e '.[replay,ml,dev]'
python -m app.cli --help
```

`requirements-web.txt` supplies the package and Docker image with the same
pinned web runtime. Install `.[replay]` for the import/export tools and use
`.[ml]` for the model dependencies. The `dev` extra adds pytest and Ruff.

### User features and routes

Users can browse stored matches, open a match's details, refresh the archive,
inspect economy history and team point-of-view observations, and select a game
time to compare available historical observations. The interface reports empty
datasets and unavailable data instead of fabricating observations.

| Method | URL | User action | Status |
|---|---|---|---|
| GET | `/` | Open the match browser | Implemented |
| GET | `/archive?team=...&limit=50` | Browse/filter HTML archive without JavaScript | Implemented |
| GET | `/api/matches` | List stored matches | Implemented |
| GET | `/api/matches/{source}/{source_match_id}` | Open one match | Implemented |
| GET | `/api/matches/{source}/{source_match_id}/economy` | Inspect economy history | Implemented |
| GET | `/api/matches/{source}/{source_match_id}/pov` | Inspect team observations | Implemented |

The current web API is read-only. Match imports run through existing CLI tools;
no POST, PUT or DELETE endpoints are needed for this first page. Live match
selection and prediction remain planned features that require reliable source
coverage and validation before their API contracts are defined.

## Analytics REST API

With the local server running, check the page and API from another terminal:

```bash
python tools/check_api.py --base-url http://127.0.0.1:5001
```

The checker defaults to port 8000 for Compose. See
[the endpoint documentation](docs.md) for response formats.

### Web image in GitHub Container Registry

After a push to `university`, `.github/workflows/ci.yml` (`University web CI`) publishes
`ghcr.io/mebius08/dota-analytics-web` only after the existing lint, focused tests,
course unit tests, Docker build and real container HTTP pytest checks pass. Pull requests run CI without
publishing. A separate publication job builds the checked commit when its SHA
tag does not yet exist, without repeating the tests. It uses only the built-in
`GITHUB_TOKEN` with `contents: read` and `packages: write`.

The moving tag `:university` identifies the most recently published build; a
full `:<commit-sha>` tag identifies its source revision. The workflow preserves
an existing SHA tag on reruns and serializes publication of the same commit;
registry access errors fail publication instead of being treated as a missing
tag. After pushing, check the
`web` and `publish` jobs in Actions, then open the
[GHCR package](https://github.com/users/mebius08/packages/container/package/dota-analytics-web)
to inspect versions and package access settings. Publishing the image does not
deploy a public website: running the application and PostgreSQL still requires
separate hosting, configuration and persistent storage.

### PostgreSQL with Docker Compose

Copy the environment template without overwriting an existing local file:

```bash
cp -n .env.example .env
```

Set `POSTGRES_PASSWORD` in `.env` to your local database password. Database and
role names are configured with `POSTGRES_DB` and `POSTGRES_USER`. Then run:

```bash
docker compose config --quiet
docker compose up --build -d --wait --wait-timeout 120
python tools/check_api.py --base-url http://127.0.0.1:8000
```

Open **http://127.0.0.1:8000/**. If port 8000 is already occupied, set
`DOTA_ANALYTICS_WEB_PORT` in `.env` and use that port in the URL and check-client.
Compose waits for PostgreSQL's healthcheck before starting the web service;
the web healthcheck verifies that `/api/matches` can read the database.

The web service connects to `db:5432` inside Docker. At startup it ensures that
`historical_matches` exists. A fresh database has an empty archive. Separate
import commands populate matches and telemetry. Startup connection or schema
errors prevent startup. Later database read errors return HTTP 500.

PostgreSQL data persists in the `postgres-data` named volume. These commands
show logs and stop the services while retaining that volume:

```bash
docker compose logs web db
docker compose down
```

## Replay corpus

Run the tools from the repository root with the `replay` extra installed and
the five `POSTGRES_*` variables exported for a PostgreSQL reachable from your
shell. Compose keeps `db:5432` on its internal network. Replay parsing also
requires the local Clarity setup in the [replay probe guide](tools/replay_probe/README.md).

Use the same window for discovery, the allowlist check and ingestion. For the
existing checkpoint, keep its configured `--as-of`:

```bash
AS_OF=2026-10-26T01:52:53Z
python -m tools.discover_pro_matches --as-of "$AS_OF" --apply
python -m tools.select_target_matches --as-of "$AS_OF"
python -m tools.ingest_target_replays --as-of "$AS_OF" --limit 5
python -m tools.ingest_target_replays --as-of "$AS_OF" --limit 5 --run
```

Discovery reads OpenDota and adds catalog metadata. The selector checks the
allowlisted targets. Ingestion uses `--run` for download and parsing and resumes
from its manifest. Its disk threshold is in binary GiB (`--min-free-gib`).

### Import manifest-confirmed replays

Export the PostgreSQL connection variables for the existing database. The batch
command verifies successful manifest entries and commits each match separately.
It imports the catalog, economy, Team POV, heroes, inventory, GLOBAL spatial
frames and enemy observations. A repeat run fills missing rows and reports
conflicts in existing values. Checkpoint and source artifacts are read-only.

```bash
python -m tools.import_replay_batch          # Read-only database preflight
python -m tools.import_replay_batch --apply
python -m tools.import_replay_batch --apply --match-id "$MATCH_ID"
```

`--manifest PATH` can select an existing manifest under
`tools/replay_probe/output/`. `--limit N` limits incomplete matches attempted.
Use `--channel core`, `heroes`, `spatial` or `enemy` to recover one group.
Channel recovery checks that its required parent rows are already present.
For early checkpoint references missing manifest OpenDota metadata, recover
the catalog, economy and paired POV together using the saved metadata or
`selection.json`:

```bash
python -m tools.import_replay_batch --apply --match-id "$MATCH_ID" \
  --channel core --metadata "$LOCAL_METADATA_JSON"
```

The early replay preset uses its existing catalog/economy/POV when importing
the downstream channels. Current gold retains the component-completeness
limitation. Missing positions and inventory observations retain their original
semantics. GLOBAL and Team POV are stored separately.

`bash tools/run_ingestion_batches.sh --run` uses `../venv/bin/python` and the
existing checkpoint to run bounded download, parse and import batches. Run the
importer directly to resume database writes from the checkpoint. Its default
report is `tools/replay_probe/output/postgres-replay-import/report.json`.

### Import experimental historical OOF death predictions

Validate the existing 2206-row export without contacting PostgreSQL:

```bash
python -m tools.import_death_predictions
```

The default source is `tools/replay_probe/output/pov-deaths-oof-four-matches.csv`;
use `--csv-path PATH` for an explicit copy. Validation requires the exact eight
CSV columns, unique match/tick/team/horizon keys, paired Radiant/Dire frames,
consistent increasing actual times/ticks, horizon 30, finite probabilities in
`[0, 1]` and targets exactly `0` or `1`. Source files are read-only.

With the existing five `POSTGRES_*` variables exported for a reachable database,
apply explicitly:

```bash
python -m tools.import_death_predictions --apply
```

The `historical_match_death_predictions` table references the existing
catalog through `(source, source_match_id)` with source `replay_clarity`.
`game_time_seconds` is stored as NUMERIC from Decimal, without rounding or POV
joins; float64 probabilities retain the exported model values. Every row stores
`prediction_origin=HISTORICAL_OUT_OF_FOLD`. The target is a future outcome for
retrospective evaluation only, never a predictor. This provenance refers to the
already validated OOF export; the importer neither retrains nor independently
re-proves held-out training or LIVE availability.

Table creation and inserts share one transaction. Identical repeats are skipped;
conflicting values or frame sets fail with rollback, without overwriting existing
predictions. Missing catalog parents fail the foreign key. Dry-run checks the
local CSV. PostgreSQL parent checks run during `--apply`.

## Tournament competitive stage model

The match domain supports single-elimination and double-elimination stages.
The EWC 2026 parser recognizes its single-elimination playoff path.

The model-oriented competitive stages are:

- `group`
- `crossover`
- `upper_bracket`
- `lower_bracket`
- `single_elimination`
- `grand_final`
- `placement`
- `unknown`

Round detail is preserved separately from the high-level competitive stage.
Quarterfinal and semifinal are round metadata; when there is no upper/lower
bracket context, they currently map to the broader `single_elimination` stage.
Upper-bracket matches mean a loss may move a team to a lower bracket.
Lower-bracket matches normally mean a loss eliminates the team.

Current EWC 2026 stage mapping:

- `Group Stage` -> `group`
- `Survival` / crossover matches -> `crossover`
- `Quarterfinal` / `Semifinal` -> `single_elimination`
- `Grand Final` -> `grand_final`
- `Third place` -> `placement`

`Survival - Grand Final` maps to the crossover stage. Match records can
carry the normalized stage and round.

## Historical analytics

The OpenDota catalog supplies past results. Validated local match contexts
supply player identities, drafts and patches. The historical analytics in
`app/analytics/` compute team strength, draft statistics, player experience
and results, and lineup continuity with point-in-time selection and a 45-day
half-life. Context is retrospective post-draft data.

`python -m tools.fetch_match_context` checks context cache coverage. Add
`--run --limit 5` to fetch up to five missing OpenDota records. With the local
cache and `POSTGRES_*` set, check three targets or write the complete dataset:

```bash
python -m tools.export_historical_features --limit 3
mkdir -p tools/replay_probe/output/ml-stage-1a
python -m tools.export_historical_features \
  --out tools/replay_probe/output/ml-stage-1a/historical-match-features.jsonl
```

Targets come from `PARSE_OK` entries in the replay checkpoint. `--match-id` and
`--limit` restrict targets while retaining the whole local context sample for
experience and a single read-only catalog query for results. The output adds
opponent strength, draft statistics, player results and roster history to each
match record. Choose a new output file to preserve earlier exports. Experience
uses strictly earlier start times. Results require estimated completion plus 24 hours to be
strictly earlier than the target start time. This buffer accounts conservatively
for unmeasured pauses and publication delays.

### Historical training rows and diagnostics

Call `tools.build_radiant_win_row.build_radiant_win_row` with a
`HistoricalSnapshot`, one in-memory match feature record, explicit
`phase="POST_DRAFT"`, a view and the confirmed requested replay tick. The row
contains `X`, `y` and `metadata`. Supply the original OpenDota match payload
to verify and attach the optional result label. Compact and sidecar consumers
can use `load_snapshot_sources`, `prepare_historical_observations` and
`select_historical_snapshot` to reuse validated observations across anchors.

`tools.inspect_historical_snapshot` examines one anchor and its optional
lookback. `tools.export_snapshot_timeline` exports all three historical views
for review. `tools.extract_snapshot_features` produces an optional diagnostic
CSV from that JSONL. The row builder uses the same view projection and numeric
formulas directly in memory.

## Replay-state experiments

The replay-state tools work with canonical compact trajectories, a separate
contract from the one-row Radiant-win prototype. For example, with an existing
`COMPACT` path and explicit `TRAIN_LEAGUE_ID` and `TEST_LEAGUE_ID` values:

```bash
WORK=local-data/replay-state-experiment
python -m app.cli import-replay-trajectory --input "$COMPACT" --local-data-dir "$WORK/trajectories"
python -m app.cli build-replay-trajectory-dataset --input-dir "$WORK/trajectories" --output-dir "$WORK/dataset"
python -m app.cli build-replay-state-training-set --dataset-dir "$WORK/dataset" --output-dir "$WORK/training"
python -m app.cli evaluate-replay-state-baseline --training-dir "$WORK/training" --output-dir "$WORK/baseline"
python -m app.cli evaluate-replay-state-tournament-holdout --training-dir "$WORK/training" \
  --trajectory-dir "$WORK/trajectories" --train-league-id "$TRAIN_LEAGUE_ID" \
  --test-league-id "$TEST_LEAGUE_ID" --output-dir "$WORK/holdout"
python -m app.cli build-replay-state-model --training-dir "$WORK/training" \
  --trajectory-dir "$WORK/trajectories" --league-id "$TRAIN_LEAGUE_ID" --output-dir "$WORK/model"
```

Import the required distinct matches before building the dataset. Tournament
holdout requires separate training and test tournaments in those trajectories.
`score-replay-state-model` and `score-replay-state-history` score with an
existing bundle. See `python -m app.cli --help` for the OpenDota LIVE and GSI
entry points. `python -m tools.evaluate_pov_deaths --help` covers the separate
four-match POV death experiment. The Radiant-win prototype supplies rows for
future research. End-to-end winner training is outside its current scope.

## Tests

```bash
python -m ruff check .
python -m pytest -q tests/test_import_replay_batch.py \
  tests/test_import_hero_snapshots.py tests/test_import_spatial_snapshots.py \
  tests/test_import_enemy_observations.py tests/test_import_death_predictions.py \
  tests/test_export_historical_features.py
```

The `postgres-tests` CI job runs these tests against a temporary PostgreSQL
cluster on a private Unix socket. Locally, install PostgreSQL server tools and
put `initdb`, `pg_ctl` and `postgres` in `PATH` to enable the same tests.
See the [course guide](docs/university-practices.md#l6-test-the-running-docker-application)
for the separate web and Docker HTTP checks.
