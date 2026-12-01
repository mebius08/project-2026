# Dota 2 Analytics — project-2026

## About

This course project collects professional Dota 2 match data, parses replays and
builds historical game states for prediction research. The FastAPI site shows
the match archive, economy and team observations from PostgreSQL.
The course requirements and submission map are in
[Practices L2-L6](docs/university-practices.md).

The research goal is to forecast short-horizon game state and win probability
for a selected professional map as new observations arrive. A forecast needs
observation and prediction timestamps, a model identity and a measure of
uncertainty and data quality. The historical training allowlist does not define
LIVE eligibility; that depends on source coverage and model applicability.
Current adapters have limited LIVE coverage.

## Quick Start

For the existing match archive, use [Docker Compose](#postgresql-with-docker-compose).
To run the web app directly against a PostgreSQL instance reachable from your host:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-web-dev.txt
```

Export `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_USER` and
`POSTGRES_PASSWORD` for that instance, then start the web app:

```bash
.venv/bin/python app.py --reload
```

Open http://127.0.0.1:5001/ or the server-rendered
http://127.0.0.1:5001/archive?team=Spirit&limit=20. The launcher uses the
environment of the current shell. Compose's database port is internal to Docker.

Install the full project in a Python environment for replay processing and ML:

```bash
python -m pip install -e '.[dev]'
python -m app.cli --help
```

`pyproject.toml` defines the full installation. The web requirements keep
the Docker image and course CI free of replay and ML libraries.

```bash
.venv/bin/python -m ruff check .
.venv/bin/python -m pytest -q tests/test_check_api.py \
  tests/test_postgres_api.py tests/test_course_web.py tests/test_text_utils.py \
  tests/test_prices.py tests/test_stats.py tests/test_app.py
```

`tests/test_app.py` runs HTTP checks when `DOTA_TEST_BASE_URL` is set.
See [the L6 guide](docs/university-practices.md#l6-test-the-running-docker-application)
for a Compose smoke test with an isolated PostgreSQL.

## Run for development

With the [Compose configuration](#postgresql-with-docker-compose) set up:

```bash
docker compose up -d --wait db
docker compose build web
docker compose run --rm -p 127.0.0.1:8001:5001 \
  --volume "$PWD/app:/srv/app/app:ro" \
  --volume "$PWD/app.py:/srv/app/app.py:ro" \
  web python app.py --host 0.0.0.0 --reload
```

Open http://127.0.0.1:8001/. This server reads the same PostgreSQL archive as the
regular Compose web service. Python changes reload the server. Refresh the page
to see template and asset changes.

The `/` handler passes the project name and description to
`app/templates/index.html`. Bootstrap 5.3.8 loads before the project's
`/static/css/style.css`; the local SVG mascot is served from `/static/img/`.
`/archive` renders existing matches with Jinja `{% for %}` and supports escaped
team search plus validated `limit=1..200`.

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

### Import historical replay matches

Validate the four canonical compact records with `python -m tools.import_compact_matches`.
For a reachable PostgreSQL with the historical match schema, export the five
`POSTGRES_*` environment variables and add `--apply`. The match key
`(source, source_match_id)` keeps repeat imports from overwriting existing rows.

### Import historical replay economy

Validate the four canonical compact files without connecting to PostgreSQL:

```bash
python -m tools.import_compact_economy
```

The importer uses `load_replay_trajectory`: clocks must be `PROVEN`, team totals
must agree with player totals, and required economic values cannot be missing.
One row per snapshot stores both teams' net worth, current gold and total XP,
plus replay SHA-256, replay tick and actual callback time taken directly from
`source_game_time_seconds`. Nominal `game_time_seconds` is not used as the stored
timestamp. Compact callbacks can be synthetic; this import does not claim that
they are real network frames or that full economy is available from a LIVE feed.
The data is historical oracle context for future charts.

After the four historical catalog entries have been imported, rebuild the web
image to include the separate economy schema. With Compose's database running,
apply explicitly using its existing connection settings:

```bash
docker compose build web
docker compose run --rm --no-deps \
  --volume "$PWD/tools:/srv/app/tools:ro" \
  web python -m tools.import_compact_economy --apply
```

Omit `--apply` to dry-run inside that same container. A PostgreSQL instance
reachable from the host can also use the local command with `--apply` and the
existing five `POSTGRES_*` environment variables.

`historical_match_economy_snapshots` has a foreign key to
`historical_matches(source, source_match_id)`, with unique replay ticks and actual
times per match. The importer creates only the new table, inside the same
transaction as all snapshot inserts; it never creates or updates catalog records.
An identical repeated import skips existing snapshots. Conflicting values, replay
hashes or frame sets fail instead of overwriting data. Any write/validation error
rolls back the batch; failures return exit code 1. Dry-run checks local inputs
only and does not check existing PostgreSQL parents or snapshots.

### Import historical team POV features

Validate the existing four-match POV CSV without contacting PostgreSQL:

```bash
python -m tools.import_pov_features
```

The default input is
`tools/replay_probe/output/global-pov-oracle-four-matches/pov-features.csv`;
`--csv-path PATH` selects an explicit copy. The importer requires the existing
16-column team POV schema and all 2242 rows: 774 for `8960991322`, 532 for
`8960882635`, 524 for `8958734008`, and 412 for `8957013760`. It validates replay
SHA consistency, unique match/tick/team keys, exact Radiant/Dire pairing, increasing
actual times/ticks, counts, feature availability and original status codes.

The separate `historical_match_pov_snapshots` table references the existing
catalog through `(source, source_match_id)`, using source `replay_clarity`.
It stores replay SHA, actual time, tick, POV team, the three requested enemy
counts, nearest visible enemy distance, own team spread and both feature status
fields. Missing distances/spread remain SQL NULL, never zero. Zero is preserved
when it is an actual supplied value. `visible_enemy_count` counts raw visibility
flags, which may persist after death; `visible_enemy_with_position_count` counts
VISIBLE enemies with verified living positions. Neither field establishes the
total number of living enemies.

CSV `game_time_seconds` is already the actual source frame time from the
validated spatial/visibility export. It is stored as
`actual_game_time_seconds`, without rounding or substituting the nominal grid.
The importer copies the requested feature subset at that same time and tick;
it performs no frame joins, replay processing or feature recomputation. Extra
CSV columns are rejected; GLOBAL coordinates, future labels and last-seen
positions are not imported. Raw clock/visibility guarantees remain those of the
upstream extractor; CSV validation does not independently re-prove them. These
are historical team POV observations, not a confirmed available LIVE feed.

After the catalog parents exist, rebuild the web image to include the new SQL
file. With Compose's PostgreSQL running, apply only when explicitly intended:

```bash
docker compose build web
docker compose run --rm --no-deps \
  --volume "$PWD/tools:/srv/app/tools:ro" \
  web python -m tools.import_pov_features --apply
```

For PostgreSQL reachable from the host, use `python -m tools.import_pov_features
--apply` with the existing five `POSTGRES_*` variables exported. Dry-run is the
default and does not need those settings. Table creation and all inserts share
one transaction. Identical repeated imports skip existing rows; conflicting
values, statuses, SHA or frame sets fail and roll back rather than overwrite.
Other tables and source files are not modified. Errors return exit code 1.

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

The new `historical_match_death_predictions` table references the existing
catalog through `(source, source_match_id)` with source `replay_clarity`.
`game_time_seconds` is stored as NUMERIC from Decimal, without rounding or POV
joins; float64 probabilities retain the exported model values. Every row stores
`prediction_origin=HISTORICAL_OUT_OF_FOLD`. The target is a future outcome for
retrospective evaluation only, never a predictor. This provenance refers to the
already validated OOF export; the importer neither retrains nor independently
re-proves held-out training or LIVE availability.

Table creation and inserts share one transaction. Identical repeats are skipped;
conflicting values or frame sets fail with rollback, without overwriting existing
predictions. Missing catalog parents fail the foreign key. Dry-run checks local
CSV data only, not database parents. Failures return exit code 1. No existing
tables, API or ML components are changed. For Compose, use the existing mounted
tools procedure above and rebuild the image to include the new SQL file first.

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

Importer database tests use a private temporary PostgreSQL cluster on a Unix
socket. Tests that need the cluster skip when `initdb`, `pg_ctl` or `postgres`
is absent from `PATH`.
