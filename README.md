# Markets Analytics

FastAPI backend for Portfolio Analytics, Fixed Income Analytics, Single Security, and Index
Studio. Weekly fund extraction and update-state APIs are owned by the separate
`mexicofundcompetition` project.

## Documentation

- [Analytics API Maintenance Guide](docs/api/analytics_api.md)

## Setup

```bash
uv sync
```

The project requires the Main Sequence SDK 9.0.6 or later (`mainsequence`), the MetaTables
client 0.1.20 or later (`mainsequence-metatable`, imported as `metatables`) and
`ms-markets[portfolios]` 2.2.5 or later, whose `msm.api.http` module provides the
`core.tabular_frame@v1` response models. Since 2.2.5 those models leave unset optional fields out
of the response instead of sending `null`, which the contract rejects. `valmer-connectors`
resolves from the wheel vendored in `vendor/` (see [vendor/README.md](vendor/README.md)), so local
and isolated release builds resolve the same inputs. It supports Python 3.13.

After a dependency change, refresh `uv.lock`, `.venv` and `requirements.txt` with
`.venv/bin/mainsequence code-repository sync --path .` and commit them with the change. Since SDK
9.0.5 the command only runs `uv lock`, `uv sync` and the export in the `requirements.txt` header;
it does not bump the version, tag, commit or push. Use the project's own CLI: before SDK 9.0.5
the same command also bumped the version, tagged, committed and pushed.

## Run

Use the VS Code configuration **FastAPI: Markets Analytics (2030)** or run:

```bash
.venv/bin/python -m uvicorn api.app.main:app \
  --host 127.0.0.1 --port 2030 --reload --reload-dir api --reload-dir src
```

Every request needs the caller's own Main Sequence token. Run locally, the API validates the
`Authorization: Bearer` header against `$MAINSEQUENCE_ENDPOINT/api/v1/users/me/`, so the process
needs `MAINSEQUENCE_ENDPOINT` (the VS Code configuration reads it from `.env`). Without a valid
token a request gets 401; when that backend cannot answer, 503. With a signed-in CLI session for
the same endpoint:

```bash
curl -H "Authorization: Bearer $(.venv/bin/mainsequence auth token)" http://127.0.0.1:2030/health
```

See [Authentication](docs/api/analytics_api.md#authentication).

Locally as when deployed, the API reads through the MetaTables API deployed in the Main Sequence
Environment that the SDK session selects; it never calls `configure_local_client()`. MetaTables
client 0.1.20 needs that API on 0.1.19 or later: it rejects the `/runtime-context/` response of
0.1.18 and older, so the runtime attach and every governed read fail
([MetaTables #33](https://github.com/mainsequence-projects/MetaTables/issues/33)).

## Verify

```bash
.venv/bin/ruff check --select F,I api src/marketsanalytics tests
.venv/bin/pytest -q
```

## Deploy

A plain `git push` publishes the repository. `.mainsequence/workflows/markets-analytics-api.yaml`
is its only workflow file and declares its only deployed resource, the FastAPI release, which
redeploys on every push to the branch.

Push only after the Environment's MetaTables API runs 0.1.19 or later; on an older API the new
deployment starts but cannot read any table (see [Run](#run)). `metatables runtime status`, run
without `--local` after `mainsequence login`, prints that API's runtime context without validating
it: an API older than 0.1.19 still lists `runtime_switch_available`.

The workflow has no migration Job because the repository owns no migration provider: the API
only reads ms-markets and Valmer tables, and the ms-markets and Valmer deployments migrate those
schemas with their own migration Jobs. Never apply their providers from this repository, and never
migrate a hosted runtime by hand. See
[Deployment](docs/api/analytics_api.md#deployment).
