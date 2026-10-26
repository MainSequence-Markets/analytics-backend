"""Workspace routes for Fixed Income Analytics.

Every route reads Valmer tables, which join Markets assets and pricing registries in SQL, so
these routes still need the attached Markets runtime and keep their pre-ADR 0047 read path:
their ``msm.api`` row calls run on that runtime (``runtime_row_calls``), not on the Markets
API. They move once Valmer serves its data through an API.
"""

from __future__ import annotations

import datetime as dt
import functools
from collections.abc import Callable
from typing import Annotated, Literal, ParamSpec, TypeVar

from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from msm.api.http import TabularFrameResponse

from api.app.contracts.fixed_income_analytics import (
    BondComparisonFiltersResponse,
    BondComparisonRequest,
    BondComparisonResponse,
    BondFiltersResponse,
    BondHistoryRequest,
    BondHistoryResponse,
    BondSearchRequest,
    CeteRelativeValueRequest,
    CeteRelativeValueResponse,
    DailyMoversRequest,
    MBondSpreadsRequest,
    MBondSpreadsResponse,
    MexicoUSSpreadRequest,
    MexicoUSSpreadResponse,
    TiieMBondRelativeValueRequest,
    TiieMBondRelativeValueResponse,
)
from api.app.dependencies import (
    MarketsRuntimeFailed,
    MarketsRuntimeStarting,
    require_core_markets_runtime,
    require_markets_runtime,
)
from api.app.services.fixed_income_analytics import bonds, daily_movers
from api.app.services.fixed_income_analytics.bond_comparison import (
    BondComparisonUniverseTooLarge,
    bond_comparison,
    bond_comparison_filters,
)
from api.app.services.fixed_income_analytics.cete_relative_value import (
    cete_relative_value,
)
from api.app.services.fixed_income_analytics.m_bond_spreads import (
    m_bond_spreads,
)
from api.app.services.fixed_income_analytics.mexico_us_spread import (
    mexico_us_spread,
)
from api.app.services.fixed_income_analytics.tiie_m_bond_relative_value import (
    tiie_m_bond_relative_value,
)
from src.marketsanalytics.fixed_income.daily_movers import DailyMoversDataError
from src.marketsanalytics.platform.markets_api import runtime_row_calls

P = ParamSpec("P")
R = TypeVar("R")

router = APIRouter(
    prefix="/workspace/fixed-income-analytics",
    tags=["fixed-income-analytics"],
)
RUNTIME_RETRY_AFTER_SECONDS = 30


def _on_markets_runtime(*, pricing: bool) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Wait for the Markets runtime, then run the route's reads on it."""

    def decorate(function: Callable[P, R]) -> Callable[P, R]:
        @functools.wraps(function)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            if pricing:
                _require_pricing_runtime()
            else:
                _require_core_runtime()
            with runtime_row_calls():
                return function(*args, **kwargs)

        return wrapper

    return decorate


@router.get(
    "/bond-comparison/filters",
    response_model=BondComparisonFiltersResponse,
    operation_id="fixedIncomeAnalyticsBondComparisonFilters",
    summary="List Valmer bond-comparison dimensions",
    description=(
        "Return grouped Valmer filter values for the universe comparator without "
        "transferring the instrument catalog."
    ),
)
async def fixed_income_analytics_bond_comparison_filters(
    provider: Annotated[Literal["valmer"], Query()] = "valmer",
    valuation_date: Annotated[dt.date | None, Query()] = None,
    security_type: Annotated[str | None, Query(max_length=64)] = None,
) -> BondComparisonFiltersResponse:
    del provider
    return await run_in_threadpool(
        _bond_comparison_filters,
        valuation_date,
        security_type,
    )


@router.post(
    "/bond-comparison",
    response_model=BondComparisonResponse,
    operation_id="fixedIncomeAnalyticsBondComparison",
    summary="Compare a filtered Valmer bond universe",
    description=(
        "Apply bounded universe filters in SQL, attach the nearest M-bond reference, "
        "and return synchronized duration scatter, OLS regression, and results frames."
    ),
)
async def fixed_income_analytics_bond_comparison(
    request: Annotated[
        BondComparisonRequest,
        Body(description="Valmer universe filters and Yield or Spread analytical axis."),
    ],
) -> BondComparisonResponse:
    return await run_in_threadpool(_bond_comparison, request)


