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
├── local_valmer/
├── platform/
└── settings.py
```

The API owns its contracts and Command Center response serialization. It imports no package from
the fund-extraction project. The `local_ms_markets` and `local_valmer` packages are temporary
upstream-preview boundaries and are not compatibility facades.

## Runtime

`GET /health` is lightweight. Pricing-dependent routes use the shared process runtime in
`src/marketsanalytics/platform/runtime.py`. The core markets/portfolio stage and pricing/curve
stage attach once per process and expose progress through
`GET /workspace/portfolio-analytics/runtime/status`.

The Command Center connection contract is available at
`/.well-known/command-center/connection-contract`.

## Local Run

```bash
.venv/bin/python -m uvicorn api.app.main:app \
  --host 127.0.0.1 --port 2030 --reload --reload-dir api --reload-dir src
```

Run the API, scripts and tests from the repository root. `mainsequence-metatable` installs its
own top-level `api` package (including `api.app.main`); when the repository root is not first on
`sys.path`, `api.app.main:app` resolves to that package instead of this API. Pytest adds the
repository root through `[tool.pytest.ini_options] pythonpath`.

## Verification

```bash
.venv/bin/ruff check --select F,I api src/marketsanalytics tests
.venv/bin/pytest -q
```

The OpenAPI document must include the four analytics route families and must not include
`/workspace/data-operations`.

## Transfer Verification

The transferred API passes 179 backend tests. A local process smoke test returned `200 OK` from
`/health`, exposed 62 OpenAPI paths across the four analytics route families, and exposed no Data
Operations route. Main Sequence SDK 6.0.46 is installed in the target project.

ResourceRelease deployment remains pending because the local CLI is not authenticated. Live
deployment is not considered verified until `mainsequence refresh-token` succeeds and the deployed
health and representative analytics routes are checked. The session lives in the operating
system credential store; the repository `.env` holds no Main Sequence credentials.
