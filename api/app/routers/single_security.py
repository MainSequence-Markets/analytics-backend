"""Workspace routes for Single Security valuation and scenarios.

Valuation builds a pricing context from Markets curves, curve observations and fixings,
which the Markets API cannot serve as one valuation context yet, and Valmer quotes, which
come from the Valmer data API. These routes therefore still need the attached Markets runtime
and run their row calls on it (``runtime_row_calls``), as before ms-markets ADR 0047.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Body
from fastapi.concurrency import run_in_threadpool

from api.app.contracts.single_security import (
    SingleSecurityAnalysisResponse,
    SingleSecurityCurveScenarioRequest,
    SingleSecurityValuationRequest,
)
from api.app.dependencies import require_markets_runtime
from api.app.services.single_security import valuation
from api.app.transport.frames import dump_frames, exception_frame
from src.marketsanalytics.platform.markets_api import runtime_row_calls

router = APIRouter(prefix="/workspace/single-security", tags=["single-security"])


@router.post(
    "/valuation/run",
    response_model=SingleSecurityAnalysisResponse,
    operation_id="singleSecurityValuationRun",
    summary="Value one fixed-income security",
    description=(
        "Resolve one security, its market fields, pricing model, valuation analytics, "
        "and cashflows without exposing Python or QuantLib objects to the client."
    ),
)
async def single_security_valuation_run(
    request: Annotated[
        SingleSecurityValuationRequest,
        Body(description="Single-security valuation inputs."),
    ],
) -> SingleSecurityAnalysisResponse:
    return await run_in_threadpool(_run_single_security, request, None)


@router.post(
    "/curve-scenario/run",
    response_model=SingleSecurityAnalysisResponse,
    operation_id="singleSecurityCurveScenarioRun",
    summary="Value one fixed-income security under a curve scenario",
    description="Run base valuation and a parallel curve scenario for one security.",
)
async def single_security_curve_scenario_run(
    request: Annotated[
        SingleSecurityCurveScenarioRequest,
        Body(description="Single-security valuation and parallel curve-shock inputs."),
    ],
) -> SingleSecurityAnalysisResponse:
    return await run_in_threadpool(
        _run_single_security,
        request,
        request.parallel_bp,
    )


def _run_single_security(
    request: SingleSecurityValuationRequest,
    parallel_bp: float | None,
) -> SingleSecurityAnalysisResponse:
    try:
        require_markets_runtime()
        with runtime_row_calls():
            outputs = valuation.run_single_security_analysis(
                asset_identifier=request.asset_identifier,
                target_notional=request.target_notional,
                valuation_date=request.valuation_date,
                market_data_set=request.market_data_set,
                parallel_bp=parallel_bp,
            )
        status = "ready" if outputs.get("total_base_price") is not None else "error"
        return SingleSecurityAnalysisResponse(
            status=status,
            total_base_price=outputs.get("total_base_price"),
            dirty_price_units_preview=outputs.get("dirty_price_units_preview"),
            asset_detail=outputs.get("asset_detail", {}),
            pricing_detail=outputs.get("pricing_detail", {}),
            frames=dump_frames(valuation.result_frames(outputs)),
        )
    except Exception as exc:
        return SingleSecurityAnalysisResponse(
            status="error",
            frames={
                "pricing_errors": exception_frame(
                    operation_id="singleSecurityAnalysis",
                    frame_id="single_security.error",
                    exception=exc,
                )
            },
        )
