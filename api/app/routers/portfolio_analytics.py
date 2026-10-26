"""Portfolio Analytics application endpoints.

Portfolio groups, selection, values and latest weights, market-data sets, curve search and
portfolio curve links read Markets through the Markets API (ms-markets ADR 0047); they need
no local Markets runtime, except for what the Markets API cannot serve yet:

- asset names and tickers (``include_asset_detail``) and values requests above the values
  frame's 5,000 rows wait for the core runtime (``api.app.services.markets_runtime_reads``);
- the maturity, exposure and diagnostics sections (Valmer quotes and pricing details) and
  every curve-scenario route (a valuation context of curves, observations and fixings) wait
  for the pricing runtime and run their row calls on it (``runtime_row_calls``), as before.
"""

from __future__ import annotations

import logging
import time
import traceback
from collections.abc import Callable
from contextlib import nullcontext
from typing import Annotated, Any, Literal

import pandas as pd
from fastapi import APIRouter, Body, HTTPException, Query
from msm.api.http import TabularFrameResponse

from api.app.contracts.portfolio_analytics.api import (
    CorrelationRequest,
    CurveResolutionSummary,
    CurveScenarioRequest,
    CurveSearchRequest,
    MarketDataSetListRequest,
    MaturityBucketsRequest,
    PortfolioCurveScenarioRunResponse,
    PortfolioGroupSearchRequest,
    PortfolioSelectionRequest,
    PortfolioSnapshotRequest,
    PortfolioSnapshotResponse,
    RollingLeadersRequest,
    RuntimeStatusResponse,
    RuntimeWaitStage,
    TokenExposureRequest,
)
from api.app.dependencies import (
    REQUEST_RUNTIME_TIMEOUT,
    MarketsRuntimeFailed,
    MarketsRuntimeStarting,
    require_core_markets_runtime,
    require_markets_runtime,
    runtime_status,
)
from api.app.services.curve_analytics import controller as curve_controller
from api.app.services.portfolio_analytics import analytics
from api.app.services.portfolio_sources.mexico_fund_competition import (
    groups,
    snapshot,
)
from api.app.transport.tabular import (
    dataframe_to_tabular_frame,
)
from src.marketsanalytics.platform.markets_api import runtime_row_calls

router = APIRouter(prefix="/workspace/portfolio-analytics", tags=["portfolio-analytics"])
LOGGER = logging.getLogger(__name__)
RUNTIME_RETRY_AFTER_SECONDS = 30
RuntimeStage = Literal["core", "pricing"]


def _log_prepare_route_timing(
    stage: str,
    started_at: float,
    *,
    status: str = "ok",
    **metadata: Any,
) -> None:
    elapsed_ms = (time.perf_counter() - started_at) * 1000
    fields = {
        "stage": stage,
        "status": status,
        "elapsed_ms": round(elapsed_ms, 3),
        **{key: value for key, value in metadata.items() if value is not None},
    }
    LOGGER.info("portfolio_curve_prepare_route_timing %s", _log_route_fields(fields))


def _log_route_fields(fields: dict[str, Any]) -> str:
    return " ".join(
        f"{key}={_log_route_value(value)}" for key, value in fields.items() if value is not None
    )


def _log_route_value(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:.3f}"
    return str(value).replace(" ", "_")


@router.get(
    "/runtime/status",
    response_model=RuntimeStatusResponse,
    operation_id="portfolioAnalyticsRuntimeStatus",
    summary="Check Portfolio Analytics runtime readiness",
    description=(
        "Start markets runtime warmup if needed and return a lightweight readiness state. "
        "Portfolio tables attach before pricing so non-pricing requests can complete earlier."
    ),
)
def portfolio_analytics_runtime_status(
    wait_for: Annotated[
        RuntimeWaitStage,
        Query(
            description=(
                "Optionally wait for the core portfolio stage or the complete pricing stage."
            ),
        ),
    ] = "none",
    wait_timeout_seconds: Annotated[
        float,
        Query(
            ge=0,
            le=60,
            description=(
                "Maximum server-side wait for the requested stage. A timeout returns 503 "
                "with Retry-After instead of starting another runtime."
            ),
        ),
    ] = 0.0,
) -> RuntimeStatusResponse:
    if wait_for == "none":
        status = runtime_status(start=True)
    else:
        _require_markets_runtime_for_route(
            pricing=wait_for == "pricing",
            timeout=wait_timeout_seconds,
        )
        status = runtime_status()
    return RuntimeStatusResponse.model_validate(status)