@router.get(
    "/bonds/filters",
    response_model=BondFiltersResponse,
    operation_id="fixedIncomeAnalyticsBondFilters",
    summary="List cascading Valmer bond filters",
    description=(
        "Resolve the active Valmer valuation date and return security type, issuer, and "
        "series options for the Bonds shell."
    ),
)
async def fixed_income_analytics_bond_filters(
    provider: Annotated[Literal["valmer"], Query()] = "valmer",
    valuation_date: Annotated[dt.date | None, Query()] = None,
    security_type: Annotated[str | None, Query(max_length=64)] = "M",
    issuer: Annotated[str | None, Query(max_length=128)] = None,
) -> BondFiltersResponse:
    del provider
    return await run_in_threadpool(
        _bond_filters,
        valuation_date,
        security_type,
        issuer,
    )


@router.post(
    "/bonds/search",
    response_model=TabularFrameResponse,
    operation_id="fixedIncomeAnalyticsBondSearch",
    summary="Search Valmer bonds",
    description=(
        "Join the requested Valmer vector snapshot to static asset details and AssetTable, "
        "then apply server-side search, sorting, and pagination."
    ),
)
async def fixed_income_analytics_bond_search(
    request: Annotated[
        BondSearchRequest,
        Body(description="Valmer bond filters, sort order, and page controls."),
    ],
) -> TabularFrameResponse:
    return await run_in_threadpool(_bond_search, request)


@router.post(
    "/bonds/history",
    response_model=BondHistoryResponse,
    operation_id="fixedIncomeAnalyticsBondHistory",
    summary="Read one bond's Valmer Yield or Spread history",
    description=(
        "Read actual Valmer observations for one instrument and compute current, mean, "
        "minimum, maximum, and coverage statistics for the requested period."
    ),
)
async def fixed_income_analytics_bond_history(
    request: Annotated[
        BondHistoryRequest,
        Body(description="Instrument, metric, valuation date, and history period."),
    ],
) -> BondHistoryResponse:
    return await run_in_threadpool(_bond_history, request)


@router.post(
    "/cete-relative-value",
    response_model=CeteRelativeValueResponse,
    operation_id="fixedIncomeAnalyticsCeteRelativeValue",
    summary="Rank CETES against F-TIIE discount-implied fair yields",
    description=(
        "Read one bounded type-BI Valmer snapshot, create a runtime handle from the "
        "persisted VALMER_TIIE_OVERNIGHT zero nodes through canonical msm_pricing, and return "
        "exact-maturity CETE-minus-F-TIIE fair-yield residuals in basis points."
    ),
)
async def fixed_income_analytics_cete_relative_value(
    request: Annotated[
        CeteRelativeValueRequest,
        Body(description="Valmer valuation date and pricing market-data set."),
    ],
) -> CeteRelativeValueResponse:
    return await run_in_threadpool(_cete_relative_value, request)


@router.post(
    "/tiie-vs-m-bond-relative-value",
    response_model=TiieMBondRelativeValueResponse,
    operation_id="fixedIncomeAnalyticsTiieMBondRelativeValue",
    summary="Compare M-Bond yields with maturity-matched TIIE swap rates",
    description=(
        "Read one bounded type-M Valmer snapshot, resolve the persisted "
        "VALMER_TIIE_OVERNIGHT curve, and return M-Bond-minus-TIIE spreads in "
        "basis points using linear maturity interpolation without extrapolation."
    ),
)
async def fixed_income_analytics_tiie_m_bond_relative_value(
    request: Annotated[
        TiieMBondRelativeValueRequest,
        Body(description="Valmer valuation date and pricing market-data set."),
    ],
) -> TiieMBondRelativeValueResponse:
    return await run_in_threadpool(_tiie_m_bond_relative_value, request)


@router.post(
    "/m-bond-spreads",
    response_model=MBondSpreadsResponse,
    operation_id="fixedIncomeAnalyticsMBondSpreads",
    summary="Analyze benchmark M-Bond curve spreads",
    description=(
        "Select the current 2Y, 5Y, 10Y, and 30Y type-M benchmarks, align observed "
        "Valmer yields pairwise, and return curve-spread histories and signal statistics."
    ),
)
async def fixed_income_analytics_m_bond_spreads(
    request: Annotated[
        MBondSpreadsRequest,
        Body(description="Valmer date, history window, and optional benchmark overrides."),
    ],
) -> MBondSpreadsResponse:
    return await run_in_threadpool(_m_bond_spreads, request)


