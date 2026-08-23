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

The project uses the adjacent local ms-markets and Valmer connector checkouts recorded in
`pyproject.toml`. It supports Python 3.13.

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
