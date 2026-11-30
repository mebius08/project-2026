# Practices L2-L6 in the main project

The project repository is [mebius08/project-2026](https://github.com/mebius08/project-2026),
default branch `university`. A normal clone therefore includes `app.py` and
`.github/workflows/ci.yml`; the older `master` branch is preserved. The name
follows L3 Task 9 and L4 Task 9, which explicitly
call the project repository `project-2026`. The existing local folder can remain
`dota-betting-autopilot`; `origin` points to the renamed GitHub repository.
Classroom examples are adapted to Dota match analytics. FastAPI
is explicitly permitted in L4/L5; a second Flask application is not required.

## Project and practice submissions are separate

| Work | Repository used for submission |
|---|---|
| Dota project / Project CI (Task 9) | `mebius08/project-2026`, branch `university` |
| Individual L5/L6 practice Tasks 1-8 | The assigned Classroom repository; the existing one is [ci-tests-2026-w-mebius08](https://github.com/CS-intro-with-Python/ci-tests-2026-w-mebius08), branch `main` |
| JSON/Docker practice | A separate repository issued by the `docker-json-2026-th` Classroom assignment; it is not created by renaming this project |

The project adaptations below do not replace the literal practice hand-ins.
In particular, `hello.yml`, `python.yml`, `ci.yml`, `hello.py` and the books HTTP
tests belong in the CI practice repository for its Tasks 4-8, even though the
Dota project has its own equivalent CI and HTTP tests. Check the assigned
repository, branch and revision when reconciling course results. A green run in
this project alone does not establish that an individual laboratory was handed in
or that an assessment snapshot has been updated.

## What corresponds to the practice tasks

| Practice | Implementation in this project | Check |
|---|---|---|
| L2: server and routes | Root `app.py` starts `app.api:create_app`; the existing `/api/matches` and match-detail routes provide multiple routes | `python app.py --port 5001` |
| L2: parameters, safe rendering and validation | `/archive?team=Spirit&limit=20`; Jinja escapes query/stored text; invalid limits return 422, unknown match identity returns 404 | `tests/test_course_web.py`, `tests/test_postgres_api.py` |
| L3: JSON and list/detail responses | `/api/matches` and `/api/matches/{source}/{source_match_id}` return JSON from actual storage | `python tools/check_api.py --base-url http://127.0.0.1:5001` |
| L3: persistent source | The PostgreSQL repository supplies match records | Existing API/repository tests |
| L3: image and project description | `Dockerfile`, `.dockerignore`, pinned `requirements-web.txt`, README About | Python 3.14 slim; container port 5001 |
| L3: image publication | Existing gated GHCR workflow publishes the project image after successful tests/build/HTTP checks | README GHCR section; publication occurs after push |
| L4: templates and variables | `/` uses `templates/index.html`; `/archive` uses `templates/archive.html` with project name, description and search variables | HTML responses and escaping tests |
| L4: template loop | `/archive` renders the existing match list with `{% for %}`, including an explicit empty state and unknown fields | `tests/test_course_web.py` |
| L4: Bootstrap/static assets | Bootstrap 5.3.8 CDN, then local `app/static/css/style.css`; `app/static/img/cat.svg` is the local pet image | CSS/SVG return HTTP 200 |
| L4: development bind mount | README Run for development mounts `app/` and `app.py` and enables reload | Refresh assets/templates; Python reloads automatically |
| L4: project route plan | README User features and routes lists implemented read-only GET routes; imports remain CLI operations | No new write API is introduced |
| L5: Ruff | `ruff check .`, plus import-order and specific-exception checks on course files | Commands below; GitHub Actions |
| L5: text tests | `text_utils.format_text` and `tests/test_text_utils.py`: short/long/trimmed/invalid input | 20 parameterized cases |
| L5: price test/bug | `prices.apply_discount` and the existing classroom `tests/test_prices.py`, copied unchanged | 200 at 10% gives 180; 0% keeps 200 |
| L5: stats | Classroom `stats.py` uses specific file/JSON/encoding exceptions; average/report behavior is preserved | `tests/test_stats.py` |
| L6 Project CI: unit tests | Existing client/input validation, error handling, text and price unit tests | `tests/test_check_api.py`, `tests/test_text_utils.py`, `tests/test_prices.py` |
| L6 Project CI: real HTTP tests | HTTPX requests check the JSON list, unknown-match 404s for detail and both histories, invalid-input 422, and HTML/static availability | `tests/test_app.py`, enabled by `DOTA_TEST_BASE_URL` |
| L6 Project CI: workflow | One `.github/workflows/ci.yml`: Ruff, Compose with isolated PostgreSQL, bounded readiness check, pytest, cleanup | PRs test only; successful `university` pushes may publish through the existing GHCR job |

The L5 sources were found in the already existing local repository
`../ci-tests-2026-w-mebius08/`. The supplied `stats.py` and `prices.py` were
already corrected there. Their working versions and both existing test files
are included here; no failing starter test was rewritten or deliberately broken.
These small course utilities are separate from the research/ML implementation.

The L2 Task 5 slide is empty. The original L5 slides postponed Tasks 4-9 until
the next lecture. The newer L5-6 lecture and “Tasks 4-9 (for L6)” practices now
define Project CI (page 9). Both practice copies have the same project requirements;
their Classroom invitation links differ. The project implements the Project CI
section using Dota routes and one existing workflow, without extra Hello-world
workflows or a books service.
The existing main repository was renamed; no additional Classroom enrollment,
repository clone or account registration was performed. Repository naming is
separate from automatic Classroom grading/submission registration.

## Run and verify locally

For a direct start, configure the PostgreSQL connection as described in
[Quick Start](../README.md#quick-start). Use the existing `../venv/bin/python`
or `.venv/bin/python` after installing `requirements-web-dev.txt`.

```bash
../venv/bin/python app.py --reload
# Open http://127.0.0.1:5001/ and http://127.0.0.1:5001/archive
```

```bash
../venv/bin/python -m ruff check .
../venv/bin/python -m ruff check --select I,BLE001 app.py stats.py text_utils.py prices.py \
  tests/test_stats.py tests/test_text_utils.py tests/test_prices.py tests/test_course_web.py
../venv/bin/python -m pytest -q tests/test_check_api.py \
  tests/test_postgres_api.py tests/test_course_web.py tests/test_text_utils.py \
  tests/test_prices.py tests/test_stats.py tests/test_app.py
git diff --check
```

The unit tests use repository fixtures and mocked PostgreSQL connections.
The live HTTP tests skip unless `DOTA_TEST_BASE_URL` is set.

## L6: test the running Docker application

CI installs `requirements-web-dev.txt` for the server, Ruff, pytest and HTTPX.
The full replay and research environment is defined in `pyproject.toml`.

```bash
(
  export COMPOSE_PROJECT_NAME=dota-analytics-http-test
  export POSTGRES_PASSWORD=local-test-only DOTA_ANALYTICS_WEB_PORT=18000
  trap 'docker compose --env-file /dev/null down' EXIT
  docker compose --env-file /dev/null up --build -d --wait --wait-timeout 120 &&
    ../venv/bin/python tools/check_api.py --base-url http://127.0.0.1:18000 &&
    DOTA_TEST_BASE_URL=http://127.0.0.1:18000 \
      ../venv/bin/python -m pytest tests/test_app.py -v
)
```

The test project has its own PostgreSQL volume. HTTP checks send read-only
requests and accept an empty match list. CI uses the same setup on port 18000,
prints Compose logs on failure and stops the services at the end of the job.
