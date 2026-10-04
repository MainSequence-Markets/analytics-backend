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
  replace it. A missing or invalid assertion gets 401; unavailable caller keys give 503.
- Run locally without hosted deployment markers, it validates the request's own
  `Authorization: Bearer` token against `$MAINSEQUENCE_ENDPOINT/api/v1/users/me/`: 401 without a
  valid token, 503 when that backend cannot answer.

No route needs the caller's identity today. The API applies no per-user authorization, and its
reads and writes use the process's own SDK session. A handler that needs the caller calls
`mainsequence.client.User.get_logged_user()`; new code does not read `request.state.user` or
identity headers, and never treats the process's account
(`User.get_authenticated_user_details()`) as the caller.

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

## Verification

```bash
.venv/bin/ruff check --select F,I api src/marketsanalytics tests
.venv/bin/pytest -q
```

The OpenAPI document must include the four analytics route families and must not include
`/workspace/data-operations`.

`tests/test_request_identity.py` covers the request identity declaration, caller resolution and
rejection, offline. Its last test runs the launcher's own `require_request_identity` check and is
skipped unless PodDeploymentOrchestrator is importable:

```bash
PYTHONPATH=<PodDeploymentOrchestrator checkout>/src .venv/bin/pytest -q tests/test_request_identity.py
```

## Deployment

`.mainsequence/workflows/markets-analytics-api.yaml` is the repository's only workflow file. It
uses workflow API 2.1.0 and declares the API as a `resource_release` with `release_kind: fastapi`,
`automatic_deployment: true` and the Command Center site origins in `cors_allowed_origins`. A
plain `git push` publishes: every push to the branch redeploys the release. Keep any future API,
agent or scheduled Job in this same file, and validate an edited file against the branch workflow
template (`POST /api/v1/code-repository-branches/{uid}/validate-workflow/`) before committing it.

The declaration owns the release, which is identified by the branch, this file's path and the key
`markets-analytics-api`. Removing the declaration, or renaming the file or the key, deletes the
release on the next push; a renamed declaration creates a new release with a new UID and URL,
which every Command Center connection to this API would have to follow. Converting the
declaration to workflow API 2.3.0 (`kind: fastapi` with `source_path: api/app/main.py`, same file
and key) keeps the release.

Push only after the Environment's MetaTables API runs 0.1.19 or later. This API uses MetaTables
client 0.1.20, which rejects the `/runtime-context/` response of an API on 0.1.18 or older
([MetaTables #33](https://github.com/mainsequence-projects/MetaTables/issues/33)): the deployment
would start and answer `/health`, but its runtime attach and every governed read would fail. A
local run reads through the same hosted API and fails the same way. `metatables runtime status`,
without `--local`, prints that API's runtime context without validating it; an API older than
0.1.19 still lists `runtime_switch_available`.

The workflow has no migration Job and no `execution` graph because the repository owns no
migration provider. Every table the API reads belongs to ms-markets (`msm_migrations:migration`)
or Valmer (`valmer_connectors.migrations:migration`), and only the migration Jobs in their own
deployment workflows migrate those schemas; this API never creates them. Do not apply either
provider from this repository, run `metatables migrations upgrade` or `downgrade` against a hosted
runtime, or migrate at application startup. If the repository ever adds managed tables, give them
a migration provider of its own and add a migration Job to this workflow that the API deploy
waits on.