@router.post(
    "/mexico-us-spread",
    response_model=MexicoUSSpreadResponse,
    operation_id="fixedIncomeAnalyticsMexicoUSSpread",
    summary="Analyze Mexico-U.S. benchmark-rate spreads",
    description=(
        "Select the current 2Y, 5Y, 10Y, and 30Y M-Bond benchmarks, align their "
        "Valmer yields with FRED Treasury rates by observation date, and return "
        "cross-market spreads, signals, and the Banxico-Fed policy differential."
    ),
)
async def fixed_income_analytics_mexico_us_spread(
    request: Annotated[
        MexicoUSSpreadRequest,
        Body(description="Valmer date, history window, and optional benchmark overrides."),
    ],
) -> MexicoUSSpreadResponse:
    return await run_in_threadpool(_mexico_us_spread, request)


@router.post(
    "/daily-movers",
    response_model=TabularFrameResponse,
    operation_id="fixedIncomeAnalyticsDailyMovers",
    summary="Rank daily fixed-income market moves",
    description=(
        "Compare the latest two Valmer vector dates. Fixed-rate instruments are ranked by "
        "yield change and floating-rate instruments by spread change."
    ),
)
async def fixed_income_analytics_daily_movers(
    request: Annotated[
        DailyMoversRequest,
        Body(description="Valmer provider and ranking depth for the Daily Movers shell."),
    ],
) -> TabularFrameResponse:
    return await run_in_threadpool(_daily_movers, request)


@_on_markets_runtime(pricing=False)
def _daily_movers(request: DailyMoversRequest) -> TabularFrameResponse:
    try:
        return daily_movers.daily_movers_frame(
            top_n=request.top_n,
            group_uids=request.group_uids if request.scope == "portfolio_universe" else None,
            portfolio_uids=request.portfolio_uids if request.scope == "portfolio_universe" else None,
        )
    except DailyMoversDataError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@_on_markets_runtime(pricing=False)
def _bond_filters(
    valuation_date: dt.date | None,
    security_type: str | None,
    issuer: str | None,
) -> BondFiltersResponse:
    return bonds.bond_filters(
        valuation_date=valuation_date,
        security_type=security_type,
        issuer=issuer,
    )


@_on_markets_runtime(pricing=False)
def _bond_search(request: BondSearchRequest) -> TabularFrameResponse:
    return bonds.bond_search(request)


@_on_markets_runtime(pricing=False)
def _bond_history(request: BondHistoryRequest) -> BondHistoryResponse:
    return bonds.bond_history(request)


@_on_markets_runtime(pricing=False)
def _bond_comparison_filters(
    valuation_date: dt.date | None,
    security_type: str | None,
) -> BondComparisonFiltersResponse:
    return bond_comparison_filters(
        valuation_date=valuation_date,
        security_type=security_type,
    )


@_on_markets_runtime(pricing=False)
def _bond_comparison(request: BondComparisonRequest) -> BondComparisonResponse:
    try:
        return bond_comparison(request)
    except BondComparisonUniverseTooLarge as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@_on_markets_runtime(pricing=False)
def _m_bond_spreads(request: MBondSpreadsRequest) -> MBondSpreadsResponse:
    try:
        return m_bond_spreads(request)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@_on_markets_runtime(pricing=False)
def _mexico_us_spread(request: MexicoUSSpreadRequest) -> MexicoUSSpreadResponse:
    try:
        return mexico_us_spread(request)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@_on_markets_runtime(pricing=True)
def _cete_relative_value(
    request: CeteRelativeValueRequest,
) -> CeteRelativeValueResponse:
    try:
        return cete_relative_value(request)
    except (LookupError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@_on_markets_runtime(pricing=True)
def _tiie_m_bond_relative_value(
    request: TiieMBondRelativeValueRequest,
) -> TiieMBondRelativeValueResponse:
    try:
        return tiie_m_bond_relative_value(request)
    except (LookupError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _require_core_runtime() -> None:
    try:
        require_core_markets_runtime(timeout=0)
    except MarketsRuntimeStarting as exc:
        raise HTTPException(
            status_code=503,
            detail=str(exc),
            headers={"Retry-After": str(RUNTIME_RETRY_AFTER_SECONDS)},
        ) from exc
    except MarketsRuntimeFailed as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


def _require_pricing_runtime() -> None:
    try:
        require_markets_runtime()
    except MarketsRuntimeStarting as exc:
        raise HTTPException(
            status_code=503,
            detail=str(exc),
            headers={"Retry-After": str(RUNTIME_RETRY_AFTER_SECONDS)},
        ) from exc
    except MarketsRuntimeFailed as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


__all__ = ["router"]
