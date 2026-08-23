"""Tests for the bounded canonical asset-to-portfolio holders lookup."""

from __future__ import annotations

import datetime as dt
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.app.contracts.portfolio_analytics.holdings import (  # noqa: E402
    PortfolioHoldersRequest,
    PortfolioHoldersResponse,
)
from api.app.main import app  # noqa: E402
from api.app.routers import (  # noqa: E402
    portfolio_analytics_holdings as portfolio_holdings_router,
)
from api.app.services.portfolio_analytics import (  # noqa: E402
    holdings as portfolio_holdings_service,
)

ASSET_A = uuid.UUID("11111111-1111-4111-8111-111111111111")
ASSET_B = uuid.UUID("22222222-2222-4222-8222-222222222222")
PORTFOLIO_A = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
PORTFOLIO_B = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
GROUP_A = uuid.UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
GROUP_B = uuid.UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd")


def test_lookup_uses_one_latest_snapshot_query_and_normalizes_groups() -> None:
    calls: list[tuple[Any, list[type[Any]]]] = []

    def executor(statement: Any, models: list[type[Any]]) -> list[dict[str, Any]]:
        calls.append((statement, models))
        return [
            _row(PORTFOLIO_A, "Portfolio A", 0.125, GROUP_A, "Government Funds"),
            _row(PORTFOLIO_A, "Portfolio A", 0.125, GROUP_B, "Long Duration"),
            _row(PORTFOLIO_B, "Portfolio B", -0.02, None, None),
        ]

    response = portfolio_holdings_service.portfolio_holders_by_asset_uids(
        [ASSET_A, ASSET_B],
        executor=executor,
    )

    assert len(calls) == 1
    sql = str(calls[0][0]).lower()
    assert "candidate_portfolios" in sql
    assert "latest_snapshots" in sql
    assert "max(" in sql
    assert "weight is not null" in sql
    assert response.requested_asset_count == 2
    assert response.matched_asset_count == 1
    assert response.portfolio_count == 2
    assert len(response.holdings) == 2
    assert response.holdings[0].side == "long"
    assert [group.display_name for group in response.holdings[0].groups] == [
        "Government Funds",
        "Long Duration",
    ]
    assert response.holdings[1].side == "short"
    assert response.holdings[1].groups == []


def test_request_deduplicates_canonical_asset_uids() -> None:
    request = PortfolioHoldersRequest(asset_uids=[ASSET_A, ASSET_A, ASSET_B])

    assert request.asset_uids == [ASSET_A, ASSET_B]


def test_lookup_rejects_an_oversized_result(monkeypatch) -> None:
    monkeypatch.setattr(portfolio_holdings_service, "MAX_HOLDER_QUERY_ROWS", 1)

    with pytest.raises(
        portfolio_holdings_service.PortfolioHolderResultTooLarge,
        match="Narrow the Bond Comparison result",
    ):
        portfolio_holdings_service.portfolio_holders_by_asset_uids(
            [ASSET_A],
            executor=lambda *_: [
                _row(PORTFOLIO_A, "Portfolio A", 0.1, None, None),
                _row(PORTFOLIO_B, "Portfolio B", 0.2, None, None),
            ],
        )


def test_route_is_typed_and_waits_for_core_runtime(monkeypatch) -> None:
    runtime_calls: list[int] = []
    response = PortfolioHoldersResponse(
        requested_asset_count=1,
        matched_asset_count=0,
        portfolio_count=0,
        holdings=[],
    )
    monkeypatch.setattr(
        portfolio_holdings_router,
        "require_core_markets_runtime",
        lambda: runtime_calls.append(1),
    )
    monkeypatch.setattr(
        portfolio_holdings_router,
        "portfolio_holders_by_asset_uids",
        lambda _asset_uids: response,
    )
    test_app = FastAPI()
    test_app.include_router(portfolio_holdings_router.router)

    with TestClient(test_app) as client:
        api_response = client.post(
            "/workspace/portfolio-analytics/holdings/by-assets",
            json={"asset_uids": [str(ASSET_A)]},
        )

    assert api_response.status_code == 200
    assert api_response.json()["requested_asset_count"] == 1
    assert runtime_calls == [1]


def test_openapi_operation_is_registered() -> None:
    operation = app.openapi()["paths"]["/workspace/portfolio-analytics/holdings/by-assets"]["post"]

    assert operation["operationId"] == "portfolioHoldersByAssets"


def _row(
    portfolio_uid: uuid.UUID,
    portfolio_identifier: str,
    weight: float,
    group_uid: uuid.UUID | None,
    group_name: str | None,
) -> dict[str, Any]:
    return {
        "asset_uid": ASSET_A,
        "asset_identifier": "91_TLEVISA_17",
        "portfolio_uid": portfolio_uid,
        "portfolio_identifier": portfolio_identifier,
        "weight": weight,
        "weights_at": dt.datetime(2026, 7, 17, tzinfo=dt.UTC),
        "group_uid": group_uid,
        "group_name": group_name,
    }
