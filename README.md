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

### Import a historical SQLite catalog

From the repository root, validate an explicitly selected source:

```bash
python -m tools.import_historical_matches --sqlite-path /absolute/path/to/catalog.sqlite3
```

This is a dry-run: the source is opened read-only, only the 24 `HistoricalMatch`
fields are read, and record count, types, identifiers and timestamps are checked.
PostgreSQL is not contacted and its current schema or existing records are not
checked by dry-run. No source tables are created or changed. Timestamps must
include a timezone; none is inferred.

An applied import uses the same five `POSTGRES_*` connection variables as the
web server and requires its initialized PostgreSQL schema. Rebuild/start the
existing Compose services first so that the image contains the importer support:

```bash
docker compose up --build -d --wait --wait-timeout 120
```

To apply against Compose's PostgreSQL, mount the source directory and the CLI
read-only into a one-off web container, which inherits the existing connection
settings. Replace the source directory and filename with your actual catalog:

```bash
docker compose run --rm --no-deps \
  --volume "$PWD/tools/import_historical_matches.py:/srv/app/tools/import_historical_matches.py:ro" \
  --volume "/absolute/path/to/sqlite-directory:/import:ro" \
  web python -m tools.import_historical_matches \
  --sqlite-path /import/catalog.sqlite3 --apply
```

Omit `--apply` to dry-run that same mounted source. For a PostgreSQL instance
already reachable from the host, the local command also accepts `--apply` after
the five connection variables have been exported. `.env` is read by Compose,
not automatically by the local CLI.

All new records are inserted in one transaction. Existing
`(source, source_match_id)` identities are skipped without overwriting their
values; repeat imports create no duplicates. A conflicting primary key or another
write error rolls back the batch. Connection and commit errors also fail the
command; a retry safely skips any already imported identities. The summary reports
source, inserted and skipped counts; errors return exit code 1. An empty source
does not open a PostgreSQL connection, including with `--apply`. Other tables,
source data and the existing API are unchanged.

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

## Historical professional Dota match dataset

SQLite stores completed professional matches for pre-match research. The
historical ML pipeline uses confirmed match-winner labels and retains provider
tournament, league and series metadata for competition filtering.

Set a local PandaScore token before running an explicit real sync:

```powershell
$env:PANDASCORE_TOKEN="your-token-here"
```

Sync a bounded historical window:

```powershell
python -m app.cli sync-history --provider pandascore --db data/autopilot.db --since 2025-07-08 --until 2026-07-07 --page-size 100 --timeout 30
```

The sync uses the PandaScore past Dota match source and an explicit date
window. `--since` and `--until` are mandatory. If `--max-pages` is supplied,
the sync reads at most that many provider pages. If `--max-pages` is omitted,
pagination continues until the provider returns an empty or short terminal page
inside the explicit date window, with repeated-page detection to avoid endless
loops. Repeating the same sync is idempotent through
`source + source_match_id`, and later richer provider metadata can update an
existing row. The command only reads data from the provider.

Inspect and export the local historical dataset:

```bash
python -m app.cli history-status --db data/autopilot.db
python -m app.cli export-history --db data/autopilot.db --out exports/history.csv
```

History export writes UTF-8 CSV with a stable header, creates the parent
directory, and never includes API tokens. `history-status` is offline and
reports total matches, usable winner records, point-in-time-ready records,
date ranges, stage distribution, unique teams, and unique tournaments.

Point-in-time safety is strict: a match is available to future features only
after its result is known. If a prediction timestamp is January 3 at 12:00 and
a match completed January 3 at 15:00, that match is not available for the 12:00
prediction. Match start time is not result availability time.

Team matching in this pre-roster layer is limited to PandaScore team IDs or a
controlled normalized-name fallback inside the same organization identity. It
does not create permanent aliases such as Tundra -> 1W or HEROIC -> LGD. A
roster-lineage layer connects relevant history through player/roster continuity
instead of organization-name aliases.

## Player and roster history foundation

The roster-history layer stores player identities separately from team
organizations. Player identity is keyed by provider `source + source_player_id`;
team organization identity is keyed by `source + source_team_id`. Display names
and nicknames can change without creating a new identity, and organization names
are not treated as complete competitive roster identity.

Roster snapshots are temporal, provider-observed records. They preserve the
provider context where the roster was seen, optional tournament identity,
`observed_at`, nullable provider validity metadata, player memberships, optional
coach membership when the provider payload actually contains stable coach data,
and provider provenance. Missing player IDs are not converted into name-only
global identities, missing team IDs are not converted into name-only
organizations, and coaches without stable provider IDs are ignored
conservatively instead of becoming global name-based identities.