@router.post(
    "/groups/search",
    response_model=TabularFrameResponse,
    operation_id="searchPortfolioGroups",
    summary="Search portfolio groups",
    description=(
        "Command Center-compatible body contract for portfolio-group discovery. "
        "Interactive browser clients should use the GET variant to avoid sending "
        "abortable request bodies while a user is typing."
    ),
)
def search_portfolio_groups(
    request: Annotated[
        PortfolioGroupSearchRequest,
        Body(description="Portfolio-group search text and result limit."),
    ],
) -> TabularFrameResponse:
    return _search_portfolio_groups(
        query=request.query,
        limit=request.limit,
        operation_id="searchPortfolioGroups",
    )


@router.get(
    "/groups/search",
    response_model=TabularFrameResponse,
    operation_id="searchPortfolioGroupsQuery",
    summary="Search portfolio groups for an interactive picker",
    description=(
        "Read-only, query-parameter search contract for debounced browser pickers. "
        "It avoids empty-body validation errors when superseded keystroke requests are aborted."
    ),
)
def search_portfolio_groups_query(
    query: Annotated[
        str,
        Query(
            max_length=255,
            description=(
                "Case-insensitive text matched against group name, identifier, and description."
            ),
        ),
    ] = "",
    limit: Annotated[
        int,
        Query(
            ge=1,
            le=500,
            description="Maximum number of matching portfolio groups to return.",
        ),
    ] = 50,
) -> TabularFrameResponse:
    return _search_portfolio_groups(
        query=query,
        limit=limit,
        operation_id="searchPortfolioGroupsQuery",
    )


@router.post(
    "/selected-groups",
    response_model=TabularFrameResponse,
    operation_id="selectedGroupsFrame",
)
def selected_groups(request: PortfolioSelectionRequest) -> TabularFrameResponse:
    return _call_group_frame(
        "selectedGroupsFrame",
        lambda: snapshot.selected_groups_frame(request.group_uids),
    )


@router.post(
    "/selected-portfolios",
    response_model=TabularFrameResponse,
    operation_id="selectedPortfoliosFrame",
)
def selected_portfolios(request: PortfolioSelectionRequest) -> TabularFrameResponse:
    return _call_frame(
        "selectedPortfoliosFrame",
        lambda: snapshot.selected_portfolios_frame(
            request.group_uids,
            portfolio_uids=request.portfolio_uids,
        ),
        runtime=None,
    )


@router.post(
    "/latest-weights",
    response_model=TabularFrameResponse,
    operation_id="latestWeightsFrame",
)
def latest_weights(request: PortfolioSelectionRequest) -> TabularFrameResponse:
    return _call_frame(
        "latestWeightsFrame",
        lambda: snapshot.latest_weights_frame(
            group_uids=request.group_uids,
            portfolio_uids=request.portfolio_uids,
            include_asset_detail=request.include_asset_detail,
        ),
        runtime="core" if request.include_asset_detail else None,
    )


@router.post(
    "/portfolio-values",
    response_model=TabularFrameResponse,
    operation_id="portfolioValuesFrame",
)
def portfolio_values(request: PortfolioSelectionRequest) -> TabularFrameResponse:
    return _call_frame(
        "portfolioValuesFrame",
        lambda: snapshot.portfolio_values_frame(
            group_uids=request.group_uids,
            portfolio_uids=request.portfolio_uids,
            value_start=request.value_start,
            value_end=request.value_end,
            value_row_limit=request.value_row_limit,
        ),
        runtime=_values_runtime(request.value_row_limit),
    )


@router.post(
    "/quality-counts",
    response_model=TabularFrameResponse,
    operation_id="qualityCountsFrame",
)
def quality_counts(request: PortfolioSelectionRequest) -> TabularFrameResponse:
    return _call_frame(
        "qualityCountsFrame",
        lambda: analytics.quality_counts_frame(**request.selection_kwargs()),
        runtime="pricing",
    )


