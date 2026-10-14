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
  replace it. A missing or invalid assertion gets 401; unavailable caller keys give 503. The
  assertion also states the caller's facts, its sorted active Team UIDs and whether it is an admin
  of the Organization, and since SDK 9.0.18 an assertion without them is invalid. A
  requester-bound call, made by another application for a person, also names that person with
  the person's own facts.
- Run locally without hosted deployment markers, it validates the request's own
  `Authorization: Bearer` token against `$MAINSEQUENCE_ENDPOINT/api/v1/users/me/`: 401 without a
  valid token, 503 when that backend cannot answer.

No route needs the caller's identity today. The API applies no per-user authorization, and its
reads and writes use the process's own SDK session (see [Access](#access)). A handler that needs
the caller calls `mainsequence.client.User.get_logged_user()`, which carries the caller's
`team_uids` and `is_organization_admin` when hosted. For a requester-bound call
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
uses workflow API 2.3.0 and declares the API as `kind: fastapi` with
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

The API reads and writes every table as its own workload User, through the Environment's
MetaTables API. It does not act for its requester (the declaration sets no `acts_for_requester`).

- `access.branches` grants the workload User view on the MetaTables branch of its Environment,
  which it needs to discover that API, and on the MainSequenceMarkets and valmer-connectors
  branches, whose deployments own the tables it reads. A push that adds or raises a grant on
  another repository's branch must resolve to a person who manages the release and holds view on
  that branch: a member whose GitHub account an Organization admin linked. Otherwise the release
  fails with `declared_access_not_granted` and keeps its previous version and grants.
- Table access is granted in MetaTables, not in the workflow file. The workload User needs Reader
  on two namespaces: `mainsequence.markets` (ms-markets assets, indices, portfolios, pricing and
  curves, and the daily Index values that Valmer registers there) and `valmer_connectors` (Valmer
  asset details and price vectors).
- Index Studio's save, activate and retire routes also write the ms-markets `Index`,
  `IndexFormulaDefinition` and `IndexFormulaInput` tables (`ms_markets__index`,
  `ms_markets__indexformuladefinition`, `ms_markets__indexformulainput`) and need Writer on those
  tables. Without it those routes fail and every other route still works. Don't make the
  workload User a member of the Team that owns these namespaces: that Team holds Writer on all
  of them.
- A re-created release has a new workload User, which needs the same grants again.

### Prerequisites

Push only after:

- the Environment's MetaTables API runs 0.1.35 or later. MetaTables releases its API and clients
  together, and this API uses the 0.1.35 client. That client ignores unknown `/runtime-context/`
  fields, so the 0.1.20 client's failure against older APIs
  ([MetaTables #33](https://github.com/mainsequence-projects/MetaTables/issues/33)) no longer
  applies;
- the Markets deployment runs ms-markets 2.2.10 and the Valmer deployment runs the release the
  vendored wheel was built from, each with its migration applied. A table that does not exist
  yet fails the routes that read it.

### No migration Job

The workflow has no migration Job and no `execution` graph because the repository owns no
migration provider. Every table the API reads or writes belongs to ms-markets
(`msm_migrations:migration`) or Valmer (`valmer_connectors.migrations:migration`), and only the
migration Jobs in their own deployment workflows migrate those schemas; this API never creates
them. Do not apply either provider from this repository, run `metatables migrations upgrade` or
`downgrade` against a hosted runtime, or migrate at application startup. If the repository ever
adds managed tables, give them a migration provider of its own and add a migration Job to this
workflow that the API deploy waits on.