The player-composition fingerprint is deterministic, order-independent, and
based on stable player IDs only. Organization ID is not part of that player-only
fingerprint, and coach data does not silently alter it. This means the same five
players may appear under different organizations without merging those
organizations or creating permanent transfer aliases. The storage foundation
does not persist lineage truth; the derived lineage layer below computes
continuity from snapshots at query time.

Sync bounded roster history from PandaScore tournament contexts already present
in the historical match table. The provider call uses PandaScore's tournament
roster endpoint, `GET /tournaments/{tournament_id_or_slug}/rosters`:

```powershell
$env:PANDASCORE_TOKEN="your-token-here"
python -m app.cli sync-rosters --provider pandascore --db data/autopilot.db --max-tournaments 25
```

`sync-rosters` is read-only against PandaScore, bounded by
`--max-tournaments`, and derives the most recent tournament IDs from persisted
historical matches. It stores provider-observed or expected tournament rosters.
The sync does not crawl the entire provider universe, place bets, train models,
or call bookmaker APIs.

Inspect the local roster dataset offline:

```powershell
python -m app.cli roster-status --db data/autopilot.db
```

`roster-status` makes no network calls. It reports player and organization
counts, roster snapshot counts, player and coach memberships, temporal-validity
coverage, observed timestamp range, and unique player-roster fingerprints.
`observed_at` is the point-in-time availability boundary: future-observed roster
information is not backfilled into earlier prediction timestamps. Provider
validity is stored only when the provider supplies it; the project does not
invent roster validity from tournament dates. Derived lineage logic can compare
historical roster continuity from these snapshots without adding permanent
aliases such as Tundra -> 1W or HEROIC -> LGD.

## Derived roster lineage / competitive continuity

Competitive lineage is derived from roster snapshots at query time. It does not
persist permanent transfer aliases, merge `TeamOrganization` rows, rewrite
provider IDs, or create a global competitive-team identity. Organization
identity is explanatory metadata; it is not lineage identity.

Continuity evidence uses stable provider player IDs, not player display names.
Exact player-set equality and strong player overlap are the primary evidence.
Stable coach continuity is represented separately by stable provider coach ID
and can support a qualifying three-player overlap, but coach names are ignored
and coach continuity alone is insufficient. The default conservative policy is:

- `EXACT`: same stable player set with at least five core players.
- `STRONG`: at least four shared players and at least 0.8 overlap against the
  smaller roster.
- `COACH_SUPPORTED`: at least three shared players, at least 0.6 overlap against
  the smaller roster, and the same stable coach provider ID.
- `WEAK`: at least three shared players without enough evidence to auto-link.
- `NONE`: insufficient stable player continuity.

These thresholds are project heuristics for the current lineage foundation, not
statistically proven optimal values. The policy is centralized so later
evaluation can change it without rewriting the resolver.

Availability time and competitive chronology are separate. `observed_at < as_of`
controls whether a snapshot may participate in a point-in-time lineage graph,
and a snapshot observed exactly at `as_of` is excluded. Competitive chronology
only orders already-available snapshots. Chronology precedence is:

1. explicit `valid_from`, when present;
2. tournament historical-match context from point-in-time eligible completed
   matches for the same provider tournament, using strict `ended_at < as_of`,
   then the earliest eligible `historical_matches.started_at`, or the latest
   eligible `ended_at` only if no start timestamp is available;
3. `observed_at` fallback.

Tournament match dates may help order already-available historical roster
observations, but they never make a snapshot available before its `observed_at`.
Lineage is directional: accepted edges point from previous snapshot to current
snapshot, and predecessor history follows those edges backwards. Future
competitive descendants are never returned as predecessor history.

Inspect the derived lineage summary offline:

```powershell
python -m app.cli lineage-status --db data/autopilot.db --as-of 2026-07-07T12:00:00Z
```

`lineage-status` makes no network calls and prints point-in-time available
snapshot count, chronology source counts, accepted exact/strong/coach-supported
links, ambiguity count, root snapshots, derived components, organization-crossing
links, and largest predecessor chain size. It does not print fake confidence
percentages and it does not sync or persist lineages.

## Point-in-time historical features

Historical feature generation is a deterministic offline input layer for a
future Historical ML Model v2. It is not model training, calibration, a betting
signal, bookmaker automation, or a live candidate engine.

Feature rows require an explicit `HistoricalPredictionContext`. For historical
training rows, the prediction timestamp is the target match `started_at`, never
`ended_at`, ingestion time, or current wall-clock time. Only completed historical
matches with `ended_at < prediction_timestamp` may contribute. A match completed
exactly at the prediction timestamp is excluded, matches still in progress at
the timestamp are excluded, and the target match is explicitly removed by
`source + source_match_id` even if malformed fixture timing would otherwise make
it look eligible.

