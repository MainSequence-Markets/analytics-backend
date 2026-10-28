# Analytics API Maintenance Guide

## Purpose

`api/app` is the FastAPI backend for Markets Analytics. It owns these route families:

| Domain | Prefix |
| --- | --- |
| Portfolio Analytics | `/workspace/portfolio-analytics` |
| Fixed Income Analytics | `/workspace/fixed-income-analytics` |
| Single Security | `/workspace/single-security` |
| Index Studio | `/workspace/index-studio` |

It exposes no weekly extraction, source-document status, portfolio build-status, or Data Operations
routes.

## Package Layout

```text
api/app/
├── main.py
├── dependencies.py
├── contracts/
├── routers/
├── services/
└── transport/

src/marketsanalytics/
├── curve_analytics/
├── fixed_income/
├── local_ms_markets/
├── platform/
├── settings.py
└── valuation_quotes.py
```

The API owns its contracts and Command Center response serialization. It imports no package from
the fund-extraction project, and nothing from Valmer (see [Valmer Data API](#valmer-data-api)).
The `local_ms_markets` package is a temporary upstream-preview boundary and is not a
compatibility facade.

## Markets API Boundary

Markets Analytics is a pure consumer of Markets. Under ms-markets ADR 0047 it reaches Markets
registries and portfolio time series through the Markets API, not through MetaTables grants on
`mainsequence.markets`:

- `create_app()` is the composition root: `use_markets_api()`
  (`src/marketsanalytics/platform/markets_api.py`) selects ms-markets' remote row backend with a
  `LazyRemoteBackend`, so every `msm.api` row call (`Portfolio.filter`, `Index.upsert`,
  `PricingMarketDataSet.filter` ...) runs on the Markets API. The API is found on the first row
  call, as the process's own identity (deployed, the release's workload User).
- Portfolio values and latest weights come from `MarketsClient.portfolio_values` and
  `portfolio_weights` (`GET /api/v1/portfolio/values/` and `/weights/`), which read each
  portfolio from the table the Markets portfolio dataset catalog records for it, so portfolios a
  provider keeps in its own namespace read like Markets-owned ones. A `value_row_limit` above
  the values frame's 5,000-row page is read in `offset` pages by `MarketsClient` and returned as
  one frame. Rows are ordered by (`time_index`, `portfolio_identifier`) and the merged batches
  are cut to the limit in that order, so a request that reaches its limit keeps the earliest
  rows across all portfolios.
- Asset names and tickers come from each asset's latest snapshot through
  `AssetSnapshots.latest(asset_identifiers=...)`, one call batched by 500 on the Markets side.
- Index Studio's formula activate, retire and preview call the Markets index formula routes; the
  preview's epoch-millisecond times are returned as ISO times.
- Row calls are set based: uid batches of at most 500, filter pages of 500, portfolio frame
  requests of 100 portfolios. No code loops one Markets call per row.

| Route family | Markets access |
| --- | --- |
| Portfolio groups search, selected groups, selected portfolios | Markets API only |
| Portfolio values, rolling leaders, correlation, overview, performance and relative sections | Markets API only, at any `value_row_limit` |
| Latest weights, holdings and token-exposure sections, weights by token | Markets API only, with or without `include_asset_detail` |
| Market-data sets, curve search | Markets API only (`msm_pricing.api` composites) |
| Portfolio curve links | Markets API only |
| Index Studio (12 routes) | Markets API; the observable picker also reads column metadata from MetaTables |
| Holders by assets | Core runtime |
| Quality counts, maturity buckets, missing maturity rows; exposure, maturity and diagnostics sections | Pricing runtime, row calls on it |
| Curve scenarios (run, prepare, line and portfolio impacts, 14 scenario frames) | Pricing runtime, row calls on it |
| Single Security (2 routes) | Pricing runtime, row calls on it |
| Fixed Income Analytics: bonds, comparison, M-Bond spreads, Mexico-US spread, daily movers (8 routes) | Valmer data API; Markets API for portfolio scopes and reference-rate Indexes |
| Fixed Income Analytics: CETE and TIIE relative value (2 routes) | Valmer data API; pricing runtime, row calls on it, for the curve |

### Runtime

`GET /health` is lightweight. The routes that still need Markets tables use the shared process
runtime in `src/marketsanalytics/platform/runtime.py`. Its core markets/portfolio stage and
pricing/curve stage attach once per process, only when such a route (or the status route) asks
for them, and expose progress through `GET /workspace/portfolio-analytics/runtime/status`.
Routes on the pricing runtime run their `msm.api` row calls on it inside `runtime_row_calls()`,
so their read path is the one they had before ADR 0047.

They remain on the runtime because the Markets API has nothing for what they read yet:

- portfolios holding given assets, with their groups (reverse lookup, catalog-aware):
  `api/app/services/portfolio_analytics/holdings.py`, which still reads the core
  `PortfolioWeightsStorage` only;
- a valuation context for curve scenarios, Single Security and the CETE and TIIE screens
  (curves, building details, bindings, curve observations and fixings read by storage table):
  `src/marketsanalytics/local_ms_markets/curve_data.py`.

`tests/test_markets_api_boundary.py` pins the list of modules that still compile SQL on Markets
tables; a new one fails the suite.

### Valmer Data API

Valmer data comes only from the Valmer data API (valmer-connectors ADR 0010), a FastAPI release
of the `valmer-connectors` repository. `src/marketsanalytics/platform/valmer_api.py` finds it the
way `msm.client` finds the Markets API: the FastAPI release `valmer_data_api` of that repository
in the caller's Environment, which the workload User sees through `reader` on its branch, then
`ResourceRelease.resolve_runtime_access()` for its URL and a short-lived token.
`VALMER_DATA_API_URL` (and `VALMER_DATA_API_TOKEN`), `VALMER_DATA_API_RELEASE_UID`,
`VALMER_DATA_API_RELEASE_NAME` and `VALMER_DATA_API_REPOSITORY_NAME` override the lookup. The
client reads every page of a paged route and batches identifiers by 500.

- The fixed-income routes read valuation dates, filters, bond search, instrument history, bond
  snapshots and histories, the comparison universe, vector snapshots and asset details from it;
  the analytics (regressions, spreads, relative value, movers) stay here.
- Maturity inputs and valuation quotes read `vector/latest` and `assets/maturity`
  (`src/marketsanalytics/valuation_quotes.py`); the API falls back to a bounded history read when
  its latest-observation read fails.
- Reference rates for the Mexico-US spread are daily Index values, read through the Markets API's
  Index dataset routes, and curves through the pricing market-data set bindings, so neither names
  a Valmer table. Curve rebuilding resolves F-TIIE and SOFR from
  `src/marketsanalytics/local_ms_markets/overnight_indexes.py`, a market convention ms-markets
  should own.

No module imports `valmer_connectors`; `tests/test_markets_api_boundary.py` fails if one does. The
suite answers the Valmer data API from the `valmer_data_api` fixture in `tests/conftest.py` and
never reaches a deployed one.

The Command Center connection contract is available at
`/.well-known/command-center/connection-contract`.

## Authentication

`api/app/main.py` builds the application in `create_app()`, which installs the Main Sequence
request identity once with `mainsequence.server.fastapi.install_request_identity(app)`. The
FastAPI release serves the module's `app` (resource path `api/app/main.py`). The platform
launcher refuses to start an app without the integration: the new revision fails with
"Application request identity is not installed" while the previous one keeps serving.

Every route requires an authenticated caller, including `/`, `/health`, `/openapi.json`, `/docs`
and the Command Center connection contract. The release declares no public ingress, so the
integration declares an empty `public_ingress`, matching the deployment's
`FASTAPI_PUBLIC_INGRESS`. Platform readiness uses the launcher's own `/ms-health-deployment`,
which is answered outside the application.

- Deployed, the integration verifies the platform-signed caller assertion against the trust
  configuration that Django projects into the pod. Identity headers such as `X-User-UID` never
  replace it. A missing or invalid assertion gets 401; unavailable caller keys give 503. The
  assertion also states whether the caller is an admin of the Organization; an assertion without
  that flag is invalid, and since SDK 9.0.27 so is one that lists Team UIDs (Team membership is
  asked on demand with `in_teams()`). A requester-bound call, made by another application for a
  person, also names that person with the person's own admin flag.
- Run locally without hosted deployment markers, it validates the request's own
  `Authorization: Bearer` token against `$MAINSEQUENCE_ENDPOINT/api/v1/users/me/`: 401 without a
  valid token, 503 when that backend cannot answer.

No route needs the caller's identity today. The API applies no per-user authorization, and its
reads and writes use the process's own SDK session (see [Access](#access)). A handler that needs
the caller calls `mainsequence.client.User.get_logged_user()`, which carries the caller's
`is_organization_admin` when hosted and answers `in_teams()`. For a requester-bound call
`User.get_requester()` returns the person, while `get_logged_user()` stays the calling
application. New code does not read `request.state.user` or identity headers, and never treats
the process's account (`User.get_authenticated_user_details()`) as the caller.

## Local Run

```bash
.venv/bin/python -m uvicorn api.app.main:app \
  --host 127.0.0.1 --port 2030 --reload --reload-dir api --reload-dir src
```

The process needs `MAINSEQUENCE_ENDPOINT`, and every request needs the caller's token for that
backend, for example from a signed-in CLI session:

```bash
curl -H "Authorization: Bearer $(.venv/bin/mainsequence auth token)" http://127.0.0.1:2030/health
```

Locally the process finds the Markets API of the signed-in Environment as the developer, who
needs to see the `MainSequenceMarkets` release. `MARKETS_API_URL` (with `MARKETS_API_TOKEN`, or
the developer's session when unset) points it at another Markets API, for example one run
locally.

## Verification

```bash
.venv/bin/ruff check --select F,I api src/marketsanalytics tests
.venv/bin/pytest -q
```

The OpenAPI document must include the four analytics route families and must not include
`/workspace/data-operations`.

`tests/test_markets_api_boundary.py` covers the Markets API boundary offline: a fake Markets API
decodes every row call as the Markets rows route does. `tests/conftest.py` replaces the
process's Markets backend for every test, so no test reaches a Markets API.

`tests/test_request_identity.py` covers the request identity declaration, caller resolution and
rejection, offline. Its last test runs the launcher's own `require_request_identity` check and is
skipped unless PodDeploymentOrchestrator is importable:

```bash
PYTHONPATH=<PodDeploymentOrchestrator checkout>/src .venv/bin/pytest -q tests/test_request_identity.py
```

## Deployment

`.mainsequence/workflows/markets-analytics-api.yaml` is the repository's only workflow file. It
uses workflow API 3.0.0 and declares the API as `kind: fastapi` with
`source_path: api/app/main.py`, `automatic_deployment: true` and the Command Center site origins
in `cors_allowed_origins`. The file carries no UIDs: the backend resolves the source path at the
pushed commit. A plain `git push` publishes: every push to the branch redeploys the release. Keep
any future API, agent or scheduled Job in this same file, and validate an edited file against the
branch workflow template (`POST /api/v1/code-repository-branches/{uid}/validate-workflow/`)
before committing it.

The declaration owns the release, which is identified by the branch, this file's path and the key
`markets-analytics-api`. Removing the declaration, or renaming the file or the key, deletes the
release on the next push; a renamed declaration creates a new release with a new UID, URL and
workload User, which every Command Center connection to this API and every grant to that User
would have to follow. The declaration was converted in place from the legacy 2.1.0
`resource_release` shape (`release_kind: fastapi` with a pinned `resource_uid`). The backend
resolves both shapes through the same binding and keeps the bound release while its resource path
equals `source_path`; changing `source_path` under this key fails with
`workflow_target_identity_conflict`, so a different module needs a new key.

### Access

The API reads and writes as its own workload User. It does not act for its requester (the
declaration sets no `acts_for_requester`), so the Markets API sees the workload User, not the
person in the browser.

- `access.branches` gives the workload User `policy: reader` on three branches of its
  Environment: `MainSequenceMarkets`, which lets it find and call the Markets API (ms-markets ADR
  0047; the Markets client guide declares the same entry) and whose deployment migrates the
  Markets tables the runtime routes read; `MetaTables`, to discover the MetaTables API those
  routes read through; and `valmer-connectors`, which lets it find the Valmer data API. A push
  that adds or raises a grant on another repository's branch must resolve to a person who manages
  the release and holds `reader` on that branch: a member whose GitHub account an Organization
  admin linked. Otherwise the release fails with `declared_access_not_granted` and keeps its
  previous version and grants.
- Markets registry writes go through the Markets API, and the `MainSequenceMarkets` grant above
  is all they need. This API writes only from Index Studio: custom index identities through
  `Index.upsert`, formula save through `FormulaIndex.upsert`, and formula activate and retire.
  Every other route only reads.
- Table access is granted in MetaTables, not in the workflow file, and is now needed only by the
  routes still on the runtime (see [Markets API Boundary](#markets-api-boundary)): the workload
  User needs Reader (`data_viewer`) on `mainsequence.markets` (assets and snapshots, portfolios,
  groups and weights for the holders lookup, pricing registries) and on the Valmer curve and
  fixing tables the pricing market-data set bindings name. It needs no grant on any other Valmer
  table: the Valmer data API reads the vector and asset details as its own workload, and the
  Markets API reads the daily Index values. It needs no Writer on any Markets table: Index
  Studio no longer writes the Index formula tables directly, and it needs no Reader on provider
  portfolio tables: the Markets API reads catalogued portfolios as the Markets workload.
- A re-created release has a new workload User, which needs the same grants again.

When Markets serves the reads listed under [Runtime](#runtime), the runtime, the MetaTables
grants and the `MetaTables` branch access go away; `reader` on `MainSequenceMarkets` and on
`valmer-connectors` (the Valmer data API) remain.

### Prerequisites

Push only after:

- the Environment's MetaTables API runs 0.1.57 or later. MetaTables releases its API and clients
  together, and this API uses the 0.1.57 client that ms-markets 3.0 requires. That client ignores
  unknown `/runtime-context/` fields, so the 0.1.20 client's failure against older APIs
  ([MetaTables #33](https://github.com/mainsequence-projects/MetaTables/issues/33)) does not
  apply;
- the Markets deployment runs ms-markets 3.0.2 with its migration applied through revision
  `0022`: the Markets API then serves the remote row routes (`/api/v1/rows/`, including
  `AssetSnapshots.latest`), the portfolio dataset catalog and the multi-portfolio values (with
  `offset` paging) and weights frames this API calls, and the runtime routes find the `0021`
  and `0022` tables and columns that 3.0 reads. A 3.0 development build of the Markets API
  that predates `AssetSnapshots.latest` and the values `offset` answers the first with 404 and
  ignores the second, which would repeat the first page of a values request above 5,000 rows;
- the Valmer deployment serves the Valmer data API (`valmer-data-api`, valmer-connectors ADR
  0010) with its migration applied through revision `0003`. Without it the fixed-income routes,
  the maturity inputs and the valuation quotes fail.

### No migration Job

The workflow has no migration Job and no `execution` graph because the repository owns no
migration provider. Every table the API reads or writes belongs to ms-markets
(`msm_migrations:migration`) or Valmer (`valmer_connectors.migrations:migration`), and only the
migration Jobs in their own deployment workflows migrate those schemas; this API never creates
them. Do not apply either provider from this repository, run `metatables migrations upgrade` or
`downgrade` against a hosted runtime, or migrate at application startup. If the repository ever
adds managed tables, give them a migration provider of its own and add a migration Job to this
workflow that the API deploy waits on.
