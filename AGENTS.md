# AGENTS.md

## Repository-Specific Instructions

Markets Analytics is the FastAPI backend for Portfolio Analytics, Fixed Income Analytics, Single
Security and Index Studio. Weekly fund extraction and update-state APIs belong to the separate
`mexicofundcompetition` project. Start with [README.md](README.md) and the
[Analytics API Maintenance Guide](docs/api/analytics_api.md).

- `api/app` holds the routes, contracts, services and transport. Reusable analytics live in
  `src/marketsanalytics`.
- `create_app()` in `api/app/main.py` installs the SDK request identity
  (`install_request_identity`) exactly once; the platform launcher refuses to serve the app
  without it. Every route requires an authenticated caller and the release declares no public
  ingress. A handler that needs the caller uses `User.get_logged_user()`; never read identity
  headers or treat the process's SDK session as the caller. See
  [Authentication](docs/api/analytics_api.md#authentication).
- Markets is reached through the Markets API (ms-markets ADR 0047): `create_app()` selects the
  remote row backend (`src/marketsanalytics/platform/markets_api.py`), so `msm.api` row calls run
  on the Markets API, and portfolio frames and Index formula lifecycle and preview use
  `markets_client()`. Use set-based row calls (`filter` with `__in` batches, `filter_all`), never
  one call per row, and never import a Markets table class to build a statement: only the
  modules `tests/test_markets_api_boundary.py` lists still read Markets tables, each waiting for a
  Markets capability ([Markets API Boundary](docs/api/analytics_api.md#markets-api-boundary)).
  Routes still on the runtime run their row calls inside `runtime_row_calls()`.
- Governed reads that remain on the runtime compile through ms-markets with `data_source_uid`
  left as `None`, so the DataSource and SQL dialect come from the MetaTables API runtime. Do not
  configure an explicit DataSource.
- Valmer data comes only from the Valmer data API (valmer-connectors ADR 0010):
  `src/marketsanalytics/platform/valmer_api.py` finds the FastAPI release `valmer_data_api` of the
  `valmer-connectors` repository (`reader` on its branch) and returns frames;
  `VALMER_DATA_API_URL` (and `VALMER_DATA_API_TOKEN`) select another one. Never install or import
  `valmer_connectors`, or read Valmer's vector or asset details in SQL; the boundary test fails if
  a module imports it. Valmer's curves, fixings and daily Index values are read through Markets
  (the pricing market-data set bindings and the Markets API's Index dataset routes).
- `.mainsequence/workflows/markets-analytics-api.yaml` is the only workflow file; keep every API,
  agent and scheduled Job in it. It uses workflow API 3.0.0 (`kind: fastapi`,
  `source_path: api/app/main.py`). A plain `git push` publishes. Do not rename the file or the
  `markets-analytics-api` key, or change its `source_path`: the next push would delete the
  release and create one with a new UID, URL and workload User (or refuse the changed path). The
  repository owns no migration provider, so the workflow has no migration Job: the ms-markets and
  Valmer deployments migrate the tables the API reads. Never apply their providers from here or
  migrate a hosted runtime by hand.
- The API calls the Markets API and the Environment's hosted MetaTables API, locally too, as
  the process's own identity: deployed, the release's workload User. The `reader` policy on the
  `MainSequenceMarkets` branch is what lets it find the Markets API and write through it (Index
  Studio). The routes still on the runtime need Reader on the `mainsequence.markets` namespace and
  on the Valmer curve and fixing tables the pricing bindings name, and no grant on any other Valmer
  table; grants are made in MetaTables, never in the workflow file. That API must run 0.1.57 or
  later, the client's release. See
  [Deployment](docs/api/analytics_api.md#deployment).
- The test suite runs offline: it stubs MetaTables execution, the Markets API and caller
  authentication and never calls the platform.
- Verify with `.venv/bin/ruff check --select F,I api src/marketsanalytics tests` and
  `.venv/bin/pytest -q`.

Main Sequence SDK guidance: `.agents/skills/mainsequence/`; MetaTables client guidance:
`.agents/skills/metatables/`.