Raw team form uses stable provider team IDs, not display names. Unknown or
unusable winner records are excluded from the denominator rather than counted as
losses. Empty history uses neutral cold-start defaults:
`raw_win_rate=0.5`, `recency_weighted_win_rate=0.5`, and
`opponent_adjusted_strength=0.0`, while explicit sample-count features remain in
the row so the future model can distinguish no history from known .500 history.

Roster lineage is used conservatively where point-in-time roster snapshots make
it safe. The bridge follows accepted predecessor snapshots only, uses chronology
windows for those roster organizations, and does not auto-use ambiguous
branches. Organization identity alone is not competitive history: old unrelated
1W matches do not automatically attach to a transferred Tundra roster, and
ancient unrelated LGD matches do not automatically attach to a transferred
HEROIC roster. Because historical match rows currently store organization/team
IDs rather than exact roster snapshot IDs, this bridge is conservative
organization-window attribution; it does not claim perfect match-to-roster
membership.

Recency weights are computed dynamically for each prediction timestamp with:

```text
exp(-age_days / decay_days)
```

where `age_days = prediction_timestamp - historical_match.ended_at`.
The default `decay_days=90.0` is an initial baseline configuration, not proven
optimal truth. No static eternal match weight is persisted, and the policy can be
changed later to evaluate alternatives such as 30, 60, 120, or 180 days.

Opponent-adjusted strength is a basic deterministic v1 strength-of-schedule
adjustment. For one prediction timestamp it builds one point-in-time historical
universe, computes recency-weighted base form for stable team IDs, runs fixed
batch iterations, and applies low-sample shrinkage toward neutral. Team A and
Team B are read from the same point-in-time strength state, so future opponent
results cannot affect an older row. Difference features consistently use
`Team A value - Team B value`; swapping the target orientation swaps A/B groups
and flips the difference signs.

Inspect feature readiness offline:

```powershell
python -m app.cli feature-status --db data/autopilot.db --as-of 2026-07-07T12:00:00Z --decay-days 90
```

`feature-status` makes no network calls. It reports the cutoff timestamp, decay
policy, available historical matches, usable match-result records, stable teams
in the derived strength state, average raw and weighted history mass,
opponent-adjusted strength range, and neutral cold-start policy.

## Tournament competitive stage model

The current product target is EWC 2026 Dota 2. EWC 2026 currently uses a
single-elimination playoff path, but that is not treated as the only supported
Dota tournament format. Historical professional Dota tournaments may use
double-elimination brackets, so the domain keeps upper-bracket and lower-bracket
contexts available for future historical features.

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

`Survival - Grand Final` is a survival-phase final, not the tournament grand
final. The historical feature engine uses stage metadata to represent the
competitive context of each match.

Team organization tags are not treated as permanent competitive roster identity.
For example, future roster-lineage work may relate a Tundra roster to current
1W, or a HEROIC roster to current LGD Gaming, but those are not team aliases in
the current system. Competitive relevance will later follow roster/player
continuity instead of organization-name substitution.

## Historical ML v2

Historical ML v2 predicts professional Dota `P(Team A wins)` from
point-in-time historical feature rows.

Training rows are built by the existing historical feature engine. For a target
match, the prediction timestamp is the match `started_at`. Only historical
matches completed strictly before that timestamp (`ended_at < started_at`) may
contribute. Roster observations also remain point-in-time safe with
`observed_at < prediction_timestamp`; future roster snapshots are represented
as missing rather than backfilled.

The default Historical ML v2 EWC 2026 baseline target scope is
`ewc_2026_baseline`. It starts at `2025-07-08T00:00:00Z` inclusive and allows
main-event target rows from these competition families:

* The International
* Esports World Cup / EWC
* DreamLeague
* BLAST
* ESL
* PGL
* FISSURE Playground
* BetBoom Dacha

Qualifiers are excluded. Competition family classification is based on
normalized provider tournament, league, and series metadata; season, year, and
edition variations do not need exact full-string equality. `FISSURE Playground`
is allowed, but `FISSURE Universe` and generic FISSURE tournaments are not
automatically allowed. BetBoom Dacha requires both BetBoom and Dacha identity;
generic BetBoom events are not automatically allowed.

