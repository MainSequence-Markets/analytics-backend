"""Focused tests for CETE relative value against the F-TIIE discount curve."""

from __future__ import annotations

import datetime as dt
import importlib
import math
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from conftest import tabular_frame
from fastapi import FastAPI
from fastapi.testclient import TestClient
from msm_pricing.utils import to_ql_date

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.app.contracts.fixed_income_analytics import (  # noqa: E402
    CeteRelativeValueRequest,
    CeteRelativeValueResponse,
)
from api.app.main import app  # noqa: E402
from api.app.routers import (  # noqa: E402
    fixed_income_analytics as fixed_income_router,
)
from api.app.transport.tabular import (  # noqa: E402
    dataframe_to_tabular_frame,
)

cete_rv_service = importlib.import_module(  # noqa: E402
    "api.app.services.fixed_income_analytics.cete_relative_value"
)

from src.marketsanalytics.fixed_income.cete_relative_value import (  # noqa: E402
    CeteRelativeValueDataError,
    build_cete_relative_value,
)
from src.marketsanalytics.local_ms_markets.overnight_indexes import (  # noqa: E402
    resolve_overnight_index,
)


def test_cete_rv_uses_observed_yield_minus_exact_maturity_fttiie_fair_yield() -> None:
    valuation_date = dt.date(2026, 7, 18)
    curve_points = pd.DataFrame(
        [
            _curve_point(valuation_date, 100, discount_factor=0.9783, fair_yield=0.0800),
            _curve_point(valuation_date, 200, discount_factor=0.9524, fair_yield=0.0900),
        ]
    )
    cetes = pd.DataFrame(
        [
            _cete("BI_CHEAP", valuation_date, 100, source_yield=8.25),
            _cete("BI_RICH", valuation_date, 200, source_yield=8.80),
            _cete("BI_OUTSIDE", valuation_date, 300, source_yield=9.50),
        ]
    )

    analysis = build_cete_relative_value(
        cetes,
        curve_points,
        valuation_date=valuation_date,
        curve_identifier="VALMER_TIIE_OVERNIGHT",
    )
    rows = analysis.cete_relative_value.set_index("asset_identifier")

    assert rows.loc["BI_CHEAP", "fttiie_fair_yield_percent"] == pytest.approx(8.0)
    assert rows.loc["BI_CHEAP", "rv_bp"] == pytest.approx(25.0)
    assert rows.loc["BI_CHEAP", "relative_value"] == "cheap"
    assert rows.loc["BI_RICH", "rv_bp"] == pytest.approx(-20.0)
    assert rows.loc["BI_RICH", "relative_value"] == "rich"
    assert rows.loc["BI_OUTSIDE", "status"] == "outside_curve_range"
    assert pd.isna(rows.loc["BI_OUTSIDE", "rv_bp"])

    summary = analysis.summary.iloc[0]
    assert summary["available_cete_count"] == 3
    assert summary["ranked_cete_count"] == 2
    assert summary["outside_curve_count"] == 1
    assert summary["largest_cheap_identifier"] == "BI_CHEAP"
    assert summary["largest_rich_identifier"] == "BI_RICH"


def test_cete_rv_discount_factor_visuals_respect_sdk_decimal_limit() -> None:
    valuation_date = dt.date(2026, 7, 18)
    analysis = build_cete_relative_value(
        pd.DataFrame([_cete("BI", valuation_date, 91, source_yield=8.25)]),
        pd.DataFrame(
            [_curve_point(valuation_date, 91, discount_factor=0.98, fair_yield=0.08)]
        ),
        valuation_date=valuation_date,
        curve_identifier="VALMER_TIIE_OVERNIGHT",
    )

    curve_payload = cete_rv_service._curve_nodes_frame(
        analysis,
        source_context={},
    ).model_dump(mode="json", by_alias=True)
    results_payload = cete_rv_service._cete_relative_value_frame(
        analysis,
        source_context={},
    ).model_dump(mode="json", by_alias=True)

    curve_visuals = curve_payload["meta"]["tableVisuals"]["columns"]
    result_visuals = results_payload["meta"]["tableVisuals"]["columns"]
    assert curve_visuals["discount_factor"]["decimals"] == 6
    assert result_visuals["fttiie_discount_factor"]["decimals"] == 6


