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

## Verification

```bash
.venv/bin/ruff check --select F,I api src/marketsanalytics tests
.venv/bin/pytest -q
```

The OpenAPI document must include the four analytics route families and must not include
`/workspace/data-operations`.

## Deployment

`.mainsequence/workflows/markets-analytics-api.yaml` is the repository's only workflow file. It
uses workflow API 2.1.0 and declares the API as a `resource_release` with `release_kind: fastapi`,
`automatic_deployment: true` and the Command Center site origins in `cors_allowed_origins`. A
plain `git push` publishes: every push to the branch redeploys the release. Keep any future API,
agent or scheduled Job in this same file, and validate an edited file against the branch workflow
template (`POST /api/v1/code-repository-branches/{uid}/validate-workflow/`) before committing it.

The workflow has no migration Job and no `execution` graph because the repository owns no
migration provider. Every table the API reads belongs to ms-markets (`msm_migrations:migration`)
or Valmer (`valmer_connectors.migrations:migration`), and only the migration Jobs in their own
deployment workflows migrate those schemas; this API never creates them. Do not apply either
provider from this repository, run `metatables migrations upgrade` or `downgrade` against a hosted
runtime, or migrate at application startup. If the repository ever adds managed tables, give them
a migration provider of its own and add a migration Job to this workflow that the API deploy
waits on.
