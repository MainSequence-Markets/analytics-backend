"""Markets Analytics FastAPI application.

The FastAPI release serves ``app`` from this module (resource path ``api/app/main.py``).
"""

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
from mainsequence.server.fastapi import install_request_identity
from src.marketsanalytics.platform.markets_api import use_markets_api


def create_app() -> FastAPI:
    """Build the API and install the Main Sequence request identity exactly once.

    Every route requires an authenticated caller: the release declares no public ingress.
    Deployed, the SDK verifies the platform's signed caller assertion; run locally without
    hosted deployment markers, it validates the request's own Bearer token against
    ``MAINSEQUENCE_ENDPOINT``. The platform launcher refuses to serve an app without this
    integration. Each call returns a new application, so tests can build one per environment.

    This is also the process's composition root for Markets (ms-markets ADR 0047): it selects
    the Markets API as the backend of every ``msm.api`` row call. The API is found on the
    first row call, so building the application never contacts it.
    """

    use_markets_api()
    application = FastAPI(
        title="Markets Analytics API",
        version="0.1.0",
    )
    application.add_api_route("/", root, methods=["GET"], operation_id="analyticsApiRoot")
    application.add_api_route("/health", health, methods=["GET"], operation_id="analyticsApiHealth")
    application.include_router(command_center_contract_router)
    application.include_router(portfolio_analytics_router)
    application.include_router(portfolio_analytics_holdings_router)
    application.include_router(fixed_income_analytics_router)
    application.include_router(single_security_router)
    application.include_router(index_studio_router)
    install_request_identity(application)
    return application


def root() -> dict[str, str]:
    return {"message": "Markets Analytics API"}


def health() -> dict[str, object]:
    return {
        "status": "ok",
        "service": "markets-analytics-api",
        "mainsequence_version": _version("mainsequence"),
        "ms_markets_version": _version("ms-markets"),
        "runtime": runtime_status(),
    }


def _version(distribution: str) -> str | None:
    try:
        return importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        return None


app = create_app()