def test_cete_rv_does_not_use_dirty_price_to_derive_a_second_zero_curve() -> None:
    valuation_date = dt.date(2026, 7, 18)
    point = _curve_point(
        valuation_date,
        91,
        discount_factor=0.98,
        fair_yield=0.081,
    )
    cetes = pd.DataFrame(
        [
            {
                **_cete("BI", valuation_date, 91, source_yield=8.35),
                "dirty_price": 1.0,
            }
        ]
    )

    row = build_cete_relative_value(
        cetes,
        pd.DataFrame([point]),
        valuation_date=valuation_date,
        curve_identifier="VALMER_TIIE_OVERNIGHT",
    ).cete_relative_value.iloc[0]

    assert row["cete_yield_percent"] == pytest.approx(8.35)
    assert row["fttiie_fair_yield_percent"] == pytest.approx(8.10)
    assert row["rv_bp"] == pytest.approx(25.0)


def test_cete_rv_rejects_conflicting_fttiie_evaluations_at_one_maturity() -> None:
    valuation_date = dt.date(2026, 7, 18)
    with pytest.raises(CeteRelativeValueDataError, match="conflicting evaluations"):
        build_cete_relative_value(
            pd.DataFrame([_cete("BI", valuation_date, 91, source_yield=8.0)]),
            pd.DataFrame(
                [
                    _curve_point(
                        valuation_date,
                        91,
                        discount_factor=0.98,
                        fair_yield=0.08,
                    ),
                    _curve_point(
                        valuation_date,
                        91,
                        discount_factor=0.97,
                        fair_yield=0.09,
                    ),
                ]
            ),
            valuation_date=valuation_date,
            curve_identifier="VALMER_TIIE_OVERNIGHT",
        )


def test_fttiie_curve_points_use_forward_discounts_and_cete_simple_yield() -> None:
    valuation_date = dt.date(2026, 6, 30)
    effective_time = dt.datetime(2026, 6, 29, tzinfo=dt.UTC)
    handle = _FlatDiscountHandle(reference_date=effective_time.date(), rate=0.08, max_days=365)
    cetes = pd.DataFrame(
        [
            _cete("BI_28", valuation_date, 28, source_yield=8.2),
            _cete("BI_91", valuation_date, 91, source_yield=8.3),
            _cete("BI_OUTSIDE", valuation_date, 400, source_yield=9.0),
        ]
    )

    points = cete_rv_service._fttiie_curve_points(
        cetes,
        curve_handle=handle,
        observation={
            "nodes": [
                {"days_to_maturity": 29},
                {"days_to_maturity": 181},
                {"days_to_maturity": 366},
            ]
        },
        valuation_date=valuation_date,
        curve_effective_time=effective_time,
    ).set_index("maturity_date")

    maturity = valuation_date + dt.timedelta(days=91)
    expected_discount = math.exp(-0.08 * 91 / 360.0)
    expected_fair_yield = (1.0 / expected_discount - 1.0) * 360.0 / 91.0
    assert points.loc[maturity, "discount_factor"] == pytest.approx(expected_discount)
    assert points.loc[maturity, "fttiie_fair_yield_decimal"] == pytest.approx(expected_fair_yield)
    assert valuation_date + dt.timedelta(days=400) not in points.index
    assert valuation_date + dt.timedelta(days=180) in points.index