@router.post(
    "/weights-by-token",
    response_model=TabularFrameResponse,
    operation_id="weightsByTokenFrame",
)
def weights_by_token(request: TokenExposureRequest) -> TabularFrameResponse:
    return _call_frame(
        "weightsByTokenFrame",
        lambda: analytics.weights_by_token_frame(
            group_uids=request.group_uids,
            portfolio_uids=request.portfolio_uids,
            tokens=request.tokens,
            match_mode=request.match_mode,
            case_insensitive=request.case_insensitive,
            include_others=request.include_others,
        ),
        runtime=None,
    )


@router.post(
    "/maturity-buckets",
    response_model=TabularFrameResponse,
    operation_id="maturityBucketsFrame",
)
def maturity_buckets(request: MaturityBucketsRequest) -> TabularFrameResponse:
    return _call_frame(
        "maturityBucketsFrame",
        lambda: analytics.maturity_buckets_frame(
            group_uids=request.group_uids,
            portfolio_uids=request.portfolio_uids,
            value_end=request.value_end,
            bucket_days=request.bucket_days,
            valuation_date=request.valuation_date,
        ),
        runtime="pricing",
    )


@router.post(
    "/missing-maturity-rows",
    response_model=TabularFrameResponse,
    operation_id="missingMaturityRowsFrame",
)
def missing_maturity_rows(request: MaturityBucketsRequest) -> TabularFrameResponse:
    return _call_frame(
        "missingMaturityRowsFrame",
        lambda: analytics.missing_maturity_rows_frame(
            group_uids=request.group_uids,
            portfolio_uids=request.portfolio_uids,
            value_end=request.value_end,
            valuation_date=request.valuation_date,
        ),
        runtime="pricing",
    )


@router.post(
    "/rolling-leaders",
    response_model=TabularFrameResponse,
    operation_id="rollingLeadersFrame",
)
def rolling_leaders(request: RollingLeadersRequest) -> TabularFrameResponse:
    return _call_frame(
        "rollingLeadersFrame",
        lambda: analytics.rolling_leaders_frame(
            group_uids=request.group_uids,
            portfolio_uids=request.portfolio_uids,
            value_start=request.value_start,
            value_end=request.value_end,
            value_row_limit=request.value_row_limit,
            windows=request.windows,
            top_n=request.top_n,
        ),
        runtime=_values_runtime(request.value_row_limit),
    )


@router.post(
    "/correlation",
    response_model=TabularFrameResponse,
    operation_id="correlationFrame",
)
def correlation(request: CorrelationRequest) -> TabularFrameResponse:
    return _call_frame(
        "correlationFrame",
        lambda: analytics.correlation_frame(
            group_uids=request.group_uids,
            portfolio_uids=request.portfolio_uids,
            value_start=request.value_start,
            value_end=request.value_end,
            value_row_limit=request.value_row_limit,
            mode=request.mode,
            min_periods=request.min_periods,
            shape=request.shape,
        ),
        runtime=_values_runtime(request.value_row_limit),
    )


@router.post(
    "/market-data-sets",
    response_model=TabularFrameResponse,
    operation_id="pricingMarketDataSetsFrame",
)
def market_data_sets(request: MarketDataSetListRequest) -> TabularFrameResponse:
    return _call_frame(
        "pricingMarketDataSetsFrame",
        lambda: curve_controller.market_data_sets_frame(include_inactive=request.include_inactive),
        runtime=None,
    )


@router.post(
    "/curves/search",
    response_model=TabularFrameResponse,
    operation_id="pricingCurvesSearchFrame",
)
def curves_search(request: CurveSearchRequest) -> TabularFrameResponse:
    return _call_frame(
        "pricingCurvesSearchFrame",
        lambda: curve_controller.curves_search_frame(
            query=request.query,
            limit=request.limit,
        ),
        runtime=None,
    )


@router.post(
    "/curves/portfolio-links",
    response_model=TabularFrameResponse,
    operation_id="portfolioCurveLinksFrame",
    summary="Discover curves linked to selected portfolio instruments",
    description=(
        "Resolves instrument index relationships through active pricing market-data-set "
        "curve bindings without loading Valmer quotes, curve observations, or runtime curves."
    ),
)
def portfolio_curve_links(request: CurveScenarioRequest) -> TabularFrameResponse:
    # Registry and pricing-detail reads go through the Markets API; asset names and tickers
    # in the link rows still need the core runtime.
    return _call_frame(
        "portfolioCurveLinksFrame",
        lambda: curve_controller.portfolio_curve_links_frame(
            group_uids=request.group_uids,
            portfolio_uids=request.portfolio_uids,
            portfolio_notional=request.portfolio_notional,
            valuation_date=request.valuation_date,
            market_data_set=request.market_data_set,
        ),
        runtime="core",
    )


