"""Reusable workspace routes for canonical portfolio-holdings lookup."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Body, HTTPException
from fastapi.concurrency import run_in_threadpool

from api.app.contracts.portfolio_analytics.holdings import (
    PortfolioHoldersRequest,
    PortfolioHoldersResponse,
)
from api.app.dependencies import (
    MarketsRuntimeFailed,
    MarketsRuntimeStarting,
    require_core_markets_runtime,
)
from api.app.services.portfolio_analytics.holdings import (
    PortfolioHolderResultTooLarge,
    portfolio_holders_by_asset_uids,
)

router = APIRouter(
    prefix="/workspace/portfolio-analytics/holdings",
    tags=["portfolio-analytics"],
)
RUNTIME_RETRY_AFTER_SECONDS = 30


@router.post(
    "/by-assets",
    response_model=PortfolioHoldersResponse,
    operation_id="portfolioHoldersByAssets",
    summary="Find current portfolio holders for canonical assets",
    description=(
        "Resolve each candidate portfolio's latest complete weight snapshot and return "
        "only current non-zero positions in the requested canonical AssetTable UIDs."
    ),
)
async def portfolio_holders_by_assets(
    request: Annotated[
        PortfolioHoldersRequest,
        Body(
            description=("One to 2,000 canonical AssetTable UIDs from a bounded analytical result.")
        ),
    ],
) -> PortfolioHoldersResponse:
    return await run_in_threadpool(_portfolio_holders_by_assets, request)


def _portfolio_holders_by_assets(
    request: PortfolioHoldersRequest,
) -> PortfolioHoldersResponse:
    try:
        require_core_markets_runtime()
        return portfolio_holders_by_asset_uids(request.asset_uids)
    except MarketsRuntimeStarting as exc:
        raise HTTPException(
            status_code=503,
            detail=str(exc),
            headers={"Retry-After": str(RUNTIME_RETRY_AFTER_SECONDS)},
        ) from exc
    except MarketsRuntimeFailed as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except PortfolioHolderResultTooLarge as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


__all__ = ["router"]