def test_fttiie_curve_handle_uses_the_market_convention_overnight_index(monkeypatch) -> None:
    cete_rv_service._clear_curve_handle_cache()
    curve = SimpleNamespace(uid="curve-uid")
    details = SimpleNamespace(curve_uid="curve-uid")
    built_handle = object()
    captured: dict[str, object] = {}
    build_calls: list[int] = []
    monkeypatch.setattr(
        cete_rv_service.Curve,
        "get_by_unique_identifier",
        lambda identifier: curve,
    )
    monkeypatch.setattr(
        cete_rv_service.CurveBuildingDetails,
        "get_by_curve_uid",
        lambda uid: details,
    )

    def build(**kwargs):
        build_calls.append(1)
        captured.update(kwargs)
        return built_handle

    monkeypatch.setattr(cete_rv_service, "build_curve_handle_from_observation", build)
    observation = {"nodes": [{"days_to_maturity": 28, "zero": 0.08}]}
    effective = dt.datetime(2026, 6, 30, tzinfo=dt.UTC)

    first = cete_rv_service._build_fttiie_curve_handle(
        observation,
        curve_effective_time=effective,
    )
    second = cete_rv_service._build_fttiie_curve_handle(
        observation,
        curve_effective_time=effective,
    )

    assert first is built_handle
    assert second is built_handle
    assert build_calls == [1]
    assert captured["curve"] is curve
    assert captured["building_details"] is details
    assert captured["observation"] is observation
    assert captured["effective_curve_date"] == effective
    assert captured["overnight_index_resolver"] is resolve_overnight_index
    cete_rv_service._clear_curve_handle_cache()


def test_latest_default_uses_latest_valmer_snapshot_not_after_curve(monkeypatch) -> None:
    available = [
        dt.datetime(2026, 7, 18, tzinfo=dt.UTC),
        dt.datetime(2026, 7, 17, tzinfo=dt.UTC),
        dt.datetime(2026, 6, 30, tzinfo=dt.UTC),
    ]
    monkeypatch.setattr(cete_rv_service.bonds, "valuation_times", lambda: available)

    selected = cete_rv_service._resolve_valuation_time(
        requested_date=None,
        latest_curve_time=dt.datetime(2026, 7, 17, 16, tzinfo=dt.UTC),
    )

    assert selected == dt.datetime(2026, 7, 17, tzinfo=dt.UTC)


def test_duplicate_cete_requests_reuse_one_short_lived_response(monkeypatch) -> None:
    cete_rv_service._clear_response_cache()
    empty = dataframe_to_tabular_frame(
        pd.DataFrame(),
        frame_id="fixed_income_analytics.cete_relative_value.empty.cache",
        operation_id="debtAnalysisCeteRelativeValueEmptyCache",
    )
    response = CeteRelativeValueResponse(
        valuation_date=dt.date(2026, 7, 17),
        curve_effective_date=dt.date(2026, 7, 17),
        curve_identifier="VALMER_TIIE_OVERNIGHT",
        curve_nodes=empty,
        cete_relative_value=empty,
        summary=empty,
        source_status=empty,
    )
    calls: list[int] = []

    def compute(request):
        calls.append(1)
        return response

    monkeypatch.setattr(cete_rv_service, "_compute_cete_relative_value", compute)
    request = CeteRelativeValueRequest()

    assert cete_rv_service.cete_relative_value(request) is response
    assert cete_rv_service.cete_relative_value(request) is response
    assert calls == [1]
    cete_rv_service._clear_response_cache()


def test_cete_rv_route_is_typed_and_waits_once_for_pricing_runtime(monkeypatch) -> None:
    calls: list[int] = []
    empty = dataframe_to_tabular_frame(
        pd.DataFrame(),
        frame_id="fixed_income_analytics.cete_relative_value.empty",
        operation_id="debtAnalysisCeteRelativeValueEmpty",
    )
    response = CeteRelativeValueResponse(
        valuation_date=dt.date(2026, 7, 17),
        curve_effective_date=dt.date(2026, 7, 17),
        curve_identifier="VALMER_TIIE_OVERNIGHT",
        curve_nodes=empty,
        cete_relative_value=empty,
        summary=empty,
        source_status=empty,
    )
    monkeypatch.setattr(fixed_income_router, "require_markets_runtime", lambda: calls.append(1))
    monkeypatch.setattr(fixed_income_router, "cete_relative_value", lambda request: response)
    test_app = FastAPI()
    test_app.include_router(fixed_income_router.router)

    with TestClient(test_app) as client:
        api_response = client.post(
            "/workspace/fixed-income-analytics/cete-relative-value",
            json={"provider": "valmer", "market_data_set": "default"},
        )

    assert api_response.status_code == 200
    assert api_response.json()["curve_identifier"] == "VALMER_TIIE_OVERNIGHT"
    assert calls == [1]