@router.post(
    "/scenario/line-impacts",
    response_model=TabularFrameResponse,
    operation_id="curveScenarioLineImpactsFrame",
)
def scenario_line_impacts(request: CurveScenarioRequest) -> TabularFrameResponse:
    return _call_frame(
        "curveScenarioLineImpactsFrame",
        lambda: curve_controller.line_impacts_frame(**_curve_kwargs(request)),
        runtime="pricing",
    )


@router.post(
    "/scenario/portfolio-impacts",
    response_model=TabularFrameResponse,
    operation_id="curveScenarioPortfolioImpactsFrame",
)
def scenario_portfolio_impacts(
    request: CurveScenarioRequest,
) -> TabularFrameResponse:
    return _call_frame(
        "curveScenarioPortfolioImpactsFrame",
        lambda: curve_controller.portfolio_impacts_frame(**_curve_kwargs(request)),
        runtime="pricing",
    )


@router.post(
    "/snapshot",
    response_model=PortfolioSnapshotResponse,
    operation_id="portfolioAnalyticsSnapshot",
)
def selection_snapshot(request: PortfolioSnapshotRequest) -> PortfolioSnapshotResponse:
    try:
        requested = set(request.sections or ())
        complete = request.sections is None
        needs_pricing = complete or bool(
            requested & {"exposures", "maturity_exposures", "diagnostics"}
        )
        include_portfolio_weights = complete or bool(
            requested
            & {
                "holdings",
                "exposures",
                "token_exposures",
                "maturity_exposures",
                "diagnostics",
            }
        )
        include_portfolio_values = complete or bool(
            requested & {"performance", "relative", "diagnostics"}
        )
        runtime: RuntimeStage | None = (
            "pricing"
            if needs_pricing
            else "core"
            if (include_portfolio_weights and request.include_asset_detail)
            or (include_portfolio_values and _values_runtime(request.value_row_limit))
            else None
        )
        if runtime is not None:
            _require_markets_runtime_for_route(pricing=runtime == "pricing")
        with runtime_row_calls() if runtime == "pricing" else nullcontext():
            selection = snapshot.build_selection_snapshot(
                group_uids=request.group_uids,
                portfolio_uids=request.portfolio_uids,
                value_start=request.value_start,
                value_end=request.value_end,
                value_row_limit=request.value_row_limit,
                include_asset_detail=request.include_asset_detail,
                include_portfolio_weights=include_portfolio_weights,
                include_portfolio_values=include_portfolio_values,
                include_maturity_quotes=complete
                or bool(requested & {"exposures", "maturity_exposures", "diagnostics"}),
            )
        frames = analytics.snapshot_frames(
            selection,
            sections=request.sections,
            tokens=request.tokens,
            match_mode=request.match_mode,
            case_insensitive=request.case_insensitive,
            include_others=request.include_others,
            bucket_days=request.bucket_days,
            valuation_date=request.valuation_date,
            windows=request.windows,
            top_n=request.top_n,
            correlation_mode=request.correlation_mode,
            correlation_min_periods=request.correlation_min_periods,
            correlation_shape=request.correlation_shape,
        )
        return PortfolioSnapshotResponse(status="ready", frames=_dump_frames(frames))
    except HTTPException:
        raise
    except Exception as exc:
        LOGGER.exception("Portfolio analytics snapshot request failed")
        return PortfolioSnapshotResponse(
            status="error",
            frames={
                "snapshot_errors": _error_frame(
                    "portfolioAnalyticsSnapshot",
                    exc,
                ).model_dump(mode="json", by_alias=True)
            },
        )


