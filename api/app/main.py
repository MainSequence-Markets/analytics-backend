from __future__ import annotations

import importlib.metadata

from fastapi import FastAPI

from api.app.dependencies import (
    runtime_status,
)
from api.app.routers.command_center_contract import (
    router as command_center_contract_router,
)
from api.app.routers.fixed_income_analytics import (
    router as fixed_income_analytics_router,
)
from api.app.routers.index_studio import (
    router as index_studio_router,
)
from api.app.routers.portfolio_analytics import (
    router as portfolio_analytics_router,
)
from api.app.routers.portfolio_analytics_holdings import (
    router as portfolio_analytics_holdings_router,
)
from api.app.routers.single_security import (
    router as single_security_router,
)

app = FastAPI(
    title="Markets Analytics API",
    version="0.1.0",
)


@app.get("/", operation_id="analyticsApiRoot")
def root() -> dict[str, str]:
    return {"message": "Markets Analytics API"}


@app.get("/health", operation_id="analyticsApiHealth")
def health() -> dict[str, object]:
    return {
        "status": "ok",
        "service": "markets-analytics-api",
        "mainsequence_version": _version("mainsequence"),
        "ms_markets_version": _version("ms-markets"),
        "runtime": runtime_status(),
    }


app.include_router(command_center_contract_router)
app.include_router(portfolio_analytics_router)
app.include_router(portfolio_analytics_holdings_router)
app.include_router(fixed_income_analytics_router)
app.include_router(single_security_router)
app.include_router(index_studio_router)


def _version(distribution: str) -> str | None:
    try:
        return importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        return None
