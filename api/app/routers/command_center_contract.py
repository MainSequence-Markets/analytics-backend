"""Adapter-from-API discovery contract for Portfolio Analytics endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Request

from api.app.contracts.tabular_frame import CORE_TABULAR_FRAME_CONTRACT

router = APIRouter(tags=["command-center-contract"])

OPERATION_IDS = [
    "analyticsApiHealth",
    "searchPortfolioGroups",
    "selectedGroupsFrame",
    "selectedPortfoliosFrame",
    "latestWeightsFrame",
    "portfolioValuesFrame",
    "qualityCountsFrame",
    "weightsByTokenFrame",
    "maturityBucketsFrame",
    "missingMaturityRowsFrame",
    "rollingLeadersFrame",
    "correlationFrame",
    "pricingMarketDataSetsFrame",
    "curveScenarioPositionSourceFrame",
    "curveScenarioValuationInputsFrame",
    "curveRequirementsFrame",
    "curveBaseNodesFrame",
    "curveBumpedNodesFrame",
    "curveYieldPointsFrame",
    "curveEffectiveDatesFrame",
    "curveScenarioBasePriceBreakdownFrame",
    "curveScenarioPriceBreakdownFrame",
    "curveScenarioAnalyticsLinesFrame",
    "curveScenarioAnalyticsTotalsFrame",
    "curveScenarioCashflowsFrame",
    "curveScenarioLineImpactsFrame",
    "curveScenarioPortfolioImpactsFrame",
    "curveScenarioCarryImpactsFrame",
    "curveScenarioPricingErrorsFrame",
]


@router.get(
    "/.well-known/command-center/connection-contract",
    operation_id="portfolioAnalyticsConnectionContract",
)
def command_center_connection_contract(request: Request):
    openapi_url = str(request.base_url).rstrip("/") + "/openapi.json"
    return {
        "contractVersion": 1,
        "adapter": {
            "type": "adapter-from-api",
            "id": "analytics.workspace",
            "title": "Markets Analytics API",
            "description": (
                "Command Center contract for portfolio group selection, latest weights, "
                "portfolio values, analytics, valuation, and curve scenario frames."
            ),
        },
        "openapi": {"url": openapi_url, "version": "3.1.0"},
        "configVariables": [],
        "secretVariables": [],
        "availableOperations": [_health_operation(), *_query_operations()],
        "health": {
            "operationId": "analyticsApiHealth",
            "expectedStatus": 200,
            "timeoutMs": 5000,
        },
    }


def _health_operation() -> dict[str, object]:
    return {
        "operationId": "analyticsApiHealth",
        "method": "GET",
        "path": "/health",
        "kind": "resource",
        "capabilities": ["resource"],
        "label": "Markets Analytics API Health",
        "description": "Lightweight API health check.",
        "requiresTimeRange": False,
        "supportsVariables": False,
        "supportsMaxRows": False,
        "parameters": {"path": [], "query": [], "headers": []},
        "cache": {"policy": "disabled", "dedupeInFlight": False},
    }


def _query_operations():
    return [
        _post_operation(
            "searchPortfolioGroups",
            "Search Portfolio Groups",
            "/workspace/portfolio-analytics/groups/search",
            "PortfolioGroupSearchRequest",
        ),
        _post_operation(
            "selectedGroupsFrame",
            "Selected Groups",
            "/workspace/portfolio-analytics/selected-groups",
            "PortfolioSelectionRequest",
        ),
        _post_operation(
            "selectedPortfoliosFrame",
            "Selected Portfolios",
            "/workspace/portfolio-analytics/selected-portfolios",
            "PortfolioSelectionRequest",
        ),
        _post_operation(
            "latestWeightsFrame",
            "Latest Weights",
            "/workspace/portfolio-analytics/latest-weights",
            "PortfolioSelectionRequest",
        ),
        _post_operation(
            "portfolioValuesFrame",
            "Portfolio Values",
            "/workspace/portfolio-analytics/portfolio-values",
            "PortfolioSelectionRequest",
        ),
        _post_operation(
            "qualityCountsFrame",
            "Quality Counts",
            "/workspace/portfolio-analytics/quality-counts",
            "PortfolioSelectionRequest",
        ),
        _post_operation(
            "weightsByTokenFrame",
            "Weights By Token",
            "/workspace/portfolio-analytics/weights-by-token",
            "TokenExposureRequest",
        ),
        _post_operation(
            "maturityBucketsFrame",
            "Maturity Buckets",
            "/workspace/portfolio-analytics/maturity-buckets",
            "MaturityBucketsRequest",
        ),
        _post_operation(
            "missingMaturityRowsFrame",
            "Missing Maturity Rows",
            "/workspace/portfolio-analytics/missing-maturity-rows",
            "MaturityBucketsRequest",
        ),
        _post_operation(
            "rollingLeadersFrame",
            "Rolling Leaders",
            "/workspace/portfolio-analytics/rolling-leaders",
            "RollingLeadersRequest",
        ),
        _post_operation(
            "correlationFrame",
            "Correlation",
            "/workspace/portfolio-analytics/correlation",
            "CorrelationRequest",
        ),
        _post_operation(
            "pricingMarketDataSetsFrame",
            "Pricing Market Data Sets",
            "/workspace/portfolio-analytics/market-data-sets",
            "MarketDataSetListRequest",
        ),
        _post_operation(
            "curveScenarioPositionSourceFrame",
            "Curve Scenario Position Source",
            "/workspace/portfolio-analytics/curve-scenario/source-frame",
            "CurveScenarioRequest",
        ),
        _post_operation(
            "curveScenarioValuationInputsFrame",
            "Curve Scenario Valuation Inputs",
            "/workspace/portfolio-analytics/curve-scenario/valuation-inputs",
            "CurveScenarioRequest",
        ),
        _post_operation(
            "curveRequirementsFrame",
            "Curve Requirements",
            "/workspace/portfolio-analytics/curve-scenario/requirements",
            "CurveScenarioRequest",
        ),
        _post_operation(
            "curveBaseNodesFrame",
            "Curve Base Nodes",
            "/workspace/portfolio-analytics/curve-scenario/base-nodes",
            "CurveScenarioRequest",
        ),
        _post_operation(
            "curveBumpedNodesFrame",
            "Curve Bumped Nodes",
            "/workspace/portfolio-analytics/curve-scenario/bumped-nodes",
            "CurveScenarioRequest",
        ),
        _post_operation(
            "curveYieldPointsFrame",
            "Curve Yield Points",
            "/workspace/portfolio-analytics/curve-scenario/par-curve",
            "CurveScenarioRequest",
        ),
        _post_operation(
            "curveEffectiveDatesFrame",
            "Curve Effective Dates",
            "/workspace/portfolio-analytics/curve-scenario/effective-dates",
            "CurveScenarioRequest",
        ),
        _post_operation(
            "curveScenarioBasePriceBreakdownFrame",
            "Curve Scenario Base Price Breakdown",
            "/workspace/portfolio-analytics/curve-scenario/base-price-breakdown",
            "CurveScenarioRequest",
        ),
        _post_operation(
            "curveScenarioPriceBreakdownFrame",
            "Curve Scenario Price Breakdown",
            "/workspace/portfolio-analytics/curve-scenario/price-breakdown",
            "CurveScenarioRequest",
        ),
        _post_operation(
            "curveScenarioAnalyticsLinesFrame",
            "Curve Scenario Analytics Lines",
            "/workspace/portfolio-analytics/curve-scenario/analytics-lines",
            "CurveScenarioRequest",
        ),
        _post_operation(
            "curveScenarioAnalyticsTotalsFrame",
            "Curve Scenario Analytics Totals",
            "/workspace/portfolio-analytics/curve-scenario/analytics-totals",
            "CurveScenarioRequest",
        ),
        _post_operation(
            "curveScenarioCashflowsFrame",
            "Curve Scenario Cashflows",
            "/workspace/portfolio-analytics/curve-scenario/cashflows",
            "CurveScenarioRequest",
        ),
        _post_operation(
            "curveScenarioLineImpactsFrame",
            "Curve Scenario Line Impacts",
            "/workspace/portfolio-analytics/scenario/line-impacts",
            "CurveScenarioRequest",
        ),
        _post_operation(
            "curveScenarioPortfolioImpactsFrame",
            "Curve Scenario Portfolio Impacts",
            "/workspace/portfolio-analytics/scenario/portfolio-impacts",
            "CurveScenarioRequest",
        ),
        _post_operation(
            "curveScenarioCarryImpactsFrame",
            "Curve Scenario Carry Impacts",
            "/workspace/portfolio-analytics/curve-scenario/carry-impacts",
            "CurveScenarioRequest",
        ),
        _post_operation(
            "curveScenarioPricingErrorsFrame",
            "Curve Scenario Pricing Errors",
            "/workspace/portfolio-analytics/curve-scenario/errors",
            "CurveScenarioRequest",
        ),
    ]


def _post_operation(operation_id: str, label: str, path: str, schema_name: str):
    return {
        "operationId": operation_id,
        "method": "POST",
        "path": path,
        "kind": "query",
        "capabilities": ["query"],
        "label": label,
        "description": f"Return the {label.lower()} table as {CORE_TABULAR_FRAME_CONTRACT}.",
        "requiresTimeRange": False,
        "supportsVariables": True,
        "supportsMaxRows": True,
        "parameters": {"path": [], "query": [], "headers": []},
        "requestBody": {
            "required": True,
            "contentType": "application/json",
            "schema": {"$ref": f"#/components/schemas/{schema_name}"},
        },
        "responseContract": CORE_TABULAR_FRAME_CONTRACT,
        "responseModel": "TabularFrameResponse",
        "cache": {"policy": "disabled", "dedupeInFlight": False},
    }