@router.post(
    "/curve-scenario/run",
    response_model=PortfolioCurveScenarioRunResponse,
    operation_id="portfolioAnalyticsCurveScenarioRun",
)
def curve_scenario_run(
    request: CurveScenarioRequest,
) -> PortfolioCurveScenarioRunResponse:
    try:
        _require_markets_runtime_for_route()
        with runtime_row_calls():
            result = curve_controller.run_curve_scenario(**_curve_kwargs(request))
        resolution = _curve_resolution_summary(result)
        return PortfolioCurveScenarioRunResponse(
            status="error" if resolution.state == "blocked" else "ready",
            request_hash=result.request_hash,
            total_base_price=result.total_base_price,
            total_scenario_price=result.total_scenario_price,
            resolution=resolution,
            frames=_dump_frames(curve_controller.result_frames(result)),
        )
    except HTTPException:
        raise
    except Exception as exc:
        LOGGER.exception("Portfolio analytics curve scenario request failed")
        return PortfolioCurveScenarioRunResponse(
            status="error",
            request_hash=None,
            total_base_price=None,
            total_scenario_price=None,
            resolution=_blocked_curve_resolution(str(exc)),
            frames={
                "pricing_errors": _error_frame(
                    "portfolioAnalyticsCurveScenarioRun",
                    exc,
                ).model_dump(mode="json", by_alias=True)
            },
        )


@router.post(
    "/curve-scenario/prepare",
    response_model=PortfolioCurveScenarioRunResponse,
    operation_id="portfolioAnalyticsCurveScenarioPrepare",
)
def curve_scenario_prepare(
    request: CurveScenarioRequest,
) -> PortfolioCurveScenarioRunResponse:
    request_started_at = time.perf_counter()
    request_hash: str | None = None
    try:
        stage_started_at = time.perf_counter()
        try:
            _require_markets_runtime_for_route()
        except Exception as exc:
            _log_prepare_route_timing(
                "runtime_ready",
                stage_started_at,
                status="error",
                error_type=type(exc).__name__,
            )
            raise
        _log_prepare_route_timing("runtime_ready", stage_started_at)

        stage_started_at = time.perf_counter()
        try:
            frame_keys = _prepare_response_frame_keys(request)
            with runtime_row_calls():
                curve_kwargs = _curve_kwargs(
                    request,
                    include_valuation_inputs="valuation_inputs" in frame_keys,
                )
        except Exception as exc:
            _log_prepare_route_timing(
                "market_data_set_validation",
                stage_started_at,
                status="error",
                error_type=type(exc).__name__,
                market_data_set=request.market_data_set,
            )
            raise
        _log_prepare_route_timing(
            "market_data_set_validation",
            stage_started_at,
            market_data_set=curve_kwargs.get("market_data_set"),
        )

        stage_started_at = time.perf_counter()
        with runtime_row_calls():
            result = curve_controller.prepare_curve_scenario(**curve_kwargs)
        request_hash = result.request_hash
        _log_prepare_route_timing(
            "prepare_service",
            stage_started_at,
            request_hash=request_hash,
            error_count=len(result.errors),
        )

        stage_started_at = time.perf_counter()
        frames = _dump_frames(
            {
                key: frame
                for key, frame in curve_controller.result_frames(result).items()
                if key in frame_keys
            }
        )
        _log_prepare_route_timing(
            "response_frames",
            stage_started_at,
            request_hash=request_hash,
            frame_count=len(frames),
        )
        _log_prepare_route_timing(
            "total",
            request_started_at,
            request_hash=request_hash,
            frame_count=len(frames),
            error_count=len(result.errors),
        )
        resolution = _curve_resolution_summary(result)
        return PortfolioCurveScenarioRunResponse(
            status="error" if resolution.state == "blocked" else "ready",
            request_hash=result.request_hash,
            total_base_price=result.total_base_price,
            total_scenario_price=result.total_scenario_price,
            resolution=resolution,
            frames=frames,
        )
    except HTTPException:
        _log_prepare_route_timing(
            "total",
            request_started_at,
            status="error",
            request_hash=request_hash,
            error_type="HTTPException",
        )
        raise
    except Exception as exc:
        _log_prepare_route_timing(
            "total",
            request_started_at,
            status="error",
            request_hash=request_hash,
            error_type=type(exc).__name__,
        )
        LOGGER.exception("Portfolio analytics curve scenario prepare failed")
        return PortfolioCurveScenarioRunResponse(
            status="error",
            request_hash=None,
            total_base_price=None,
            total_scenario_price=None,
            resolution=_blocked_curve_resolution(str(exc)),
            frames={
                "pricing_errors": _error_frame(
                    "portfolioAnalyticsCurveScenarioPrepare",
                    exc,
                ).model_dump(mode="json", by_alias=True)
            },
        )


