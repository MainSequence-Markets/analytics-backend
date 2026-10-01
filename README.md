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

The project uses the Main Sequence SDK 9 (`mainsequence`), the MetaTables client
(`mainsequence-metatable`, imported as `metatables`) and `ms-markets[portfolios]` 2.x.
`valmer-connectors` resolves from the wheel vendored in `vendor/` (see
[vendor/README.md](vendor/README.md)), so local and isolated release builds resolve the same
inputs. It supports Python 3.13.

## Run

Use the VS Code configuration **FastAPI: Markets Analytics (2030)** or run:

```bash
.venv/bin/python -m uvicorn api.app.main:app \
  --host 127.0.0.1 --port 2030 --reload --reload-dir api --reload-dir src
```

Run it from the repository root: `mainsequence-metatable` installs its own top-level `api`
package, which would otherwise be imported instead of this one.

## Verify

```bash
.venv/bin/ruff check --select F,I api src/marketsanalytics tests
.venv/bin/pytest -q
```
