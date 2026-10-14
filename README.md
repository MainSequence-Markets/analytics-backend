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

The project requires the Main Sequence SDK 9.0.24 or later (`mainsequence`), the MetaTables
client 0.1.34 or later (`mainsequence-metatable`, imported as `metatables`) and exactly
`ms-markets[portfolios]` 2.2.10, the release the Environment's Markets deployment runs. Its
`msm.api.http` module provides the `core.tabular_frame@v1` response models, which since 2.2.5
leave unset optional fields out of the response instead of sending `null`, which the contract
rejects. `valmer-connectors` resolves from the wheel vendored in `vendor/` (see
[vendor/README.md](vendor/README.md)), so local and isolated release builds resolve the same
inputs. It supports Python 3.13.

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
releases its API and clients together, so that API must run 0.1.34 or later, the client's
release. Every read runs as the process's own identity, not the caller's: locally the signed-in
developer, deployed the release's workload User. That identity needs Reader on the MetaTables
namespaces the API reads (see [Deploy](#deploy)).

## Verify

```bash
.venv/bin/ruff check --select F,I api src/marketsanalytics tests
.venv/bin/pytest -q
```

## Deploy

A plain `git push` publishes the repository. `.mainsequence/workflows/markets-analytics-api.yaml`
is its only workflow file. It declares the only deployed resource, the FastAPI release (workflow
API 2.3.0, `kind: fastapi`, `source_path: api/app/main.py`), which redeploys on every push to the
branch, and grants that release's workload User view on the MetaTables, MainSequenceMarkets and
valmer-connectors branches of its Environment. A push that adds such a grant must come from a
person who manages the release and holds view on those branches.

Push only after:

- the Environment's MetaTables API runs 0.1.34 or later (see [Run](#run));
- its Markets deployment runs ms-markets 2.2.10 and its Valmer deployment runs the release the
  vendored wheel was built from, each with its migration applied;
- the release's workload User has Reader on the `mainsequence.markets` and `valmer_connectors`
  MetaTables namespaces. Index Studio's save, activate and retire routes also write the ms-markets
  `Index`, `IndexFormulaDefinition` and `IndexFormulaInput` tables and need Writer on those
  tables.

The workflow has no migration Job because the repository owns no migration provider: every table
the API reads or writes belongs to ms-markets or Valmer, and the ms-markets and Valmer deployments
migrate those schemas with their own migration Jobs. Never apply their providers from this repository, and never
migrate a hosted runtime by hand. See
[Deployment](docs/api/analytics_api.md#deployment).