@router.post(
    "/curve-scenario/source-frame",
    response_model=TabularFrameResponse,
    operation_id="curveScenarioPositionSourceFrame",
)
def curve_scenario_source_frame(
    request: CurveScenarioRequest,
) -> TabularFrameResponse:
    return _curve_frame(
        "curveScenarioPositionSourceFrame",
        request,
        "source_frame",
    )


@router.post(
    "/curve-scenario/valuation-inputs",
    response_model=TabularFrameResponse,
    operation_id="curveScenarioValuationInputsFrame",
)
def curve_scenario_valuation_inputs(
    request: CurveScenarioRequest,
) -> TabularFrameResponse:
    return _curve_frame(
        "curveScenarioValuationInputsFrame",
        request,
        "valuation_inputs",
    )


@router.post(
    "/curve-scenario/requirements",
    response_model=TabularFrameResponse,
    operation_id="curveRequirementsFrame",
)
def curve_requirements(request: CurveScenarioRequest) -> TabularFrameResponse:
    return _curve_frame("curveRequirementsFrame", request, "curve_requirements")


@router.post(
    "/curve-scenario/base-nodes",
    response_model=TabularFrameResponse,
    operation_id="curveBaseNodesFrame",
)
def curve_base_nodes(request: CurveScenarioRequest) -> TabularFrameResponse:
    return _curve_frame("curveBaseNodesFrame", request, "base_curve_nodes")


@router.post(
    "/curve-scenario/bumped-nodes",
    response_model=TabularFrameResponse,
    operation_id="curveBumpedNodesFrame",
)
def curve_bumped_nodes(request: CurveScenarioRequest) -> TabularFrameResponse:
    return _curve_frame("curveBumpedNodesFrame", request, "bumped_curve_nodes")


@router.post(
    "/curve-scenario/par-curve",
    response_model=TabularFrameResponse,
    operation_id="curveYieldPointsFrame",
)
def curve_yield_points(request: CurveScenarioRequest) -> TabularFrameResponse:
    return _curve_frame("curveYieldPointsFrame", request, "par_curve_points")


@router.post(
    "/curve-scenario/effective-dates",
    response_model=TabularFrameResponse,
    operation_id="curveEffectiveDatesFrame",
)
def curve_effective_dates(request: CurveScenarioRequest) -> TabularFrameResponse:
    return _curve_frame("curveEffectiveDatesFrame", request, "effective_curve_dates")


@router.post(
    "/curve-scenario/base-price-breakdown",
    response_model=TabularFrameResponse,
    operation_id="curveScenarioBasePriceBreakdownFrame",
)
def curve_scenario_base_price_breakdown(
    request: CurveScenarioRequest,
) -> TabularFrameResponse:
    return _curve_frame(
        "curveScenarioBasePriceBreakdownFrame",
        request,
        "price_breakdown",
    )


@router.post(
    "/curve-scenario/price-breakdown",
    response_model=TabularFrameResponse,
    operation_id="curveScenarioPriceBreakdownFrame",
)
def curve_scenario_price_breakdown(
    request: CurveScenarioRequest,
) -> TabularFrameResponse:
    return _curve_frame(
        "curveScenarioPriceBreakdownFrame",
        request,
        "scenario_price_breakdown",
    )


@router.post(
    "/curve-scenario/analytics-lines",
    response_model=TabularFrameResponse,
    operation_id="curveScenarioAnalyticsLinesFrame",
)
def curve_scenario_analytics_lines(
    request: CurveScenarioRequest,
) -> TabularFrameResponse:
    return _curve_frame(
        "curveScenarioAnalyticsLinesFrame",
        request,
        "analytics_lines",
    )


@router.post(
    "/curve-scenario/analytics-totals",
    response_model=TabularFrameResponse,
    operation_id="curveScenarioAnalyticsTotalsFrame",
)
def curve_scenario_analytics_totals(
    request: CurveScenarioRequest,
) -> TabularFrameResponse:
    return _curve_frame(
        "curveScenarioAnalyticsTotalsFrame",
        request,
        "analytics_totals",
    )


@router.post(
    "/curve-scenario/cashflows",
    response_model=TabularFrameResponse,
    operation_id="curveScenarioCashflowsFrame",
)
def curve_scenario_cashflows(request: CurveScenarioRequest) -> TabularFrameResponse:
    return _curve_frame("curveScenarioCashflowsFrame", request, "cashflows")


