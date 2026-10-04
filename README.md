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

The project requires the Main Sequence SDK 9.0.5 or later (`mainsequence`), the MetaTables
client 0.1.18 or later (`mainsequence-metatable`, imported as `metatables`) and
`ms-markets[portfolios]` 2.2.2 or later, whose `msm.api.http` module provides the
`core.tabular_frame@v1` response models. `valmer-connectors` resolves from the wheel vendored in
`vendor/` (see [vendor/README.md](vendor/README.md)), so local and isolated release builds resolve
the same inputs. It supports Python 3.13.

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

## Verify

```bash
.venv/bin/ruff check --select F,I api src/marketsanalytics tests
.venv/bin/pytest -q
```

## Deploy

A plain `git push` publishes the repository. `.mainsequence/workflows/markets-analytics-api.yaml`
is its only workflow file and declares its only deployed resource, the FastAPI release, which
redeploys on every push to the branch.

The workflow has no migration Job because the repository owns no migration provider: the API
only reads ms-markets and Valmer tables, and the ms-markets and Valmer deployments migrate those
schemas with their own migration Jobs. Never apply their providers from this repository, and never
migrate a hosted runtime by hand. See
[Deployment](docs/api/analytics_api.md#deployment).