Historical SQLite storage remains broad. The raw `historical_matches` table may
contain other professional Dota matches, and those records are not deleted or
rewritten merely because the default model scope is curated. For the default
EWC 2026 baseline, target rows and match-derived feature history use the same
`ewc_2026_baseline` competition policy. Only allowed main-event competition
families from the inclusive scope start may contribute to form, recent win
rate, recency-weighted form, opponent-adjusted strength, roster
matches-together, player match aggregates, and other match-derived values.
Qualifiers do not contribute. `FISSURE Universe`, generic FISSURE events, and
lower-level or unrelated tournaments outside the curated top-level competition
scope do not improve modeled top-level form. `FISSURE Playground` may
contribute when the other point-in-time requirements pass. The strict
feature-history rule still applies after competition eligibility:
`ended_at < prediction_timestamp`.

Roster observations remain a separate point-in-time input governed by
`observed_at < prediction_timestamp`. A roster snapshot is not discarded merely
because it is not itself a match result, but any roster or player aggregate
derived from historical match results uses only the same scoped match-history
universe. Broad raw historical rows remain available in SQLite for future
experimental scopes.

The numeric schema is explicit and deterministic. Metadata such as source IDs,
team names, player names, tournament names, winner fields, and labels are not
model inputs. Competitive stage is represented as one-hot features:
`stage_group`, `stage_crossover`, `stage_upper_bracket`,
`stage_lower_bracket`, `stage_single_elimination`, `stage_grand_final`,
`stage_placement`, and `stage_unknown`; exactly one is active for a row.

Roster features are conservative. Missing rosters use explicit zero/neutral
values. Accepted continuity reuses derived roster lineage and exposes exact,
strong, and coach-supported flags. Ambiguous predecessor branches are not
auto-selected. `roster_matches_together` counts only safely attributable
lineage-window history, so old unrelated organization history does not inflate
transferred roster form.

Player aggregate features use stable provider player IDs, not names. Historical
player participation is attributed only when current point-in-time roster
history safely links the player to a roster snapshot window. Sparse coverage is
expected; no safely attributable player history gives zero sample counts and
neutral raw win-rate values.

The first baseline model is an sklearn `Pipeline`:

```text
StandardScaler -> LogisticRegression
```

Rows are split chronologically instead of randomly. The default baseline policy
is 70% train, 15% validation, and 15% test, with equal prediction timestamp
groups kept together where possible. Preprocessing and the logistic model are
fit only on the train partition; validation and test are never used to fit.
Metrics reported for train, validation, and test are Brier score, log loss,
accuracy, row count, positive label rate, and average predicted probability.

The default artifact path is `data/models/historical_match_win.joblib`.

The artifact stores the fitted pipeline, model type, feature schema version,
ordered feature names, training timestamp, recency decay policy, temporal split
policy, minimum-row policy, competition scope metadata, feature-history scope
semantics, row counts, and recorded metrics. Loading is strict: schema version,
ordered feature names, competition scope metadata, and feature-history scope
semantics must match the current code. Artifacts trained under older broad
feature-history semantics are not compatible with the corrected default
baseline.

Patch-aware Historical ML features remain a future data-source/enrichment task
because the currently confirmed PandaScore historical match payload represented
by this integration does not expose a trusted patch/version field. The current
pipeline does not infer Dota patches from match dates and does not hardcode a
patch calendar.

PowerShell workflow:

```powershell
python -m app.cli sync-history --provider pandascore --db data/autopilot.db --since 2025-07-08 --until 2026-07-07 --page-size 100 --timeout 30
python -m app.cli sync-rosters --provider pandascore --db data/autopilot.db
python -m app.cli historical-ml-status --db data/autopilot.db
python -m app.cli train-historical-ml --db data/autopilot.db --decay-days 90
python -m app.cli evaluate-historical-ml --db data/autopilot.db
```

`train-historical-ml` does not sync or download data. If the database has no
historical matches, or fewer than the configured minimum usable rows, it fails
cleanly without writing a model artifact. `historical-ml-status`,
`train-historical-ml`, and `evaluate-historical-ml` print the active
match-history universe so it is visible that the default baseline uses the
same curated scope for targets and match-derived features.

### Pre-match CatBoost diagnostics

The pre-match Historical ML target is a series-level target:

```text
P(Team A wins the series | information available before the series)
```

Future drafts are not valid inputs for this mode. Completed historical game
drafts inside the target series are also excluded because they would be future
leakage at pre-series prediction time. The existing logistic regression model
remains the baseline/comparator and still uses
`data/models/historical_match_win.joblib`.

`diagnose-historical-ml` is a read-only comparison command. It builds the
current temporal historical dataset, keeps the current grouped chronological
split, evaluates `CONSTANT_0_5`, `TRAIN_LABEL_PRIOR`, the current logistic
pipeline in memory, and a small deterministic CatBoost candidate matrix. It
does not overwrite the logistic artifact and does not save a production
CatBoost artifact by default.