@router.post(
    "/curve-scenario/carry-impacts",
    response_model=TabularFrameResponse,
    operation_id="curveScenarioCarryImpactsFrame",
)
def curve_scenario_carry_impacts(
    request: CurveScenarioRequest,
) -> TabularFrameResponse:
    return _curve_frame(
        "curveScenarioCarryImpactsFrame",
        request,
        "carry_impacts",
    )


@router.post(
    "/curve-scenario/errors",
    response_model=TabularFrameResponse,
    operation_id="curveScenarioPricingErrorsFrame",
)
def curve_scenario_errors(request: CurveScenarioRequest) -> TabularFrameResponse:
    return _curve_frame("curveScenarioPricingErrorsFrame", request, "pricing_errors")


def _require_markets_runtime_for_route(
    *,
    pricing: bool = True,
    timeout: float = REQUEST_RUNTIME_TIMEOUT,
) -> Any:
    try:
        requirement = require_markets_runtime if pricing else require_core_markets_runtime
        return requirement(timeout=timeout)
    except MarketsRuntimeStarting as exc:
        raise HTTPException(
            status_code=503,
            detail=str(exc),
            headers={"Retry-After": str(RUNTIME_RETRY_AFTER_SECONDS)},
        ) from exc
    except MarketsRuntimeFailed as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


def _call_frame(
    operation_id: str,
    fn: Callable[[], TabularFrameResponse],
    *,
    runtime: RuntimeStage | None,
) -> TabularFrameResponse:
    """Build one frame, after the local Markets runtime stage it still needs, if any.

    ``None``: Markets API only. ``"core"``: also reads asset names and tickers or a large
    values request on the core runtime. ``"pricing"``: a route that keeps its pre-ADR 0047
    path, with its row calls on the attached runtime.
    """

    try:
        if runtime is not None:
            _require_markets_runtime_for_route(pricing=runtime == "pricing")
        if runtime == "pricing":
            with runtime_row_calls():
                return fn()
        return fn()
    except HTTPException:
        raise
    except Exception as exc:
        LOGGER.exception("Portfolio analytics frame request failed: %s", operation_id)
        return _error_frame(operation_id, exc)


def _values_runtime(value_row_limit: int) -> RuntimeStage | None:
    """The runtime a values request needs: none within the Markets values frame's limit."""

    return "core" if int(value_row_limit) > snapshot.MARKETS_VALUES_FRAME_LIMIT else None


def _search_portfolio_groups(
    *,
    query: str,
    limit: int,
    operation_id: str,
) -> TabularFrameResponse:
    try:
        return groups.groups_frame(
            groups.search_groups(query, limit=limit),
            operation_id=operation_id,
        )
    except Exception as exc:
        LOGGER.exception("Portfolio group search failed: %s", operation_id)
        return _error_frame(operation_id, exc)


def _call_group_frame(
    operation_id: str,
    fn: Callable[[], TabularFrameResponse],
) -> TabularFrameResponse:
    """Run a group-only frame without waking the analytics runtime."""

    try:
        return fn()
    except Exception as exc:
        LOGGER.exception("Portfolio group frame request failed: %s", operation_id)
        return _error_frame(operation_id, exc)


def _curve_frame(
    operation_id: str,
    request: CurveScenarioRequest,
    frame_key: str,
) -> TabularFrameResponse:
    scenario_fn = (
        curve_controller.prepare_curve_scenario
        if frame_key in _PREPARE_FRAME_KEYS
        else curve_controller.run_curve_scenario
    )
    return _call_frame(
        operation_id,
        lambda: curve_controller.result_frames(
            scenario_fn(
                **_curve_kwargs(
                    request,
                    include_valuation_inputs=(
                        frame_key == "valuation_inputs"
                        if scenario_fn is curve_controller.prepare_curve_scenario
                        else None
                    ),
                )
            )
        )[frame_key],
        runtime="pricing",
    )


def _curve_kwargs(
    request: CurveScenarioRequest,
    *,
    include_valuation_inputs: bool | None = None,
) -> dict[str, Any]:
    kwargs = request.curve_kwargs()
    kwargs["market_data_set"] = curve_controller.validate_market_data_set_key(
        kwargs.get("market_data_set")
    )
    if include_valuation_inputs is not None:
        kwargs["include_valuation_inputs"] = include_valuation_inputs
    return kwargs


