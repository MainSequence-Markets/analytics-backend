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

The project requires the Main Sequence SDK 9.0.54 or later (`mainsequence`), the MetaTables
client 0.1.95 or later (`mainsequence-metatable`, imported as `metatables`) and
`ms-markets[portfolios]` 6.6.1 or later. `uv.lock` and `requirements.txt` select the ms-markets
release the Environment's Markets API runs, 6.6.1: the routes still on the runtime read its tables
with its table classes, so upgrade it only once the Markets API runs the new release. ms-markets
provides `msm.client` and the remote row backend that reach the Markets API (ADR 0047), and its
`msm.api.http` module provides the `core.tabular_frame@v1` response models, which leave unset
optional fields out of the response instead of sending `null`, which the contract rejects. The
project installs nothing from Valmer: Valmer data comes from the Valmer data API
(valmer-connectors ADR 0010). It supports Python 3.13.

After a dependency change, refresh `uv.lock`, `.venv` and `requirements.txt` with
`.venv/bin/mainsequence code-repository sync --path .`, with uv 0.13.4 on the `PATH`, and commit
them with the change. Since SDK 9.0.5 the command only runs `uv lock`, `uv sync` and the export in
the `requirements.txt` header; it does not bump the version, tag, commit or push. Use the project's own CLI: before SDK 9.0.5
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

Locally as when deployed, the API reaches Markets registries and portfolio time series through
the Markets API of the Main Sequence Environment that the SDK session selects, the `api` release
of the `ms-markets-backend` repository (ms-markets ADRs 0047 and 0069), and the tables its
remaining runtime routes read through that Environment's MetaTables API; it never calls
`configure_local_client()`. `MARKETS_API_URL` (and `MARKETS_API_TOKEN`)
point it at another Markets API. Valmer data comes from the Valmer data API of the same
Environment, the `valmer_data_api` release of the `valmer-connectors` repository;
`VALMER_DATA_API_URL` (and `VALMER_DATA_API_TOKEN`) point it at another one. MetaTables releases
its API and clients together, so that API must run 0.1.95 or later, the client's release. Every call runs as the process's own identity,
not the caller's: locally the signed-in developer, deployed the release's workload User. See
[Markets API Boundary](docs/api/analytics_api.md#markets-api-boundary) and [Deploy](#deploy).

## Verify

```bash
.venv/bin/ruff check --select F,I api src/marketsanalytics tests
.venv/bin/pytest -q
```

## Deploy

A plain `git push` publishes the repository. `.mainsequence/workflows/markets-analytics-api.yaml`
is its only workflow file. It declares the only deployed resource, the FastAPI release (workflow
API 3.0.0, `kind: fastapi`, `source_path: api/app/main.py`), which redeploys on every push to the
branch, and gives that release's workload User the `reader` policy on the MetaTables,
ms-markets-backend and valmer-connectors branches of its Environment; `reader` on
ms-markets-backend is what lets it find the Markets API and write through it (Index Studio's
save, activate and retire routes). A push that adds such a grant must come from a person who
manages the release and holds `reader` on those branches.

Push only after:

- the Environment's MetaTables API runs 0.1.95 or later (see [Run](#run));
- its Markets API runs ms-markets 6.6.1 (`ms_markets_version` in its `/health`) with its migration
  applied through revision `0040`, the head of that release, and its Valmer deployment serves the
  Valmer data API (`valmer-data-api`, valmer-connectors ADR 0010) with its migration applied through revision `0003`;
- the release's workload User has Reader on the `mainsequence.markets` MetaTables namespace, which
  the routes still on the runtime read (curve scenarios, Single Security, the CETE and TIIE
  screens, maturity data, holders), and on the Valmer curve and fixing tables the pricing bindings
  name. It needs no grant on any other Valmer table and no Writer on any Markets table.

The workflow has no migration Job because the repository owns no migration provider: every table
the API reads or writes belongs to ms-markets or Valmer, and the ms-markets and Valmer deployments
migrate those schemas with their own migration Jobs. Never apply their providers from this repository, and never
migrate a hosted runtime by hand. See
[Deployment](docs/api/analytics_api.md#deployment).

## License

Markets Analytics is licensed under the PolyForm Shield License 1.0.0. See
[LICENSE](LICENSE) for the complete terms.