```powershell
python -m app.cli diagnose-historical-ml --db data/autopilot.db
```

The CatBoost candidate uses the existing numeric Historical ML schema directly;
it is not wrapped in `StandardScaler`, does not treat IDs or timestamps as new
numeric model features, and is configured with `loss_function=Logloss`,
`random_seed=42`, `verbose=False`, `allow_writing_files=False`,
`learning_rate=0.03`, and bounded iterations with validation early stopping.
The controlled matrix evaluates decay days `30, 60, 90, 120, 180` with
`depth in {4, 6}` and `l2_leaf_reg in {3, 10}`. Candidate ranking uses
validation Brier first, validation log loss second, validation accuracy third,
then deterministic numeric tie breakers. Test metrics are report-only.

The diagnostic output includes train/validation/test Brier, log loss, accuracy,
positive label rate, and average predicted probability. It also reports test
probability buckets, chronological test buckets, sufficiently sized test
competition/stage groups when available, top standardized feature drift, and
CatBoost feature importance for the validation-selected candidate.

### Historical draft data and post-draft model

Hero draft information is modeled as a separate target:

```text
P(Team A wins the current map | completed draft and pre-map context)
```

This is a POST_DRAFT map/game model, not the pre-match series model. The target
draft is a valid input only for this mode. The target winner is never a feature,
future game drafts cannot contribute, and prior hero history uses strict
`ended_at < target.started_at` completion semantics. A historical game that
ended exactly at the target start timestamp is excluded.

The current PandaScore historical match mapping in this repository preserves
match-level fixture fields, teams, winner, tournament/league/series metadata,
stage, and best-of, but it does not expose complete stable per-game draft
actions. Draft sync therefore uses a separate OpenDota read-only adapter. The
adapter maps the structured OpenDota match payload fields used by this project:
`match_id`, `start_time`, `duration`, `radiant_win`, radiant/dire team IDs and
names, `series_id`, `series_type`, `leagueid`, `league_name`, optional `patch`,
and ordered `picks_bans` entries with `is_pick`, `hero_id`, `team`, and
`order`/`ord`. No HTML scraping, Selenium, Playwright, or browser automation is
used.

PandaScore and OpenDota identities remain separate namespaces. OpenDota team
IDs are source-local IDs; the code does not assume they equal PandaScore team
IDs and does not create permanent team aliases from normalized names. Any future
cross-provider linkage must be explicit and evidence-based. The current draft
status reports source-link coverage rather than guessing.

Sync a bounded draft window explicitly:

```powershell
python -m app.cli sync-drafts --provider opendota --db data/autopilot.db --since 2025-07-08 --until 2026-07-07 --max-pages 3
```

Inspect local draft coverage without network calls:

```powershell
python -m app.cli draft-history-status --db data/autopilot.db
python -m app.cli draft-ml-status --db data/autopilot.db
```

Historical draft/source status:

- OpenDota's initial HTTP 403 was fixed by sending the project User-Agent
  `dota-betting-autopilot/1.0`.
- Free OpenDota still remains limited by rate/rate-limit concerns for the
  intended historical backfill scale.
Post-draft features represent hero IDs as categorical values in the provider
namespace, for example `opendota:hero:100`; hero ID `100` is not treated as
numerically larger than hero ID `10`. Team A and Team B pick slots preserve
provider draft order and require exactly five picks per side for a complete
target. Ban slots are categorical and filled when trusted provider bans are
present, with explicit missing sentinels otherwise. Team A side and trusted
patch are categorical; patch is not inferred from date.

Numeric post-draft context includes game number, best-of, series score before
game when available, point-in-time hero prior form, same-team hero-pair synergy,
cross-team hero matchup history from Team A perspective, sample coverage,
unseen hero/pair counts, and source-local team hero familiarity when team IDs
make that safe. Missing familiarity is distinct from poor familiarity.

The post-draft artifact is separate from the pre-match artifact:

```text
data/models/historical_draft_map_win_catboost.joblib
```

Artifact metadata validates model kind, prediction mode, feature schema,
provider, hero namespace, competition scope, cutoff semantics, patch semantics,
categorical feature list, temporal split metadata, and metrics. It is not loaded
through the pre-match historical predictor.

```powershell
python -m app.cli train-draft-ml --db data/autopilot.db
python -m app.cli evaluate-draft-ml --db data/autopilot.db
```

`train-draft-ml` trains only the POST_DRAFT map model and never overwrites the
pre-match logistic model. If there are too few complete draft rows, it exits
cleanly with a readiness message instead of creating an artifact.