_DEFAULT_PREPARE_FRAME_KEYS = {
    "curve_universe",
    "curve_requirements",
    "base_curve_nodes",
    "bumped_curve_nodes",
    "par_curve_points",
    "effective_curve_dates",
    "pricing_errors",
}


_PREPARE_FRAME_KEYS = {
    "source_frame",
    "valuation_inputs",
    "curve_requirements",
    "curve_universe",
    "base_curve_nodes",
    "bumped_curve_nodes",
    "par_curve_points",
    "effective_curve_dates",
    "pricing_errors",
}


def _prepare_response_frame_keys(request: CurveScenarioRequest) -> set[str]:
    requested = set(request.sections or ())
    if not requested:
        return set(_DEFAULT_PREPARE_FRAME_KEYS)
    return requested & _PREPARE_FRAME_KEYS


def _error_frame(operation_id: str, exc: Exception) -> TabularFrameResponse:
    traceback_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    return dataframe_to_tabular_frame(
        pd.DataFrame(
            [
                {
                    "stage": operation_id,
                    "exception_type": type(exc).__name__,
                    "message": str(exc),
                    "traceback": traceback_text,
                    "severity": "error",
                }
            ]
        ),
        frame_id="portfolio_analytics.error",
        operation_id=operation_id,
        status="error",
        error=str(exc),
    )


def _dump_frames(frames: dict[str, TabularFrameResponse]) -> dict[str, dict[str, Any]]:
    return {
        key: frame.model_dump(mode="json", by_alias=True, exclude_none=True)
        for key, frame in frames.items()
    }


def _curve_resolution_summary(
    result: curve_controller.CurveScenarioServiceResult,
) -> CurveResolutionSummary:
    source_position_count = len(result.source_frame.index)
    requirement_count = len(result.curve_requirements.index)
    curve_universe = result.curve_universe
    if "status" in curve_universe.columns:
        curve_status = curve_universe["status"].fillna("").astype(str).str.lower()
        ready_curve_rows = curve_universe.loc[curve_status.eq("ready")]
        curve_error_count = int((~curve_status.eq("ready")).sum())
    else:
        ready_curve_rows = curve_universe
        curve_error_count = 0
    resolved_curve_count = (
        int(ready_curve_rows["curve_identifier"].dropna().nunique())
        if "curve_identifier" in ready_curve_rows.columns
        else 0
    )
    unresolved_requirement_count = (
        int((result.curve_requirements["status"].fillna("") != "ready").sum())
        if "status" in result.curve_requirements.columns
        else 0
    )
    severities = [str(error.get("severity") or "error").lower() for error in result.errors]
    error_count = sum(severity != "warning" for severity in severities) + curve_error_count
    warning_count = sum(severity == "warning" for severity in severities)
    primary_error = next(
        (
            str(error.get("message") or "").strip()
            for error in result.errors
            if str(error.get("severity") or "error").lower() != "warning"
            and str(error.get("message") or "").strip()
        ),
        "",
    )

    if resolved_curve_count:
        state = "partial" if error_count or unresolved_requirement_count else "ready"
        message = (
            (
                "Some registered curves could not be resolved; available construction nodes "
                "remain usable."
                if curve_error_count
                else "Some portfolio curve requirements could not be resolved."
            )
            if state == "partial"
            else "Portfolio and supplemental curves resolved successfully."
        )
    elif error_count or requirement_count:
        state = "blocked"
        message = primary_error or (
            "Portfolio curve requirements were found but no runtime curve could be resolved."
        )
    else:
        state = "not_required"
        message = (
            "The selected positions do not require a pricing curve. "
            "Registered curves can still be added as supplemental analysis curves."
        )

    return CurveResolutionSummary(
        state=state,
        source_position_count=source_position_count,
        requirement_count=requirement_count,
        resolved_curve_count=resolved_curve_count,
        unresolved_requirement_count=unresolved_requirement_count,
        error_count=error_count,
        warning_count=warning_count,
        message=message,
    )


def _blocked_curve_resolution(message: str) -> CurveResolutionSummary:
    return CurveResolutionSummary(
        state="blocked",
        error_count=1,
        message=message or "Curve resolution failed.",
    )