def test_cete_rv_openapi_operation_is_registered() -> None:
    operation = app.openapi()["paths"]["/workspace/fixed-income-analytics/cete-relative-value"][
        "post"
    ]
    assert operation["operationId"] == "fixedIncomeAnalyticsCeteRelativeValue"


def test_cete_snapshot_is_a_bounded_type_bi_bond_snapshot(valmer_data_api) -> None:
    valmer_data_api.on(
        "POST",
        "/api/v1/bonds/snapshot/",
        tabular_frame(
            [
                {
                    "asset_uid": "asset-1",
                    "asset_identifier": "BI_CETES_261015",
                    "series": "261015",
                    "full_name": "CETES 261015",
                    "maturity_date": "2026-10-15",
                    "yield_rate": 7.1,
                    "clean_price": 98.4,
                    "dirty_price": 98.4,
                    "liquidity": 1.0,
                    "time_index": "2026-07-17T23:59:59Z",
                }
            ]
        ),
    )
    valuation_time = dt.datetime(2026, 7, 17, 23, 59, 59, tzinfo=dt.UTC)

    rows = cete_rv_service._current_cetes(valuation_time=valuation_time)

    (call,) = valmer_data_api.calls
    assert call["path"] == "/api/v1/bonds/snapshot/"
    assert call["json"] == {
        "valuation_date": "2026-07-17",
        "security_types": ["BI"],
        "detail_columns": ["series", "full_name", "maturity_date"],
        "vector_columns": ["yield_rate", "clean_price", "dirty_price", "liquidity"],
        "require_yield": True,
        "require_future_maturity": True,
        "order_by": "maturity",
        "limit": 500,
        "offset": 0,
    }
    assert tuple(rows[0]) == (
        "asset_identifier",
        "series",
        "name",
        "maturity_date",
        "yield_rate",
        "clean_price",
        "dirty_price",
        "liquidity",
        "valuation_date",
    )
    assert rows[0]["valuation_date"] == "2026-07-17T23:59:59Z"


def test_an_empty_cete_snapshot_has_no_rows(valmer_data_api) -> None:
    valmer_data_api.on("POST", "/api/v1/bonds/snapshot/", tabular_frame([]))

    rows = cete_rv_service._current_cetes(
        valuation_time=dt.datetime(2026, 7, 17, tzinfo=dt.UTC)
    )

    assert rows == []


class _FlatDiscountHandle:
    def __init__(self, *, reference_date: dt.date, rate: float, max_days: int) -> None:
        self.reference_date = reference_date
        self.rate = rate
        self.maximum_date = reference_date + dt.timedelta(days=max_days)

    def maxDate(self):
        return to_ql_date(self.maximum_date)

    def discount(self, value) -> float:
        date = dt.date(value.year(), value.month(), value.dayOfMonth())
        days = (date - self.reference_date).days
        return math.exp(-self.rate * days / 360.0)


def _curve_point(
    valuation_date: dt.date,
    days: int,
    *,
    discount_factor: float,
    fair_yield: float,
) -> dict[str, object]:
    return {
        "maturity_date": valuation_date + dt.timedelta(days=days),
        "days_to_maturity": days,
        "discount_factor": discount_factor,
        "fttiie_fair_yield_decimal": fair_yield,
        "valuation_date": valuation_date,
        "effective_curve_date": valuation_date,
    }


def _cete(
    identifier: str,
    valuation_date: dt.date,
    remaining_days: int,
    *,
    source_yield: float,
) -> dict[str, object]:
    return {
        "asset_identifier": identifier,
        "series": identifier,
        "name": identifier,
        "maturity_date": valuation_date + dt.timedelta(days=remaining_days),
        "yield_rate": source_yield,
        "clean_price": 98.0,
        "dirty_price": 98.1,
        "liquidity": 1.0,
    }
