"""Offline tests for the Portfolio Competition API refactor."""

from __future__ import annotations

import datetime as dt
import logging
import os
import sys
import threading
import types
import uuid

import pandas as pd
import pytest
from pydantic import PrivateAttr
from valmer_connectors.queries import vector_quotes  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from msm_pricing.instruments.base_instrument import InstrumentModel  # noqa: E402

from api.app import (
    dependencies as api_dependencies,  # noqa: E402
)
from api.app.contracts.portfolio_analytics.api import (
    CurveScenarioRequest,  # noqa: E402
)
from api.app.routers import (
    portfolio_analytics as portfolio_router,  # noqa: E402
)
from api.app.routers.command_center_contract import (  # noqa: E402
    OPERATION_IDS,
    command_center_connection_contract,
)
from api.app.services.curve_analytics import (  # noqa: E402
    controller as curve_controller,
)
from api.app.services.portfolio_analytics import analytics  # noqa: E402
from api.app.services.portfolio_sources.mexico_fund_competition import (  # noqa: E402
    snapshot,  # noqa: E402
)
from api.app.services.valuation import analytics_tables  # noqa: E402
from api.app.transport.tabular import (  # noqa: E402
    dataframe_to_tabular_frame,
    datetime_visual,
    hidden,
    percent,
)
from src.marketsanalytics.curve_analytics import (
    scenarios as competition_curve_scenarios,  # noqa: E402
)
from src.marketsanalytics.local_ms_markets import (
    curve_data,  # noqa: E402
    curve_observations,  # noqa: E402
)
from src.marketsanalytics.local_ms_markets import (
    curve_scenarios as local_curve_scenarios,  # noqa: E402
)
from src.marketsanalytics.platform import runtime  # noqa: E402
from src.marketsanalytics.settings import VECTOR_IDENTIFIER  # noqa: E402


class ApiLoopInstrument(InstrumentModel):
    face_value: float
    benchmark_rate_index_uid: uuid.UUID
    unit_price: float = 101.0
    _z_spread_calls: list[dict[str, object]] = PrivateAttr(default_factory=list)
    _reset_calls: list[object] = PrivateAttr(default_factory=list)
    _market_data_sets: list[object] = PrivateAttr(default_factory=list)

    def _apply_market_data_set(self, market_data_set):
        self._market_data_sets.append(market_data_set)

    def z_spread(
        self,
        target_dirty_ccy: float,
        *,
        market_data_set=None,
        discount_curve=None,
    ) -> float:
        if self.valuation_date is None:
            raise ValueError("valuation date was not prepared")
        if market_data_set is None:
            raise ValueError("market_data_set was not propagated")
        if discount_curve is None:
            raise ValueError("discount_curve was not propagated")
        self._z_spread_calls.append(
            {
                "target_dirty_ccy": target_dirty_ccy,
                "market_data_set": market_data_set,
                "valuation_date": self.valuation_date,
            }
        )
        return 0.0

    def reset_curve(self, curve):
        if self.valuation_date is None:
            raise ValueError("valuation date was not prepared before reset_curve")
        self._reset_calls.append(curve)

    def price(self, *, market_data_set=None) -> float:
        if self.valuation_date is None:
            raise ValueError("valuation date was not prepared before price")
        if market_data_set is not None:
            self._market_data_sets.append(market_data_set)
        return self.unit_price

    def analytics(self, *, market_data_set=None) -> dict[str, float]:
        return {"duration": 1.5}

    def get_cashflows(self, *, market_data_set=None) -> dict[str, list[dict[str, object]]]:
        payment_date = (
            self.valuation_date or dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
        ) + dt.timedelta(days=30)
        return {"principal": [{"payment_date": payment_date, "amount": self.face_value}]}


class CurveWorkflowInstrument(InstrumentModel):
    """Fake bond that prices off the QuantLib curve handle it is reset with.

    Base and scenario positions must price from the handle they are reset with. The
    scenario handle is rebuilt from bumped input node yields, so a faithful fixture must
    price from the curve rather than from a label baked onto a placeholder handle.
    """

    face_value: float
    benchmark_rate_index_uid: uuid.UUID
    _curve: object = PrivateAttr(default=None)
    _z_spread_calls: list[dict[str, object]] = PrivateAttr(default_factory=list)
    _market_data_sets: list[object] = PrivateAttr(default_factory=list)

    def _apply_market_data_set(self, market_data_set):
        self._market_data_sets.append(market_data_set)

    def z_spread(
        self,
        target_dirty_ccy: float,
        *,
        market_data_set=None,
        discount_curve=None,
    ) -> float:
        if self.valuation_date is None:
            raise ValueError("valuation date was not prepared before z_spread")
        if market_data_set is None:
            raise ValueError("market_data_set was not propagated to z_spread")
        if discount_curve is None:
            raise ValueError("discount_curve was not reused for z_spread")
        self._z_spread_calls.append(
            {
                "target_dirty_ccy": target_dirty_ccy,
                "market_data_set": market_data_set,
                "valuation_date": self.valuation_date,
                "discount_curve_present": discount_curve is not None,
            }
        )
        return 0.0

    def reset_curve(self, curve):
        if self.valuation_date is None:
            raise ValueError("valuation date was not prepared before reset_curve")
        self._curve = curve

    def _horizon_date(self):
        import QuantLib as ql

        val = self.valuation_date
        return ql.Date(val.day, val.month, val.year) + 365

    def price(self, *, market_data_set=None) -> float:
        if self.valuation_date is None:
            raise ValueError("valuation date was not prepared before price")
        if market_data_set is not None:
            self._market_data_sets.append(market_data_set)
        if self._curve is None:
            return self.face_value
        return self.face_value * self._curve.discount(self._horizon_date())

    def analytics(self, *, market_data_set=None) -> dict[str, float]:
        return {"duration": 2.0}

    def get_cashflows(self, *, market_data_set=None) -> dict[str, list[dict[str, object]]]:
        # A fixed cashflow schedule: a node-yield bump changes NPV, not the projected
        # coupon amounts, so base and scenario carry are equal here.
        payment_date = (
            self.valuation_date or dt.datetime(2026, 6, 30, tzinfo=dt.UTC)
        ) + dt.timedelta(days=15)
        return {"coupon": [{"payment_date": payment_date, "amount": self.face_value}]}


def _patch_pricing_valuation_context(
    monkeypatch,
    *,
    index_uid: uuid.UUID,
    market_data_set_uid: uuid.UUID,
    curve_uid: uuid.UUID,
    curve_storage_uid: uuid.UUID,
    curve_row: object,
    curve_observation: dict[str, object],
    curve_building_details: object,
    valuation_dt: dt.datetime,
    curve_binding_uid: uuid.UUID | None = None,
    market_data_binding_calls: list[dict[str, object]] | None = None,
    curve_binding_calls: list[dict[str, object]] | None = None,
    historical_curve_calls: list[dict[str, object]] | None = None,
):
    """Patch the bulk APIs used by msm_pricing.PricingValuationContext."""

    from msm.api.indices import Index
    from msm_pricing.api.curve_building_details import CurveBuildingDetails
    from msm_pricing.api.curves import Curve
    from msm_pricing.api.index_convention_details import IndexConventionDetails
    from msm_pricing.api.market_data_bindings import (
        PricingMarketDataSetBinding,
        PricingMarketDataSetCurveBinding,
    )
    from msm_pricing.data_interface import MSDataInterface
    from msm_pricing.pricing_engine import resolvers as pricing_resolvers
    from msm_pricing.scenarios.curves import (
        runtime_observation_building_details,
    )
    from msm_pricing.settings import (
        PRICING_CONCEPT_DISCOUNT_CURVES,
        PRICING_CONCEPT_INTEREST_RATE_INDEX_FIXINGS,
    )

    index_row = types.SimpleNamespace(
        uid=index_uid,
        unique_identifier="CETE_28",
        display_name="CETE 28",
    )
    convention_row = types.SimpleNamespace(
        index_uid=index_uid,
        index_family="M_BONOS",
        convention_dump={},
    )

    def fake_filter_for_set_and_concepts(**kwargs):
        if market_data_binding_calls is not None:
            market_data_binding_calls.append(dict(kwargs))
        return [
            types.SimpleNamespace(
                concept_key=PRICING_CONCEPT_DISCOUNT_CURVES,
                storage_table_uid=curve_storage_uid,
                storage_table_identifier="ms_markets__discountcurvests",
            ),
            types.SimpleNamespace(
                concept_key=PRICING_CONCEPT_INTEREST_RATE_INDEX_FIXINGS,
                storage_table_uid=uuid.uuid4(),
                storage_table_identifier="ms_markets__indexfixingsts",
            ),
        ]

    monkeypatch.setattr(
        PricingMarketDataSetBinding,
        "filter_for_set_and_concepts",
        staticmethod(fake_filter_for_set_and_concepts),
    )
    monkeypatch.setattr(Index, "filter_by_uids", staticmethod(lambda _uids: [index_row]))
    monkeypatch.setattr(
        IndexConventionDetails,
        "filter_by_index_uids",
        staticmethod(lambda _uids: [convention_row]),
    )

    def fake_filter_by_binding_keys(**kwargs):
        if curve_binding_calls is not None:
            curve_binding_calls.append(dict(kwargs))
        return [
            types.SimpleNamespace(
                uid=curve_binding_uid,
                market_data_set_uid=market_data_set_uid,
                binding_key=f"z_spread_base:index:{index_uid}:mid",
                role_key="z_spread_base",
                selector_type="index",
                selector_key=str(index_uid),
                quote_side="mid",
                curve_uid=curve_uid,
            )
        ]

    monkeypatch.setattr(
        PricingMarketDataSetCurveBinding,
        "filter_by_binding_keys",
        staticmethod(fake_filter_by_binding_keys),
    )
    monkeypatch.setattr(Curve, "filter_by_uids", staticmethod(lambda _uids: [curve_row]))
    monkeypatch.setattr(
        CurveBuildingDetails,
        "filter_by_curve_uids",
        staticmethod(lambda _uids: [curve_building_details]),
    )
    monkeypatch.setattr(
        MSDataInterface,
        "get_historical_discount_curve_observations",
        lambda self, curve_names, target_date, **_kwargs: _historical_curve_observations(
            curve_names,
            target_date,
            curve_observation,
            valuation_dt,
            historical_curve_calls,
        ),
    )
    monkeypatch.setattr(
        MSDataInterface,
        "get_historical_fixings_for_identifiers",
        lambda self, identifiers, start_date, end_date, **_kwargs: {
            identifier: {valuation_dt.date(): 0.0} for identifier in identifiers
        },
    )

    original_build_curve_from_curve_observation = (
        pricing_resolvers.build_curve_from_curve_observation
    )

    def fake_build_curve_from_curve_observation(**kwargs):
        kwargs = dict(kwargs)
        kwargs["building_details"] = runtime_observation_building_details(
            kwargs["building_details"]
        )
        return original_build_curve_from_curve_observation(**kwargs)

    monkeypatch.setattr(
        pricing_resolvers,
        "build_curve_from_curve_observation",
        fake_build_curve_from_curve_observation,
    )
    monkeypatch.setattr(
        pricing_resolvers,
        "build_quantlib_index_from_rows",
        lambda **kwargs: types.SimpleNamespace(
            forwardingTermStructure=lambda: kwargs.get("forwarding_curve")
        ),
    )


@pytest.fixture(autouse=True)
def _clear_snapshot_latest_weights_cache():
    with snapshot._LATEST_WEIGHTS_CACHE_LOCK:
        snapshot._LATEST_WEIGHTS_CACHE.clear()
        snapshot._LATEST_WEIGHTS_IN_FLIGHT.clear()
    yield
    with snapshot._LATEST_WEIGHTS_CACHE_LOCK:
        snapshot._LATEST_WEIGHTS_CACHE.clear()
        snapshot._LATEST_WEIGHTS_IN_FLIGHT.clear()


def _historical_curve_observations(
    curve_names,
    target_date,
    curve_observation: dict[str, object],
    valuation_dt: dt.datetime,
    calls: list[dict[str, object]] | None,
) -> dict[str, tuple[dict[str, object], dt.datetime]]:
    requested = tuple(curve_names)
    if calls is not None:
        calls.append({"curve_names": requested, "target_date": target_date})
    return {name: (curve_observation, valuation_dt) for name in requested}


def test_dataframe_to_tabular_frame_serializes_nulls_uuid_and_table_visuals():
    frame = pd.DataFrame(
        [
            {
                "uid": uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
                "time_index": pd.Timestamp("2026-01-01T00:00:00Z"),
                "weight": float("nan"),
            }
        ]
    )

    response = dataframe_to_tabular_frame(
        frame,
        frame_id="test.frame",
        operation_id="testOperation",
        visual_specs={
            "uid": hidden(),
            "time_index": datetime_visual(),
            "weight": percent(),
        },
    )
    payload = response.model_dump(mode="json", by_alias=True, exclude_none=True)

    assert payload["rows"][0]["uid"] == "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    assert payload["rows"][0]["time_index"] == "2026-01-01T00:00:00+00:00"
    assert payload["rows"][0]["weight"] is None
    assert payload["meta"]["tableVisuals"]["columns"]["uid"]["visible"] is False
    fields = {field["key"]: field for field in payload["fields"]}
    assert fields["time_index"]["type"] == "datetime"
    assert "time_index" not in payload["meta"]["tableVisuals"]["columns"]
    assert payload["meta"]["tableVisuals"]["columns"]["weight"]["format"] == "percent"


def test_latest_weights_loader_preserves_per_portfolio_latest_dates(monkeypatch):
    portfolios = pd.DataFrame(
        [
            {
                "portfolio_uid": "11111111-1111-1111-1111-111111111111",
                "portfolio_identifier": "p1",
                "portfolio": "Portfolio 1",
            },
            {
                "portfolio_uid": "22222222-2222-2222-2222-222222222222",
                "portfolio_identifier": "p2",
                "portfolio": "Portfolio 2",
            },
        ]
    )

    monkeypatch.setattr(
        snapshot,
        "_latest_weights_rows",
        lambda portfolio_uids, weights_date: [
            {
                "portfolio_identifier": "p1",
                "weights_date": dt.datetime(2026, 1, 3, tzinfo=dt.UTC),
                "asset_identifier": "asset-a",
                "weight": 0.4,
            },
            {
                "portfolio_identifier": "p2",
                "weights_date": dt.datetime(2026, 1, 5, tzinfo=dt.UTC),
                "asset_identifier": "asset-b",
                "weight": 0.6,
            },
        ],
    )
    monkeypatch.setattr(
        snapshot,
        "_asset_details_by_identifier",
        lambda identifiers: {
            "asset-a": {
                "asset_uid": "asset-uid-a",
                "asset_name": "Asset A",
                "asset_ticker": "A",
            },
            "asset-b": {
                "asset_uid": "asset-uid-b",
                "asset_name": "Asset B",
                "asset_ticker": "B",
            },
        },
    )

    weights = snapshot.load_latest_weights(portfolios)

    assert set(weights["portfolio_identifier"]) == {"p1", "p2"}
    assert set(weights["weights_date"]) == {
        dt.datetime(2026, 1, 3, tzinfo=dt.UTC),
        dt.datetime(2026, 1, 5, tzinfo=dt.UTC),
    }
    assert set(weights["asset_name"]) == {"Asset A", "Asset B"}


def test_latest_weights_loader_reuses_enriched_cache_across_detail_flags(monkeypatch):
    portfolios = pd.DataFrame(
        [
            {
                "portfolio_uid": "11111111-1111-1111-1111-111111111111",
                "portfolio_identifier": "p1",
                "portfolio": "Portfolio 1",
            }
        ]
    )
    calls = {"weights": 0, "details": 0}

    def fake_latest_weights_rows(portfolio_uids, weights_date):
        calls["weights"] += 1
        assert portfolio_uids == ("11111111-1111-1111-1111-111111111111",)
        return [
            {
                "portfolio_identifier": "p1",
                "weights_date": dt.datetime(2026, 1, 3, tzinfo=dt.UTC),
                "asset_identifier": "asset-a",
                "weight": 0.4,
            }
        ]

    def fake_asset_details(identifiers):
        calls["details"] += 1
        assert identifiers == ["asset-a"]
        return {
            "asset-a": {
                "asset_uid": "asset-uid-a",
                "asset_name": "Asset A",
                "asset_ticker": "A",
            }
        }

    monkeypatch.setattr(snapshot, "_latest_weights_rows", fake_latest_weights_rows)
    monkeypatch.setattr(snapshot, "_asset_details_by_identifier", fake_asset_details)

    detailed = snapshot.load_latest_weights(portfolios, include_asset_detail=True)
    detailed.loc[0, "asset_name"] = "mutated"
    plain = snapshot.load_latest_weights(portfolios, include_asset_detail=False)
    detailed_again = snapshot.load_latest_weights(portfolios, include_asset_detail=True)

    assert calls == {"weights": 1, "details": 1}
    assert plain.loc[0, "asset_name"] is None
    assert detailed_again.loc[0, "asset_name"] == "Asset A"


def test_latest_weights_loader_dedupes_concurrent_enriched_load(monkeypatch):
    portfolios = pd.DataFrame(
        [
            {
                "portfolio_uid": "11111111-1111-1111-1111-111111111111",
                "portfolio_identifier": "p1",
                "portfolio": "Portfolio 1",
            }
        ]
    )
    calls = {"weights": 0, "details": 0}
    entered = threading.Event()
    release = threading.Event()

    def fake_latest_weights_rows(_identifiers, weights_date):
        calls["weights"] += 1
        entered.set()
        release.wait(timeout=5.0)
        return [
            {
                "portfolio_identifier": "p1",
                "weights_date": dt.datetime(2026, 1, 3, tzinfo=dt.UTC),
                "asset_identifier": "asset-a",
                "weight": 0.4,
            }
        ]

    def fake_asset_details(_identifiers):
        calls["details"] += 1
        return {
            "asset-a": {
                "asset_uid": "asset-uid-a",
                "asset_name": "Asset A",
                "asset_ticker": "A",
            }
        }

    monkeypatch.setattr(snapshot, "_latest_weights_rows", fake_latest_weights_rows)
    monkeypatch.setattr(snapshot, "_asset_details_by_identifier", fake_asset_details)

    results: list[pd.DataFrame] = []
    errors: list[BaseException] = []

    def load():
        try:
            results.append(snapshot.load_latest_weights(portfolios, include_asset_detail=True))
        except BaseException as exc:  # pragma: no cover - asserted through errors.
            errors.append(exc)

    first = threading.Thread(target=load)
    second = threading.Thread(target=load)
    first.start()
    assert entered.wait(timeout=1.0)
    second.start()
    release.set()
    first.join(timeout=2.0)
    second.join(timeout=2.0)

    assert errors == []
    assert len(results) == 2
    assert calls == {"weights": 1, "details": 1}
    assert {frame.loc[0, "asset_name"] for frame in results} == {"Asset A"}


def test_latest_weights_frame_exposes_identifier_not_synthetic_name():
    weights = pd.DataFrame(
        [
            {
                "portfolio_uid": "portfolio-1",
                "portfolio_identifier": "BBVAGLP",
                "portfolio_name": "Synthetic Name",
                "weights_date": dt.datetime(2026, 6, 25, tzinfo=dt.UTC),
                "asset_identifier": "91_BONOS_250626",
                "weight": 0.5,
            }
        ]
    )

    frame = snapshot.latest_weights_dataframe_frame(
        weights,
        selected_portfolio_count=1,
    ).model_dump(mode="json", by_alias=True)

    assert "portfolio_identifier" in frame["columns"]
    assert "portfolio_name" not in frame["columns"]
    assert "portfolio_name" not in frame["rows"][0]


def test_latest_weights_are_read_from_the_markets_api_weights_frame(monkeypatch):
    calls = []
    snapshot_time = dt.datetime(2026, 1, 3, tzinfo=dt.UTC)

    class FakeMarketsClient:
        def portfolio_weights(self, portfolio_uids, *, weights_date=None, as_of=True):
            calls.append({"uids": list(portfolio_uids), "weights_date": weights_date, "as_of": as_of})
            return {
                "columns": ["time_index", "portfolio_identifier", "portfolio_uid", "asset_identifier", "weight"],
                "rows": [
                    {
                        "time_index": snapshot_time.isoformat(),
                        "portfolio_identifier": "p1",
                        "portfolio_uid": portfolio_uids[0],
                        "asset_identifier": "asset-a",
                        "weight": 0.5,
                    }
                ],
            }

    monkeypatch.setattr(snapshot, "markets_client", FakeMarketsClient)
    monkeypatch.setattr(snapshot, "PORTFOLIO_FRAME_BATCH_SIZE", 2)
    uids = [str(uuid.UUID(int=index)) for index in range(1, 4)]

    rows = snapshot._latest_weights_rows(uids, weights_date=None)
    exact = snapshot._latest_weights_rows(uids[:1], weights_date=snapshot_time)

    # One frame request per batch of portfolios, never one per portfolio.
    assert [call["uids"] for call in calls] == [uids[:2], uids[2:], uids[:1]]
    assert calls[0]["weights_date"] is None and calls[0]["as_of"] is True
    # A dated request asks for that exact snapshot, as the governed query did.
    assert calls[2] == {"uids": uids[:1], "weights_date": snapshot_time, "as_of": False}
    assert rows[0] == {
        "weights_date": snapshot_time.isoformat(),
        "portfolio_identifier": "p1",
        "portfolio_uid": uids[0],
        "asset_identifier": "asset-a",
        "weight": 0.5,
    }
    assert len(rows) == 2 and len(exact) == 1


def test_portfolio_values_come_from_the_markets_values_frame_within_its_limit(monkeypatch):
    calls = []

    class FakeMarketsClient:
        def portfolio_values(self, portfolio_uids, *, start_date, end_date, order, limit):
            calls.append(
                {"uids": list(portfolio_uids), "start_date": start_date, "order": order, "limit": limit}
            )
            identifier = "p1" if portfolio_uids[0].endswith("1") else "p2"
            return {
                "columns": ["time_index", "portfolio_identifier", "portfolio_uid", "close"],
                "rows": [
                    {
                        "time_index": f"2026-01-0{day}T00:00:00+00:00",
                        "portfolio_identifier": identifier,
                        "portfolio_uid": portfolio_uids[0],
                        "close": float(day),
                    }
                    for day in (1, 2, 3)
                ],
            }

    monkeypatch.setattr(snapshot, "markets_client", FakeMarketsClient)
    monkeypatch.setattr(snapshot, "PORTFOLIO_FRAME_BATCH_SIZE", 1)
    portfolios = pd.DataFrame(
        [
            {"portfolio_uid": str(uuid.UUID(int=1)), "portfolio_identifier": "p1", "portfolio": "P1"},
            {"portfolio_uid": str(uuid.UUID(int=2)), "portfolio_identifier": "p2", "portfolio": "P2"},
        ]
    )
    start = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)

    values = snapshot.load_portfolio_values(portfolios, start_date=start, limit=4)

    assert [call["uids"] for call in calls] == [[str(uuid.UUID(int=1))], [str(uuid.UUID(int=2))]]
    assert {call["order"] for call in calls} == {"asc"} and {call["limit"] for call in calls} == {4}
    # The merged batches are cut to the limit in time order, as one frame would be.
    assert len(values) == 4
    assert values["time_index"].max() == dt.datetime(2026, 1, 2, tzinfo=dt.UTC)
    assert set(values["portfolio_name"]) == {"P1", "P2"}


def test_portfolio_values_above_the_frame_limit_page_through_the_markets_api(monkeypatch):
    """A limit above 5,000 rows is read in offset pages by MarketsClient, as one frame."""

    from msm.client import MarketsClient

    portfolio_uid = str(uuid.UUID(int=1))
    stored = [
        {
            "time_index": (dt.datetime(2000, 1, 1, tzinfo=dt.UTC) + dt.timedelta(days=day)).isoformat(),
            "portfolio_identifier": "p1",
            "portfolio_uid": portfolio_uid,
            "close": float(day),
        }
        for day in range(7_000)
    ]
    requests: list[dict] = []

    class Response:
        status_code = 200

        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    class Session:
        def request(self, method, url, *, json=None, params=None, headers=None):
            query = dict(params)
            requests.append({"url": url, "limit": query["limit"], "offset": query.get("offset", 0)})
            offset, limit = int(query.get("offset", 0)), int(query["limit"])
            return Response(
                {
                    "columns": ["time_index", "portfolio_identifier", "portfolio_uid", "close"],
                    "rows": stored[offset : offset + limit],
                }
            )

    client = MarketsClient("https://markets.example.test", session=Session())
    monkeypatch.setattr(snapshot, "markets_client", lambda: client)
    portfolios = pd.DataFrame(
        [{"portfolio_uid": portfolio_uid, "portfolio_identifier": "p1", "portfolio": "P1"}]
    )
    limit = snapshot.MARKETS_VALUES_FRAME_LIMIT + 1_000

    values = snapshot.load_portfolio_values(portfolios, limit=limit)

    assert [(call["limit"], call["offset"]) for call in requests] == [(5_000, 0), (1_000, 5_000)]
    assert {call["url"] for call in requests} == {
        "https://markets.example.test/api/v1/portfolio/values/"
    }
    assert len(values) == limit
    # The earliest rows in time order, as one frame for every portfolio would return.
    assert values["close"].tolist() == [float(day) for day in range(limit)]


def test_latest_weights_without_asset_detail_never_read_asset_snapshots(monkeypatch):
    from msm.api.assets import AssetSnapshots

    monkeypatch.setattr(
        snapshot,
        "_latest_weights_rows",
        lambda portfolio_uids, weights_date: [
            {"portfolio_identifier": "p1", "weights_date": "2026-01-03T00:00:00+00:00", "asset_identifier": "a", "weight": 1.0}
        ],
    )
    monkeypatch.setattr(
        AssetSnapshots,
        "latest",
        classmethod(lambda cls, **_kwargs: pytest.fail("asset names are read only when asked for")),
    )
    portfolios = pd.DataFrame(
        [{"portfolio_uid": str(uuid.UUID(int=7)), "portfolio_identifier": "p1", "portfolio": "P1"}]
    )

    weights = snapshot.load_latest_weights(portfolios, include_asset_detail=False)

    assert weights.loc[0, "asset_identifier"] == "a"
    assert weights.loc[0, "asset_name"] is None


def test_snapshot_warns_when_selected_portfolios_have_no_weight_storage(monkeypatch):
    monkeypatch.setattr(
        snapshot.groups,
        "selected_groups",
        lambda _group_uids: pd.DataFrame([{"group_uid": "group-1", "display_name": "Group 1"}]),
    )
    monkeypatch.setattr(
        snapshot.groups,
        "selected_portfolios",
        lambda _group_uids, portfolio_uids=None: pd.DataFrame(
            [
                {
                    "portfolio_uid": "portfolio-1",
                    "portfolio_identifier": "p1",
                    "portfolio": "P1",
                    "group_uid": "group-1",
                    "group": "Group 1",
                }
            ]
        ),
    )
    monkeypatch.setattr(
        snapshot,
        "load_latest_weights",
        lambda _portfolios, include_asset_detail=True: snapshot._empty_weights_frame(),
    )
    monkeypatch.setattr(
        snapshot,
        "load_portfolio_values",
        lambda _portfolios, start_date=None, end_date=None, limit=5000: (
            snapshot._empty_values_frame()
        ),
    )

    selection = snapshot.build_selection_snapshot(
        group_uids=["group-1"],
        include_maturity_quotes=False,
    )

    assert selection.weights.empty
    assert selection.errors == [
        {
            "stage": "latest_weights",
            "message": "No PortfolioWeightsStorage rows were found for selected portfolios: p1",
            "severity": "warning",
        }
    ]


def test_snapshot_stage_errors_are_logged_with_traceback(monkeypatch, caplog):
    monkeypatch.setattr(
        snapshot.groups,
        "selected_groups",
        lambda _group_uids: pd.DataFrame([{"group_uid": "group-1", "display_name": "Group 1"}]),
    )
    monkeypatch.setattr(
        snapshot.groups,
        "selected_portfolios",
        lambda _group_uids, portfolio_uids=None: pd.DataFrame(
            [
                {
                    "portfolio_uid": "portfolio-1",
                    "portfolio_identifier": "p1",
                    "portfolio": "P1",
                    "group_uid": "group-1",
                    "group": "Group 1",
                }
            ]
        ),
    )
    monkeypatch.setattr(
        snapshot,
        "load_latest_weights",
        lambda _portfolios, include_asset_detail=True: pd.DataFrame(
            [{"portfolio_identifier": "p1", "asset_identifier": "asset-1", "weight": 1.0}]
        ),
    )
    monkeypatch.setattr(
        snapshot,
        "load_portfolio_values",
        lambda _portfolios, start_date=None, end_date=None, limit=5000: (
            snapshot._empty_values_frame()
        ),
    )

    def raise_key_error(_weights, *, as_of=None):
        raise KeyError("asset_identifier")

    monkeypatch.setattr(snapshot, "load_maturity_quotes", raise_key_error)

    with caplog.at_level(logging.ERROR, logger=snapshot.__name__):
        selection = snapshot.build_selection_snapshot(group_uids=["group-1"])

    assert len(selection.errors) == 1
    assert selection.errors[0]["stage"] == "valmer_maturity_fields"
    assert selection.errors[0]["message"] == "'asset_identifier'"
    assert selection.errors[0]["severity"] == "error"
    assert selection.errors[0]["exception_type"] == "KeyError"
    assert "Traceback (most recent call last)" in selection.errors[0]["traceback"]
    assert "KeyError: 'asset_identifier'" in selection.errors[0]["traceback"]
    record = next(
        item
        for item in caplog.records
        if getattr(item, "snapshot_stage", None) == "valmer_maturity_fields"
    )
    assert record.exc_info is not None
    assert record.exc_info[0] is KeyError


def test_api_error_frame_returns_traceback():
    try:
        raise RuntimeError("boom")
    except RuntimeError as exc:
        frame = portfolio_router._error_frame("testOperation", exc)

    rows = frame.model_dump(mode="json", by_alias=True)["rows"]

    assert rows[0]["stage"] == "testOperation"
    assert rows[0]["exception_type"] == "RuntimeError"
    assert rows[0]["message"] == "boom"
    assert "Traceback (most recent call last)" in rows[0]["traceback"]
    assert "RuntimeError: boom" in rows[0]["traceback"]


def test_snapshot_errors_frame_preserves_traceback_column():
    frame = snapshot.errors_frame(
        [
            {
                "stage": "snapshot",
                "exception_type": "ValueError",
                "message": "bad",
                "traceback": "Traceback...\nValueError: bad",
                "severity": "error",
            }
        ]
    ).model_dump(mode="json", by_alias=True)

    assert "traceback" in frame["columns"]
    assert frame["rows"][0]["traceback"] == "Traceback...\nValueError: bad"


def test_correlation_table_returns_long_rows():
    values = pd.DataFrame(
        {"p1": [100.0, 101.0, 102.0], "p2": [100.0, 99.0, 98.0]},
        index=pd.date_range("2026-01-01", periods=3),
    )

    table = analytics.correlation_table(values, mode="prices", min_periods=2, shape="long")

    assert {
        "source_portfolio",
        "target_portfolio",
        "correlation",
        "mode",
        "min_periods",
    }.issubset(table.columns)
    assert len(table) == 4


def test_valmer_vector_identifier_uses_registered_connector_namespace():
    assert VECTOR_IDENTIFIER == "valmer_connectors__vector_de_precios_valmer"


def test_valmer_reader_filters_columns_to_registered_storage_schema():
    selected = vector_quotes.filter_valmer_vector_columns(
        [
            "duration",
            "macaulay_duration",
            "days_to_maturity",
            "maturity_days",
            "maturity_date",
        ]
    )

    assert "time_index" in selected
    assert "asset_identifier" in selected
    assert "duration" in selected
    assert "macaulay_duration" in selected
    assert "days_to_maturity" not in selected
    assert "maturity_days" not in selected
    assert "maturity_date" not in selected


def test_command_center_contract_operation_ids_match_documented_list():
    class Request:
        base_url = "http://testserver/"

    contract = command_center_connection_contract(Request())

    operation_ids = [operation["operationId"] for operation in contract["availableOperations"]]
    assert operation_ids == OPERATION_IDS
    assert "curveRequirementsFrame" in operation_ids
    assert "curveScenarioCarryImpactsFrame" in operation_ids
    assert "curveScenarioPricingErrorsFrame" in operation_ids
    assert contract["adapter"]["type"] == "adapter-from-api"
    assert contract["health"]["operationId"] == "analyticsApiHealth"


def test_curve_scenario_request_serializes_curve_bump_payload():
    request = CurveScenarioRequest(
        group_uids=["group-1"],
        valuation_date=dt.date(2026, 6, 25),
        curve_bumps={
            "VALMER_TIIE_28": {
                "parallel_bp": 50.0,
                "keyrate_bp": {"2Y": 25.0, "10Y": -10.0},
            }
        },
        curve_overrides={"TIIE": "discount_curve_tiie"},
        use_latest_curve_observation=True,
        carry_days=90,
    )

    kwargs = request.curve_kwargs()

    assert kwargs["curve_bumps"] == {
        "VALMER_TIIE_28": {
            "parallel_bp": 50.0,
            "keyrate_bp": {"2Y": 25.0, "10Y": -10.0},
        }
    }
    assert "parallel_bp" not in kwargs
    assert "key_rate_bp" not in kwargs
    assert kwargs["curve_overrides"] == {"TIIE": "discount_curve_tiie"}
    assert kwargs["use_latest_curve_observation"] is True
    assert kwargs["carry_days"] == 90


def test_curve_bump_parser_restores_json_day_keys_before_runtime_validation():
    specs = curve_controller._parse_bump_specs(
        {
            "VALMER_TIIE_OVERNIGHT": {
                "parallel_bp": 5.0,
                "keyrate_bp": {"29": 0.0, "5543": 62.0, "10Y": 25.0},
            }
        }
    )

    spec = specs["VALMER_TIIE_OVERNIGHT"]
    assert spec.keyrate_bp == {29: 0.0, 5543: 62.0, "10Y": 25.0}
    assert spec.keyrate_days_bp() == {29: 0.0, 5543: 62.0, 3650: 25.0}


def test_curve_scenario_request_rejects_legacy_default_bumps():
    with pytest.raises(ValueError, match="curve-by-curve only"):
        CurveScenarioRequest(
            group_uids=["group-1"],
            valuation_date=dt.date(2026, 6, 25),
            parallel_bp=50.0,
        )


def test_prepare_curve_scenario_dedupes_inflight_requests(monkeypatch):
    with curve_controller._SCENARIO_STATE_LOCK:
        curve_controller._SCENARIO_CACHE.clear()
        curve_controller._SCENARIO_IN_FLIGHT.clear()

    calls = 0
    started = threading.Event()
    release = threading.Event()
    waiter_seen = threading.Event()
    gate = threading.Barrier(2)
    results = []
    errors = []
    lock = threading.Lock()
    real_wait_for_inflight = curve_controller._wait_for_scenario_inflight

    def fake_prepare_context(**kwargs):
        nonlocal calls
        with lock:
            calls += 1
        started.set()
        assert release.wait(timeout=5)
        result = competition_curve_scenarios.CurveScenarioServiceResult(
            request_hash=kwargs["request_hash"],
            source_frame=pd.DataFrame([{"line_index": 1}]),
            curve_requirements=pd.DataFrame([{"curve_identifier": "curve-1"}]),
            curve_universe=pd.DataFrame([{"curve_identifier": "curve-1"}]),
        )
        return curve_controller._PreparedCurveScenario(
            result=result,
            scenario_label="Scenario",
        )

    def wrapped_wait_for_inflight(entry):
        waiter_seen.set()
        return real_wait_for_inflight(entry)

    def worker():
        try:
            gate.wait(timeout=5)
            result = curve_controller.prepare_curve_scenario(
                group_uids=["group-1"],
                portfolio_uids=["portfolio-1"],
                portfolio_notional=100.0,
                valuation_date=dt.date(2026, 6, 25),
                market_data_set="default",
                scenario_name="same",
                curve_bumps={"curve-1": {"parallel_bp": 25.0}},
                include_curve_nodes=False,
                include_par_curve=False,
                use_cache=True,
            )
            with lock:
                results.append(result)
        except BaseException as exc:
            with lock:
                errors.append(exc)

    monkeypatch.setattr(
        curve_controller,
        "_prepare_curve_scenario_context",
        fake_prepare_context,
    )
    monkeypatch.setattr(
        curve_controller,
        "_wait_for_scenario_inflight",
        wrapped_wait_for_inflight,
    )

    threads = [threading.Thread(target=worker) for _ in range(2)]
    try:
        for thread in threads:
            thread.start()
        assert started.wait(timeout=5)
        assert waiter_seen.wait(timeout=5)
    finally:
        release.set()
        for thread in threads:
            thread.join(timeout=5)
        with curve_controller._SCENARIO_STATE_LOCK:
            curve_controller._SCENARIO_CACHE.clear()
            curve_controller._SCENARIO_IN_FLIGHT.clear()

    assert errors == []
    assert calls == 1
    assert len(results) == 2
    assert results[0] is results[1]
    assert results[0].source_frame["line_index"].tolist() == [1]


def test_market_data_sets_table_uses_active_pricing_sets(monkeypatch):
    from msm_pricing.api.market_data_bindings import PricingMarketDataSet

    calls = []

    def fake_filter(*, limit=500, **filters):
        calls.append({"limit": limit, **filters})
        return [
            types.SimpleNamespace(
                uid=uuid.UUID("00000000-0000-0000-0000-000000000002"),
                set_key="stress",
                display_name="Stress",
                description="Stress curves",
                status="ACTIVE",
            ),
            types.SimpleNamespace(
                uid=uuid.UUID("00000000-0000-0000-0000-000000000001"),
                set_key="default",
                display_name="Default",
                description=None,
                status="ACTIVE",
            ),
        ]

    monkeypatch.setattr(PricingMarketDataSet, "filter", staticmethod(fake_filter))

    frame = curve_controller.market_data_sets_table()
    response = curve_controller.market_data_sets_frame()

    assert calls == [
        {"limit": 500, "status": "ACTIVE"},
        {"limit": 500, "status": "ACTIVE"},
    ]
    assert frame["set_key"].tolist() == ["default", "stress"]
    assert response.source.context["operation_id"] == "pricingMarketDataSetsFrame"
    assert response.rows[0]["set_key"] == "default"


def test_curve_market_data_set_validation_rejects_unavailable_key(monkeypatch):
    monkeypatch.setattr(
        curve_controller,
        "market_data_sets_table",
        lambda include_inactive=False: pd.DataFrame(
            [
                {
                    "set_key": "default",
                    "display_name": "Default",
                    "status": "ACTIVE",
                }
            ]
        ),
    )

    assert curve_controller.validate_market_data_set_key("default") == "default"
    with pytest.raises(ValueError, match="not active or available"):
        curve_controller.validate_market_data_set_key("typed-by-hand")


def test_curve_scenario_route_validates_market_data_set_before_pricing(monkeypatch):
    monkeypatch.setattr(portfolio_router, "require_markets_runtime", lambda **_kwargs: None)
    monkeypatch.setattr(
        curve_controller,
        "validate_market_data_set_key",
        lambda value: (_ for _ in ()).throw(ValueError("bad market data set")),
    )
    monkeypatch.setattr(
        curve_controller,
        "prepare_curve_scenario",
        lambda **_kwargs: pytest.fail("pricing should not run for invalid set key"),
    )

    response = portfolio_router.curve_scenario_prepare(
        CurveScenarioRequest(
            group_uids=["group-1"],
            valuation_date=dt.date(2026, 6, 25),
            market_data_set="typed-by-hand",
        )
    )

    assert response.status == "error"
    error_rows = response.frames["pricing_errors"]["rows"]
    assert error_rows[0]["message"] == "bad market data set"


def test_curve_points_are_series_by_scenario_and_curve():
    base_nodes = pd.DataFrame(
        [
            {
                "index_identifier": "INDEX_A",
                "curve_identifier": "CURVE_A",
                "tenor": "1Y",
                "days_to_maturity": 365,
                "node_yield": 0.08,
                "effective_curve_date": pd.Timestamp("2026-06-30T00:00:00Z"),
            },
            {
                "index_identifier": "INDEX_A",
                "curve_identifier": "CURVE_A",
                "tenor": "2Y",
                "days_to_maturity": 730,
                "node_yield": 0.085,
                "effective_curve_date": pd.Timestamp("2026-06-30T00:00:00Z"),
            },
            {
                "index_identifier": "INDEX_B",
                "curve_identifier": "CURVE_B",
                "tenor": "1Y",
                "days_to_maturity": 365,
                "node_yield": 0.09,
                "effective_curve_date": pd.Timestamp("2026-06-30T00:00:00Z"),
            },
            {
                "index_identifier": "INDEX_B",
                "curve_identifier": "CURVE_B",
                "tenor": "2Y",
                "days_to_maturity": 730,
                "node_yield": 0.095,
                "effective_curve_date": pd.Timestamp("2026-06-30T00:00:00Z"),
            },
        ]
    )
    bumped_nodes = base_nodes.copy()
    bumped_nodes["node_yield"] = bumped_nodes["node_yield"] + 0.005

    points = curve_controller.par_curve_points_table(
        base_nodes,
        bumped_nodes,
        scenario_name="Stress 50bp",
    )
    payload = curve_controller.par_curve_dataframe_frame(points).model_dump(
        mode="json",
        by_alias=True,
    )

    expected = {
        "BASE - CURVE_A",
        "BASE - CURVE_B",
        "Stress 50bp - CURVE_A",
        "Stress 50bp - CURVE_B",
    }
    assert set(points["curve_series"].unique()) == expected
    assert payload["meta"]["timeSeries"]["seriesField"] == "curve_series"


def test_curve_node_frames_apply_bumps_to_source_key_node_yields_and_quotes():
    scenario = curve_controller.CurveScenario(
        name="50bp",
        shocks_by_curve_identifier={
            "VALMER_MXN_GOVERNMENT_BOND": curve_controller.CurveBumpSpec(parallel_bp=50.0),
            "VALMER_TIIE_28": curve_controller.CurveBumpSpec(parallel_bp=25.0),
        },
        default_shock=curve_controller.CurveBumpSpec(),
    )
    curves = [
        competition_curve_scenarios.ResolvedCurve(
            index_uid="index-gov",
            index_identifier="CETE_28",
            curve_identifier="VALMER_MXN_GOVERNMENT_BOND",
            effective_curve_date=dt.datetime(2026, 6, 30, tzinfo=dt.UTC),
            curve_observation={"time_index": dt.datetime(2026, 6, 30, tzinfo=dt.UTC)},
            key_nodes=[
                {
                    "days_to_maturity": 365,
                    "maturity_date": "2027-06-30",
                    "asset_identifier": "M_BONOS_KEY_NODE_1Y",
                    "instrument_type": "fixed_rate_bond",
                    "quote": 101.25,
                    "quote_type": "clean_price",
                    "quote_unit": "price_per_100",
                    "yield": 0.09,
                    "yield_type": "yield_to_maturity",
                    "yield_unit": "decimal",
                }
            ],
            status="ready",
            message="ready",
        ),
        competition_curve_scenarios.ResolvedCurve(
            index_uid="index-tiie",
            index_identifier="TIIE_28",
            curve_identifier="VALMER_TIIE_28",
            effective_curve_date=dt.datetime(2026, 6, 30, tzinfo=dt.UTC),
            curve_observation={"time_index": dt.datetime(2026, 6, 30, tzinfo=dt.UTC)},
            key_nodes=[
                {
                    "days_to_maturity": 728,
                    "maturity_date": "2028-06-27",
                    "asset_identifier": "Swap.2Y.MXN.FTIIE.1D/28D.BANXICO",
                    "instrument_type": "overnight_indexed_swap",
                    "helper_type": "ois_rate_helper",
                    "quote": 0.0825,
                    "quote_type": "par_swap_rate",
                    "quote_unit": "decimal",
                    "quote_side": "mid",
                    "tenor": "2Y",
                }
            ],
            status="ready",
            message="ready",
        ),
    ]

    base = competition_curve_scenarios.curve_nodes_table(
        curves,
        scenario,
        leg="base",
        scenario_name="Base",
    )
    bumped = competition_curve_scenarios.curve_nodes_table(
        curves,
        scenario,
        leg="scenario",
        scenario_name="50bp",
    )

    gov_base = base.loc[base["curve_identifier"].eq("VALMER_MXN_GOVERNMENT_BOND")].iloc[0]
    gov_bumped = bumped.loc[bumped["curve_identifier"].eq("VALMER_MXN_GOVERNMENT_BOND")].iloc[0]
    tiie_base = base.loc[base["curve_identifier"].eq("VALMER_TIIE_28")].iloc[0]
    tiie_bumped = bumped.loc[bumped["curve_identifier"].eq("VALMER_TIIE_28")].iloc[0]

    assert gov_base["quote"] == pytest.approx(101.25)
    assert gov_bumped["quote"] == pytest.approx(101.25)
    assert gov_bumped["yield"] == pytest.approx(0.095)
    assert gov_bumped["node_yield"] == pytest.approx(0.095)
    assert gov_bumped["key_rate"] == pytest.approx(0.095)
    assert gov_bumped["plot_panel"] == "key_rate"
    assert gov_bumped["shockable"]
    assert gov_bumped["key_rate_key"] == "365"
    assert tiie_base["quote"] == pytest.approx(0.0825)
    assert tiie_bumped["quote"] == pytest.approx(0.085)
    assert tiie_bumped["node_yield"] == pytest.approx(0.085)
    assert tiie_bumped["key_rate"] == pytest.approx(0.085)
    assert tiie_bumped["key_rate_type"] == "par_swap_rate"


def test_rate_helper_scenario_rebuilds_from_bumped_key_nodes_and_preserves_context(
    monkeypatch,
):
    captured = {}

    def fake_build_curve_from_curve_observation(**kwargs):
        captured.update(kwargs)
        return "scenario-handle"

    monkeypatch.setattr(
        curve_observations,
        "build_curve_from_curve_observation",
        fake_build_curve_from_curve_observation,
    )
    effective = dt.datetime(2026, 6, 30, tzinfo=dt.UTC)
    resolved = competition_curve_scenarios.ResolvedCurve(
        index_uid=None,
        curve_identifier="XCCY",
        curve_row=types.SimpleNamespace(unique_identifier="XCCY"),
        curve_building_details=types.SimpleNamespace(builder_type="rate_helper_curve"),
        curve_observation={"time_index": effective},
        effective_curve_date=effective,
        base_handle="base-handle",
        key_nodes=[
            {
                "maturity_date": "2026-06-30",
                "instrument_type": "fx_spot",
                "helper_type": "fx_spot",
                "quote": 18.25,
                "quote_type": "fx_spot",
                "quote_unit": "mxn_per_usd",
            },
            {
                "maturity_date": "2027-06-30",
                "instrument_type": "cross_currency_basis_swap",
                "helper_type": "const_notional_cross_currency_basis_swap_rate_helper",
                "quote": 0.0012,
                "quote_type": "basis_spread",
                "quote_unit": "decimal",
            },
        ],
    )

    handle = local_curve_scenarios.build_curve_scenario_handle(
        curve=resolved.curve_row,
        building_details=resolved.curve_building_details,
        observation=resolved.curve_observation,
        key_nodes=resolved.key_nodes,
        effective_curve_date=resolved.effective_curve_date,
        bump_spec=curve_controller.CurveBumpSpec(parallel_bp=5.0),
        base_handle=resolved.base_handle,
    )

    assert handle == "scenario-handle"
    scenario_nodes = captured["observation"]["key_nodes"]
    assert scenario_nodes[0]["quote"] == pytest.approx(18.25)
    assert scenario_nodes[1]["quote"] == pytest.approx(0.0017)


def test_curve_scenario_prepare_route_uses_prepare_workflow(monkeypatch):
    monkeypatch.setattr(
        portfolio_router,
        "require_markets_runtime",
        lambda **_kwargs: {"runtime": "ready"},
    )
    monkeypatch.setattr(
        curve_controller,
        "validate_market_data_set_key",
        lambda value: str(value or "default"),
    )

    called = {"prepare": 0, "run": 0}
    prepare_kwargs = {}

    def fake_prepare_curve_scenario(**kwargs):
        called["prepare"] += 1
        prepare_kwargs.update(kwargs)
        result = competition_curve_scenarios.CurveScenarioServiceResult(request_hash="prepare-hash")
        result.curve_requirements = pd.DataFrame(
            [
                {
                    "line_index": 0,
                    "curve_identifier": "VALMER_MXN_GOVERNMENT_BOND",
                    "role_key": "z_spread_base",
                    "status": "ready",
                }
            ]
        )
        result.curve_universe = pd.DataFrame(
            [
                {
                    "curve_identifier": "VALMER_MXN_GOVERNMENT_BOND",
                    "status": "ready",
                }
            ]
        )
        return result

    def fake_run_curve_scenario(**_kwargs):
        called["run"] += 1
        raise AssertionError("prepare route must not price the scenario")

    monkeypatch.setattr(
        curve_controller,
        "prepare_curve_scenario",
        fake_prepare_curve_scenario,
    )
    monkeypatch.setattr(
        curve_controller,
        "run_curve_scenario",
        fake_run_curve_scenario,
    )

    response = portfolio_router.curve_scenario_prepare(
        CurveScenarioRequest(
            group_uids=["group-1"],
            valuation_date=dt.date(2026, 6, 30),
            market_data_set="default",
        )
    )

    assert response.status == "ready"
    assert response.resolution.state == "ready"
    assert response.resolution.resolved_curve_count == 1
    assert response.request_hash == "prepare-hash"
    assert called == {"prepare": 1, "run": 0}
    assert prepare_kwargs["include_valuation_inputs"] is False
    assert "valuation_inputs" not in response.frames
    assert response.frames["curve_requirements"]["rows"][0]["curve_identifier"] == (
        "VALMER_MXN_GOVERNMENT_BOND"
    )


def test_curve_scenario_prepare_reports_blocked_resolution_instead_of_false_empty(
    monkeypatch,
):
    monkeypatch.setattr(
        portfolio_router,
        "require_markets_runtime",
        lambda **_kwargs: {"runtime": "ready"},
    )
    monkeypatch.setattr(
        curve_controller,
        "validate_market_data_set_key",
        lambda value: str(value or "default"),
    )

    def fake_prepare_curve_scenario(**_kwargs):
        result = competition_curve_scenarios.CurveScenarioServiceResult(request_hash="blocked-hash")
        result.errors = [
            {
                "stage": "position_source",
                "message": "selected portfolios did not return latest weight rows",
                "severity": "error",
            }
        ]
        return result

    monkeypatch.setattr(
        curve_controller,
        "prepare_curve_scenario",
        fake_prepare_curve_scenario,
    )

    response = portfolio_router.curve_scenario_prepare(
        CurveScenarioRequest(
            group_uids=["group-1"],
            valuation_date=dt.date(2026, 6, 30),
            market_data_set="default",
        )
    )

    assert response.status == "error"
    assert response.resolution.state == "blocked"
    assert response.resolution.resolved_curve_count == 0
    assert response.resolution.message == ("selected portfolios did not return latest weight rows")
    assert response.frames["pricing_errors"]["rows"][0]["stage"] == "position_source"


def test_curve_resolution_summary_counts_only_ready_curves():
    result = competition_curve_scenarios.CurveScenarioServiceResult(request_hash="curve-summary")
    result.curve_universe = pd.DataFrame(
        [
            {"curve_identifier": "MXN_GOVT", "status": "ready"},
            {"curve_identifier": "USD_SOFR", "status": "error"},
        ]
    )

    summary = portfolio_router._curve_resolution_summary(result)

    assert summary.state == "partial"
    assert summary.resolved_curve_count == 1
    assert summary.error_count == 1
    assert "available construction nodes remain usable" in summary.message


def test_curve_scenario_prepare_route_requests_valuation_inputs_only_when_section_asks(
    monkeypatch,
):
    monkeypatch.setattr(
        portfolio_router,
        "require_markets_runtime",
        lambda **_kwargs: {"runtime": "ready"},
    )
    monkeypatch.setattr(
        curve_controller,
        "validate_market_data_set_key",
        lambda value: str(value or "default"),
    )

    captured = {}

    def fake_prepare_curve_scenario(**kwargs):
        captured.update(kwargs)
        result = competition_curve_scenarios.CurveScenarioServiceResult(
            request_hash="valuation-inputs-hash"
        )
        result.valuation_inputs = pd.DataFrame(
            [
                {
                    "asset_identifier": "asset-1",
                    "observed_dirty_price": 101.5,
                    "ready_for_valuation": True,
                }
            ]
        )
        result.curve_requirements = pd.DataFrame(
            [{"curve_identifier": "curve-1", "status": "ready"}]
        )
        result.curve_universe = pd.DataFrame([{"curve_identifier": "curve-1", "status": "ready"}])
        return result

    monkeypatch.setattr(
        curve_controller,
        "prepare_curve_scenario",
        fake_prepare_curve_scenario,
    )

    response = portfolio_router.curve_scenario_prepare(
        CurveScenarioRequest(
            group_uids=["group-1"],
            valuation_date=dt.date(2026, 6, 30),
            market_data_set="default",
            sections=["valuation_inputs"],
        )
    )

    assert response.status == "ready"
    assert captured["include_valuation_inputs"] is True
    assert set(response.frames) == {"valuation_inputs"}
    assert response.frames["valuation_inputs"]["rows"][0]["observed_dirty_price"] == 101.5


def test_curve_requirements_frame_uses_prepare_workflow(monkeypatch):
    monkeypatch.setattr(
        portfolio_router,
        "require_markets_runtime",
        lambda **_kwargs: {"runtime": "ready"},
    )
    monkeypatch.setattr(
        curve_controller,
        "validate_market_data_set_key",
        lambda value: str(value or "default"),
    )

    def fake_prepare_curve_scenario(**kwargs):
        assert kwargs["include_valuation_inputs"] is False
        result = competition_curve_scenarios.CurveScenarioServiceResult(
            request_hash="prepare-frame-hash"
        )
        result.curve_requirements = pd.DataFrame(
            [
                {
                    "line_index": 0,
                    "curve_identifier": "VALMER_TIIE_28",
                    "role_key": "projection",
                    "status": "ready",
                }
            ]
        )
        return result

    monkeypatch.setattr(
        curve_controller,
        "prepare_curve_scenario",
        fake_prepare_curve_scenario,
    )
    monkeypatch.setattr(
        curve_controller,
        "run_curve_scenario",
        lambda **_kwargs: pytest.fail("requirements frame must use prepare"),
    )

    frame = portfolio_router.curve_requirements(
        CurveScenarioRequest(
            group_uids=["group-1"],
            valuation_date=dt.date(2026, 6, 30),
            market_data_set="default",
        )
    )

    assert (
        frame.model_dump(mode="json", by_alias=True)["rows"][0]["curve_identifier"]
        == "VALMER_TIIE_28"
    )


def test_portfolio_curve_links_resolve_only_instrument_bindings(monkeypatch):
    from types import SimpleNamespace

    from msm.api.indices import Index
    from msm_pricing.api.curves import Curve
    from msm_pricing.api.market_data_bindings import (
        PricingMarketDataSet,
        PricingMarketDataSetCurveBinding,
        curve_binding_key,
    )

    group_uid = uuid.uuid4()
    portfolio_uid = uuid.uuid4()
    index_uid = uuid.uuid4()
    market_data_set_uid = uuid.uuid4()
    binding_uid = uuid.uuid4()
    curve_uid = uuid.uuid4()
    instrument = SimpleNamespace(
        benchmark_rate_index_uid=index_uid,
        maturity_date=dt.date(2031, 11, 27),
    )
    source = pd.DataFrame(
        [
            {
                "line_id": "line-0",
                "portfolio_name": "Government debt",
                "portfolio_uid": str(portfolio_uid),
                "portfolio_identifier": "GOVT",
                "asset_identifier": "M_BONOS_311127",
                "target_notional": 1_000_000.0,
                "valuation_date": pd.Timestamp("2026-07-17", tz="UTC"),
            }
        ]
    )
    monkeypatch.setattr(
        curve_controller.snapshot,
        "build_selection_snapshot",
        lambda **_kwargs: SimpleNamespace(weights=pd.DataFrame([{"weight": 1.0}])),
    )
    monkeypatch.setattr(
        curve_controller.position_sources,
        "portfolio_weight_position_source",
        lambda *_args, **_kwargs: (source, []),
    )
    monkeypatch.setattr(
        curve_controller.valuation_service,
        "build_position_inputs",
        lambda _frame: SimpleNamespace(
            input_frame=source.assign(instrument=[instrument]),
            errors=[],
        ),
    )
    monkeypatch.setattr(
        PricingMarketDataSet,
        "resolve_uid",
        classmethod(lambda _cls, _selector: market_data_set_uid),
    )
    binding_key = curve_binding_key(
        role_key="z_spread_base",
        selector_type="index",
        selector_key=str(index_uid),
        quote_side="mid",
    )
    monkeypatch.setattr(
        PricingMarketDataSetCurveBinding,
        "filter_by_binding_keys",
        classmethod(
            lambda _cls, **_kwargs: [
                SimpleNamespace(
                    uid=binding_uid,
                    binding_key=binding_key,
                    curve_uid=curve_uid,
                )
            ]
        ),
    )
    monkeypatch.setattr(
        Curve,
        "filter_by_uids",
        classmethod(
            lambda _cls, _uids: [
                SimpleNamespace(
                    uid=curve_uid,
                    unique_identifier="VALMER_MXN_GOVERNMENT_BOND",
                    display_name="Valmer MXN government bond curve",
                    curve_type="discount",
                    currency_code="MXN",
                )
            ]
        ),
    )
    monkeypatch.setattr(
        Index,
        "filter_by_uids",
        classmethod(
            lambda _cls, _uids: [
                SimpleNamespace(
                    uid=index_uid,
                    unique_identifier="M_BONOS",
                    display_name="M Bonos benchmark",
                )
            ]
        ),
    )

    links = curve_controller.portfolio_curve_links_table(
        group_uids=[str(group_uid)],
        valuation_date=pd.Timestamp("2026-07-17", tz="UTC"),
        market_data_set="default",
    )

    row = links.iloc[0].to_dict()
    assert row["portfolio_uid"] == str(portfolio_uid)
    assert row["asset_identifier"] == "M_BONOS_311127"
    assert row["instrument_maturity_date"] == pd.Timestamp("2031-11-27T00:00:00Z").to_pydatetime()
    assert row["role_key"] == "z_spread_base"
    assert row["index_identifier"] == "M_BONOS"
    assert row["curve_identifier"] == "VALMER_MXN_GOVERNMENT_BOND"
    assert row["curve_display_name"] == "Valmer MXN government bond curve"
    assert row["status"] == "ready"


def test_curve_requirement_discovery_uses_current_index_uid_fields(monkeypatch):
    index_uid = "11111111-1111-1111-1111-111111111111"
    calls = []
    fake_context = object()

    def fake_resolve_curve_for_index(**kwargs):
        calls.append(kwargs)
        assert kwargs["pricing_context"] is fake_context
        return competition_curve_scenarios.ResolvedCurve(
            index_uid=kwargs["index_uid"],
            index_identifier="TIIE_28D",
            index_display_name="TIIE 28D",
            role_key="z_spread_base",
            curve_uid="curve-uid",
            curve_selection_binding_uid="curve-binding-uid",
            curve_identifier="discount_curve_tiie",
            curve_type="discount",
            curve_builder_type="zero_rate_curve",
            curve_interpolation_method="linear",
            curve_compounding="continuous",
            curve_table_source="msm_pricing.CurveTable",
            market_data_set=kwargs["market_data_set"],
            market_data_set_uid="market-data-set-uid",
            market_data_set_binding_uid="binding-uid",
            curve_storage_table_uid="storage-uid",
            curve_storage_table_identifier="discount_curves_storage",
            status="ready",
            message="ready",
        )

    monkeypatch.setattr(
        curve_controller,
        "resolve_curve_for_index",
        fake_resolve_curve_for_index,
    )
    monkeypatch.setattr(
        curve_controller,
        "_prepare_curve_resolution_context",
        lambda *args, **kwargs: fake_context,
    )
    position = types.SimpleNamespace(
        lines=[
            types.SimpleNamespace(
                instrument=types.SimpleNamespace(
                    benchmark_rate_index_uid=index_uid,
                ),
                asset_uid="asset-uid",
                metadata_json={
                    "line_id": "line-1",
                    "portfolio_uid": "portfolio-uid",
                    "portfolio_identifier": "BBVAGLP",
                    "source_label": "BBVAGLP",
                    "asset_identifier": "M_BONOS_341123",
                },
            )
        ]
    )

    requirements, resolved_by_key, primary_by_line, errors = (
        curve_controller.discover_curve_requirements(
            position,
            valuation_date=dt.datetime(2026, 6, 25, tzinfo=dt.UTC),
            market_data_set="default",
        )
    )

    assert errors == []
    assert calls[0]["index_uid"] == index_uid
    assert calls[0]["curve_role"] == "benchmark"
    assert list(resolved_by_key) == [f"z_spread_base:{index_uid}"]
    assert primary_by_line[0].curve_identifier == "discount_curve_tiie"
    assert requirements.loc[0, "curve_role"] == "benchmark"
    assert requirements.loc[0, "role_key"] == "z_spread_base"
    assert requirements.loc[0, "curve_selection_binding_uid"] == "curve-binding-uid"
    assert requirements.loc[0, "curve_builder_type"] == "zero_rate_curve"
    assert requirements.loc[0, "market_data_set_binding_uid"] == "binding-uid"
    assert requirements.loc[0, "curve_storage_table_identifier"] == ("discount_curves_storage")


def test_curve_requirement_discovery_prepares_pricing_context_once(monkeypatch):
    first_uid = "11111111-1111-1111-1111-111111111111"
    second_uid = "22222222-2222-2222-2222-222222222222"
    fake_context = object()
    prepare_calls = []

    def fake_prepare_context(position, **kwargs):
        prepare_calls.append(
            {
                "line_count": len(position.lines),
                **kwargs,
            }
        )
        return fake_context

    resolved_by_role = {
        "benchmark": competition_curve_scenarios.ResolvedCurve(
            index_uid=first_uid,
            index_identifier="CETE_28",
            role_key="z_spread_base",
            curve_identifier="VALMER_MXN_GOVERNMENT_BOND",
            status="ready",
            message="ready",
        ),
        "floating": competition_curve_scenarios.ResolvedCurve(
            index_uid=second_uid,
            index_identifier="TIIE_OVERNIGHT",
            role_key="projection",
            curve_identifier="VALMER_TIIE_OVERNIGHT",
            status="ready",
            message="ready",
        ),
    }

    monkeypatch.setattr(
        curve_controller,
        "_prepare_curve_resolution_context",
        fake_prepare_context,
    )
    monkeypatch.setattr(
        curve_controller,
        "resolve_curve_for_index",
        lambda **kwargs: resolved_by_role[kwargs["curve_role"]],
    )

    position = types.SimpleNamespace(
        lines=[
            types.SimpleNamespace(
                instrument=types.SimpleNamespace(benchmark_rate_index_uid=first_uid),
                metadata_json={"asset_identifier": "M_BONOS_310529"},
            ),
            types.SimpleNamespace(
                instrument=types.SimpleNamespace(floating_rate_index_uid=second_uid),
                metadata_json={"asset_identifier": "LF_BONDESF_300725"},
            ),
        ]
    )

    requirements, resolved_by_key, primary_by_line, errors = (
        curve_controller.discover_curve_requirements(
            position,
            valuation_date=dt.datetime(2026, 6, 30, tzinfo=dt.UTC),
            market_data_set="default",
            use_latest_curve_observation=True,
        )
    )

    assert errors == []
    assert prepare_calls == [
        {
            "line_count": 2,
            "valuation_date": dt.datetime(2026, 6, 30, tzinfo=dt.UTC),
            "market_data_set": "default",
            "use_latest_curve_observation": True,
        }
    ]
    assert set(resolved_by_key) == {
        f"z_spread_base:{first_uid}",
        f"projection:{second_uid}",
    }
    assert primary_by_line[0].curve_identifier == "VALMER_MXN_GOVERNMENT_BOND"
    assert primary_by_line[1].curve_identifier == "VALMER_TIIE_OVERNIGHT"
    assert requirements["curve_identifier"].tolist() == [
        "VALMER_MXN_GOVERNMENT_BOND",
        "VALMER_TIIE_OVERNIGHT",
    ]


def test_curve_scenario_context_hydrates_fixings_only_for_projection(monkeypatch):
    benchmark_requirement = types.SimpleNamespace(role_key="z_spread_base")
    projection_requirement = types.SimpleNamespace(role_key="projection")
    spec = types.SimpleNamespace(
        requirements=(benchmark_requirement, projection_requirement),
        market_data_set_uid=uuid.uuid4(),
    )
    context = curve_controller._CurveScenarioPricingValuationContext(spec=spec)
    curve_uid = uuid.uuid4()
    calls: dict[str, object] = {}

    monkeypatch.setattr(
        curve_controller._CurveScenarioPricingValuationContext,
        "_prepare_market_data_bindings",
        lambda self: calls.setdefault("market_data", True),
    )
    monkeypatch.setattr(
        curve_controller._CurveScenarioPricingValuationContext,
        "_prepare_indexes",
        lambda self, requirements: calls.setdefault("indexes", requirements),
    )
    monkeypatch.setattr(
        curve_controller._CurveScenarioPricingValuationContext,
        "_prepare_index_conventions",
        lambda self, requirements: calls.setdefault("conventions", requirements),
    )

    def prepare_curve_bindings(self, requirements):
        calls["curve_bindings"] = requirements
        self.curve_bindings["curve"] = types.SimpleNamespace(curve_uid=curve_uid)

    monkeypatch.setattr(
        curve_controller._CurveScenarioPricingValuationContext,
        "_prepare_curve_bindings",
        prepare_curve_bindings,
    )
    for method_name, call_key in (
        ("_prepare_curves", "curves"),
        ("_prepare_curve_building_details", "building_details"),
        ("_prepare_curve_observations", "observations"),
        ("_prepare_curve_handles", "handles"),
    ):
        monkeypatch.setattr(
            curve_controller._CurveScenarioPricingValuationContext,
            method_name,
            lambda self, curve_uids, key=call_key: calls.setdefault(key, curve_uids),
        )
    monkeypatch.setattr(
        curve_controller._CurveScenarioPricingValuationContext,
        "_prepare_fixing_observations",
        lambda self, requirements: calls.setdefault("fixings", requirements),
    )
    monkeypatch.setattr(
        curve_controller._CurveScenarioPricingValuationContext,
        "_prepare_quantlib_indexes",
        lambda self, requirements: calls.setdefault("quantlib_indexes", requirements),
    )

    context._prepare_resolution_caches()

    assert calls["indexes"] == (benchmark_requirement, projection_requirement)
    assert calls["curve_bindings"] == (benchmark_requirement, projection_requirement)
    assert calls["fixings"] == (projection_requirement,)
    assert calls["quantlib_indexes"] == (projection_requirement,)


def test_curve_base_handle_uses_persisted_yields_instead_of_bond_prices(monkeypatch):
    key_nodes = [
        {
            "helper_type": "zero_coupon_bond_helper",
            "quote": 9.75,
            "quote_type": "dirty_price",
            "quote_unit": "price_per_10",
            "yield": 0.081,
            "yield_unit": "decimal",
            "maturity_date": "2027-06-30",
        }
    ]
    observation = {"key_nodes": key_nodes, "nodes": [{"days_to_maturity": 365, "zero": 0.5}]}
    runtime_details = object()
    calls: dict[str, object] = {}

    monkeypatch.setattr(
        curve_observations,
        "runtime_observation_building_details",
        lambda details: runtime_details,
    )

    def key_nodes_to_nodes(nodes, **kwargs):
        calls["key_nodes"] = nodes
        calls["node_kwargs"] = kwargs
        return [{"days_to_maturity": 365, "zero": 0.081}]

    monkeypatch.setattr(
        curve_observations,
        "key_nodes_to_curve_observation_nodes",
        key_nodes_to_nodes,
    )

    def build_curve(**kwargs):
        calls["build"] = kwargs
        return "yield-handle"

    monkeypatch.setattr(curve_observations, "build_curve_from_curve_observation", build_curve)

    handle = curve_observations.build_curve_handle_from_observation(
        curve=types.SimpleNamespace(unique_identifier="VALMER_MXN_GOVERNMENT_BOND"),
        building_details=object(),
        observation=observation,
        effective_curve_date=dt.datetime(2026, 6, 30, tzinfo=dt.UTC),
    )

    assert handle == "yield-handle"
    assert calls["key_nodes"] == key_nodes
    assert calls["build"]["building_details"] is runtime_details
    assert calls["build"]["observation"]["nodes"] == [{"days_to_maturity": 365, "zero": 0.081}]
    assert calls["build"]["observation"]["key_nodes"] == key_nodes


def test_helper_curve_runtime_details_use_declared_yield_output_contract() -> None:
    details = types.SimpleNamespace(
        builder_type="rate_helper_curve",
        quote_convention="helper_quote",
        rate_unit="helper_unit",
        builder_payload={
            "output_quote_convention": "zero_rate",
            "output_rate_unit": "decimal",
        },
    )

    runtime = curve_observations.materialized_curve_building_details(details)

    assert runtime.builder_type == "zero_rate_curve"
    assert runtime.quote_convention == "zero_rate"
    assert runtime.rate_unit == "decimal"


def test_runtime_key_rate_nodes_include_rates_and_exclude_price_context() -> None:
    nodes = [
        {
            "quote_type": "par_swap_rate",
            "quote_unit": "decimal",
            "quote": 0.0825,
            "maturity_date": "2028-06-30",
        },
        {
            "quote_type": "clean_price",
            "quote_unit": "price_per_100",
            "quote": 101.25,
            "maturity_date": "2028-06-30",
        },
    ]

    selected = curve_observations.runtime_rate_key_nodes(nodes)

    assert selected == [nodes[0]]


def test_projection_curve_type_is_owned_by_the_curve_binding() -> None:
    assert curve_controller._expected_curve_type_for_role("z_spread_base") == "discount"
    assert curve_controller._expected_curve_type_for_role("projection") is None
    assert curve_controller._expected_curve_type_for_role("forwarding") is None


def test_curve_scenario_api_prices_m_bonos_310529_without_market_data_runtime_error(
    monkeypatch,
):
    asset_uid = uuid.uuid4()
    index_uid = uuid.uuid4()
    market_data_set_uid = uuid.uuid4()
    source_binding_uid = uuid.uuid4()
    curve_binding_uid = uuid.uuid4()
    curve_uid = uuid.uuid4()
    curve_storage_uid = uuid.uuid4()
    asset_identifier = "M_BONOS_310529"
    valuation_date = dt.date(2026, 6, 30)
    instrument = ApiLoopInstrument(
        face_value=100.0,
        benchmark_rate_index_uid=index_uid,
    )
    asset = types.SimpleNamespace(
        uid=asset_uid,
        unique_identifier=asset_identifier,
        asset_type="bond",
    )
    weights = pd.DataFrame(
        [
            {
                "portfolio_uid": "portfolio-1",
                "portfolio_identifier": "fixture-portfolio",
                "portfolio_name": "Fixture Portfolio",
                "asset_identifier": asset_identifier,
                "asset_name": "M Bono 310529",
                "asset_ticker": asset_identifier,
                "weight": 1.0,
            }
        ]
    )

    monkeypatch.setattr(
        portfolio_router,
        "require_markets_runtime",
        lambda **_kwargs: {"runtime": "ready"},
    )
    monkeypatch.setattr(
        curve_controller,
        "validate_market_data_set_key",
        lambda value: str(value or "default"),
    )
    monkeypatch.setattr(
        curve_controller.snapshot,
        "build_selection_snapshot",
        lambda **_kwargs: snapshot.SelectionSnapshot(
            group_uids=["group-1"],
            groups=pd.DataFrame([{"group_uid": "group-1", "display_name": "Group"}]),
            portfolios=pd.DataFrame(
                [
                    {
                        "portfolio_uid": "portfolio-1",
                        "portfolio_identifier": "fixture-portfolio",
                        "portfolio": "Fixture Portfolio",
                    }
                ]
            ),
            weights=weights,
        ),
    )
    monkeypatch.setattr(
        curve_controller.valuation_service,
        "resolve_assets_by_identifier",
        lambda identifiers, resolver=None: ({asset_identifier: asset}, []),
    )
    monkeypatch.setattr(
        curve_controller.valuation_service,
        "load_current_instruments",
        lambda assets, loader=None: ({asset_uid: instrument}, []),
    )
    monkeypatch.setattr(
        curve_controller.valuation_service,
        "read_latest_valmer_quotes",
        lambda identifiers, as_of=None, reader=None: (
            pd.DataFrame(
                [
                    {
                        "time_index": pd.Timestamp("2026-06-30T23:59:59Z"),
                        "asset_identifier": asset_identifier,
                        "dirty_price": 101.0,
                    }
                ]
            ),
            [],
        ),
    )

    from msm.api.indices import Index
    from msm_pricing.api.curve_building_details import CurveBuildingDetails
    from msm_pricing.api.curves import Curve
    from msm_pricing.api.index_convention_details import IndexConventionDetails
    from msm_pricing.api.market_data_bindings import (
        PricingMarketDataSet,
        PricingMarketDataSetBinding,
        PricingMarketDataSetCurveBinding,
    )
    from msm_pricing.data_interface import MSDataInterface
    from msm_pricing.pricing_engine import resolvers as pricing_resolvers

    monkeypatch.setattr(
        Index,
        "get_by_uid",
        staticmethod(lambda uid: pytest.fail("index rows must be prefetched in bulk")),
    )
    monkeypatch.setattr(
        IndexConventionDetails,
        "get_by_index_uid",
        staticmethod(lambda uid: pytest.fail("index conventions must be prefetched in bulk")),
    )
    monkeypatch.setattr(
        PricingMarketDataSet,
        "resolve_uid",
        staticmethod(lambda market_data_set=None: market_data_set_uid),
    )
    monkeypatch.setattr(
        PricingMarketDataSet,
        "get_by_uid",
        staticmethod(
            lambda uid: types.SimpleNamespace(
                uid=uid,
                set_key="default",
                display_name="Default",
            )
        ),
    )
    monkeypatch.setattr(
        PricingMarketDataSetBinding,
        "get_by_set_and_concept",
        staticmethod(
            lambda **_kwargs: types.SimpleNamespace(
                uid=source_binding_uid,
                storage_table_uid=curve_storage_uid,
                storage_table_identifier="ms_markets__discountcurvests",
            )
        ),
    )
    curve_selection_calls = []

    def fake_curve_binding_filter(**kwargs):
        curve_selection_calls.append(kwargs)
        assert str(kwargs["market_data_set_uid"]) == str(market_data_set_uid)
        assert kwargs["status"] == "ACTIVE"
        return [
            types.SimpleNamespace(
                uid=curve_binding_uid,
                market_data_set_uid=market_data_set_uid,
                role_key="z_spread_base",
                selector_type="index",
                selector_key=str(index_uid),
                quote_side="mid",
                curve_uid=curve_uid,
            )
        ]

    monkeypatch.setattr(
        PricingMarketDataSetCurveBinding,
        "filter",
        staticmethod(fake_curve_binding_filter),
    )
    monkeypatch.setattr(
        PricingMarketDataSetCurveBinding,
        "get_index_curve_selection",
        staticmethod(lambda **_kwargs: pytest.fail("single binding fallback must not run")),
    )
    monkeypatch.setattr(
        PricingMarketDataSetCurveBinding,
        "resolve_index_curve_uid",
        staticmethod(lambda **_kwargs: pytest.fail("curve uid fallback must not run")),
    )
    curve_binding_calls = []
    historical_curve_calls = []
    curve_row = types.SimpleNamespace(
        uid=curve_uid,
        unique_identifier="VALMER_MXN_GOVERNMENT_BOND",
        curve_type="discount",
        interpolation_method="log_linear_discount",
        compounding="compounded_annual",
        source="fixture",
    )
    monkeypatch.setattr(Curve, "get_by_uid", staticmethod(lambda uid: curve_row))
    monkeypatch.setattr(
        Curve,
        "get_discount_curve_nodes",
        staticmethod(lambda **_kwargs: pytest.fail("curve node fallback must not run")),
    )
    curve_observation = {
        "curve_identifier": "VALMER_MXN_GOVERNMENT_BOND",
        "time_index": dt.datetime(2026, 6, 30, tzinfo=dt.UTC),
        "nodes": [
            {"days_to_maturity": 365, "zero": 0.09},
            {"days_to_maturity": 3650, "zero": 0.095},
        ],
        "key_nodes": [
            {
                "days_to_maturity": 365,
                "maturity_date": "2027-06-30",
                "asset_identifier": "M_BONOS_KEY_NODE_1Y",
                "instrument_type": "fixed_rate_bond",
                "helper_type": "fixed_rate_bond_helper",
                "quote": 101.25,
                "quote_type": "clean_price",
                "quote_unit": "price_per_100",
                "quote_side": "mid",
                "yield": 0.09,
                "yield_type": "yield_to_maturity",
                "yield_unit": "decimal",
            },
            {
                "days_to_maturity": 3650,
                "maturity_date": "2036-06-27",
                "asset_identifier": "M_BONOS_KEY_NODE_10Y",
                "instrument_type": "fixed_rate_bond",
                "helper_type": "fixed_rate_bond_helper",
                "quote": 99.5,
                "quote_type": "clean_price",
                "quote_unit": "price_per_100",
                "quote_side": "mid",
                "yield": 0.095,
                "yield_type": "yield_to_maturity",
                "yield_unit": "decimal",
            },
        ],
        "metadata_json": {},
    }
    monkeypatch.setattr(
        MSDataInterface,
        "get_historical_discount_curve_observation",
        lambda self, curve_name, target_date, **_kwargs: (
            curve_observation,
            dt.datetime(2026, 6, 30, tzinfo=dt.UTC),
        ),
    )
    monkeypatch.setattr(
        MSDataInterface,
        "get_historical_discount_curve",
        lambda *args, **kwargs: pytest.fail("node-only curve read must not run"),
    )
    curve_building_details = types.SimpleNamespace(
        curve_uid=curve_uid,
        builder_type="zero_rate_curve",
        quote_convention="zero_rate",
        rate_unit="decimal",
        day_counter_code="Actual365Fixed",
        calendar_code="TARGET",
        interpolation_method="log_linear_discount",
        compounding="continuous",
        compounding_frequency=None,
        extrapolation_policy="enabled",
    )
    monkeypatch.setattr(
        CurveBuildingDetails,
        "get_by_curve_uid",
        staticmethod(lambda uid: curve_building_details),
    )
    _patch_pricing_valuation_context(
        monkeypatch,
        index_uid=index_uid,
        market_data_set_uid=market_data_set_uid,
        curve_binding_uid=curve_binding_uid,
        curve_uid=curve_uid,
        curve_storage_uid=curve_storage_uid,
        curve_row=curve_row,
        curve_observation=curve_observation,
        curve_building_details=curve_building_details,
        valuation_dt=dt.datetime(2026, 6, 30, tzinfo=dt.UTC),
        curve_binding_calls=curve_binding_calls,
        historical_curve_calls=historical_curve_calls,
    )

    def fake_resolve_pricing_curve(**_kwargs):
        import QuantLib as ql

        ref = ql.Date(valuation_date.day, valuation_date.month, valuation_date.year)
        base = ql.FlatForward(ref, 0.09, ql.Actual365Fixed(), ql.Continuous)
        base.enableExtrapolation()
        return ql.YieldTermStructureHandle(base)

    monkeypatch.setattr(
        pricing_resolvers,
        "resolve_pricing_curve",
        fake_resolve_pricing_curve,
    )

    response = portfolio_router.curve_scenario_run(
        CurveScenarioRequest(
            group_uids=["group-1"],
            portfolio_uids=["portfolio-1"],
            portfolio_notional=1_000_000.0,
            valuation_date=valuation_date,
            market_data_set="default",
            scenario_name="M_BONOS_310529 smoke",
            curve_bumps={"VALMER_MXN_GOVERNMENT_BOND": {"parallel_bp": 50.0}},
            use_latest_curve_observation=False,
            include_curve_nodes=False,
            include_par_curve=False,
            carry_days=30,
        )
    )

    assert response.status == "ready"
    assert any(
        call.get("market_data_set_uid") == market_data_set_uid
        and call.get("binding_keys") == (f"z_spread_base:index:{index_uid}:mid",)
        and call.get("status") == "ACTIVE"
        for call in curve_binding_calls
    )
    assert response.total_base_price == 1_010_000.0
    assert response.total_scenario_price == 1_010_000.0
    error_rows = response.frames["pricing_errors"]["rows"]
    assert not any("PricingMarketDataSetTable" in str(row) for row in error_rows)
    assert not any("PricingMarketDataSetCurveBinding" in str(row) for row in error_rows)
    assert error_rows == []
    curve_rows = response.frames["curve_requirements"]["rows"]
    assert response.frames["curve_requirements"]["columns"][:4] == [
        "portfolio_name",
        "portfolio_identifier",
        "asset_identifier",
        "asset_name",
    ]
    assert curve_rows[0]["portfolio_name"] == "Fixture Portfolio"
    assert curve_rows[0]["role_key"] == "z_spread_base"
    assert curve_rows[0]["quote_side"] == "mid"
    assert curve_rows[0]["curve_identifier"] == "VALMER_MXN_GOVERNMENT_BOND"
    assert "line_index" not in curve_rows[0]
    assert "line_id" not in curve_rows[0]
    assert "source_label" not in curve_rows[0]
    assert "curve_selection_binding_uid" not in curve_rows[0]
    price_rows = response.frames["price_breakdown"]["rows"]
    assert response.frames["price_breakdown"]["columns"][:4] == [
        "portfolio_name",
        "portfolio_identifier",
        "asset_identifier",
        "asset_name",
    ]
    assert price_rows[0]["asset_identifier"] == asset_identifier
    assert price_rows[0]["observed_z_spread"] == 0.0
    assert "line_index" not in price_rows[0]
    assert "line_id" not in price_rows[0]
    assert "source_label" not in price_rows[0]
    scenario_price_rows = response.frames["scenario_price_breakdown"]["rows"]
    assert scenario_price_rows[0]["asset_identifier"] == asset_identifier
    assert scenario_price_rows[0]["market_value"] == 1_010_000.0


def test_curve_controller_service_e2e_m_bonos_310529_builds_bumped_curve_and_frames(
    monkeypatch,
):
    asset_uid = uuid.uuid4()
    index_uid = uuid.uuid4()
    market_data_set_uid = uuid.uuid4()
    source_binding_uid = uuid.uuid4()
    curve_binding_uid = uuid.uuid4()
    curve_uid = uuid.uuid4()
    curve_storage_uid = uuid.uuid4()
    asset_identifier = "M_BONOS_310529"
    valuation_date = dt.date(2026, 6, 30)
    valuation_dt = dt.datetime(2026, 6, 30, tzinfo=dt.UTC)
    instrument = CurveWorkflowInstrument(
        face_value=100.0,
        benchmark_rate_index_uid=index_uid,
    )
    asset = types.SimpleNamespace(
        uid=asset_uid,
        unique_identifier=asset_identifier,
        asset_type="bond",
    )
    weights = pd.DataFrame(
        [
            {
                "portfolio_uid": "portfolio-1",
                "portfolio_identifier": "fixture-portfolio",
                "portfolio_name": "Fixture Portfolio",
                "asset_identifier": asset_identifier,
                "asset_name": "M Bono 310529",
                "asset_ticker": asset_identifier,
                "weight": 1.0,
            }
        ]
    )
    snapshot_calls = []

    def fake_curve_selection_snapshot(**kwargs):
        snapshot_calls.append(kwargs)
        return snapshot.SelectionSnapshot(
            group_uids=["group-1"],
            groups=pd.DataFrame([{"group_uid": "group-1", "display_name": "Group"}]),
            portfolios=pd.DataFrame(
                [
                    {
                        "portfolio_uid": "portfolio-1",
                        "portfolio_identifier": "fixture-portfolio",
                        "portfolio": "Fixture Portfolio",
                    }
                ]
            ),
            weights=weights,
        )

    monkeypatch.setattr(
        curve_controller.snapshot,
        "build_selection_snapshot",
        fake_curve_selection_snapshot,
    )
    monkeypatch.setattr(
        curve_controller.valuation_service,
        "resolve_assets_by_identifier",
        lambda identifiers, resolver=None: ({asset_identifier: asset}, []),
    )
    monkeypatch.setattr(
        curve_controller.valuation_service,
        "load_current_instruments",
        lambda assets, loader=None: ({asset_uid: instrument}, []),
    )
    monkeypatch.setattr(
        curve_controller.valuation_service,
        "read_latest_valmer_quotes",
        lambda identifiers, as_of=None, reader=None: (
            pd.DataFrame(
                [
                    {
                        "time_index": pd.Timestamp("2026-06-30T23:59:59Z"),
                        "asset_identifier": asset_identifier,
                        "dirty_price": 101.0,
                    }
                ]
            ),
            [],
        ),
    )

    from msm.api.indices import Index
    from msm_pricing.api.curve_building_details import CurveBuildingDetails
    from msm_pricing.api.curves import Curve
    from msm_pricing.api.index_convention_details import IndexConventionDetails
    from msm_pricing.api.market_data_bindings import (
        PricingMarketDataSet,
        PricingMarketDataSetBinding,
        PricingMarketDataSetCurveBinding,
    )
    from msm_pricing.data_interface import MSDataInterface
    from msm_pricing.pricing_engine import resolvers as pricing_resolvers

    monkeypatch.setattr(
        Index,
        "get_by_uid",
        staticmethod(lambda uid: pytest.fail("index rows must be prefetched in bulk")),
    )
    monkeypatch.setattr(
        IndexConventionDetails,
        "get_by_index_uid",
        staticmethod(lambda uid: pytest.fail("index conventions must be prefetched in bulk")),
    )
    monkeypatch.setattr(
        PricingMarketDataSet,
        "resolve_uid",
        staticmethod(lambda market_data_set=None: market_data_set_uid),
    )
    monkeypatch.setattr(
        PricingMarketDataSet,
        "get_by_uid",
        staticmethod(
            lambda uid: types.SimpleNamespace(
                uid=uid,
                set_key="default",
                display_name="Default",
            )
        ),
    )
    monkeypatch.setattr(
        PricingMarketDataSetBinding,
        "get_by_set_and_concept",
        staticmethod(
            lambda **_kwargs: types.SimpleNamespace(
                uid=source_binding_uid,
                storage_table_uid=curve_storage_uid,
                storage_table_identifier="ms_markets__discountcurvests",
            )
        ),
    )
    curve_selection_calls = []

    def fake_curve_binding_filter(**kwargs):
        curve_selection_calls.append(kwargs)
        assert str(kwargs["market_data_set_uid"]) == str(market_data_set_uid)
        assert kwargs["status"] == "ACTIVE"
        return [
            types.SimpleNamespace(
                uid=curve_binding_uid,
                market_data_set_uid=market_data_set_uid,
                role_key="z_spread_base",
                selector_type="index",
                selector_key=str(index_uid),
                quote_side="mid",
                curve_uid=curve_uid,
            )
        ]

    monkeypatch.setattr(
        PricingMarketDataSetCurveBinding,
        "filter",
        staticmethod(fake_curve_binding_filter),
    )
    monkeypatch.setattr(
        PricingMarketDataSetCurveBinding,
        "get_index_curve_selection",
        staticmethod(lambda **_kwargs: pytest.fail("single binding fallback must not run")),
    )
    curve_uid_resolution_calls = []

    def fake_resolve_index_curve_uid(**kwargs):
        curve_uid_resolution_calls.append(kwargs)
        pytest.fail("curve uid fallback must not run")

    monkeypatch.setattr(
        PricingMarketDataSetCurveBinding,
        "resolve_index_curve_uid",
        staticmethod(fake_resolve_index_curve_uid),
    )
    curve_binding_calls = []
    historical_curve_calls = []
    curve_row = types.SimpleNamespace(
        uid=curve_uid,
        unique_identifier="VALMER_MXN_GOVERNMENT_BOND",
        curve_type="discount",
        interpolation_method="log_linear_discount",
        compounding="compounded_annual",
        source="fixture",
    )
    monkeypatch.setattr(Curve, "get_by_uid", staticmethod(lambda uid: curve_row))
    monkeypatch.setattr(
        Curve,
        "get_discount_curve_nodes",
        staticmethod(lambda **_kwargs: pytest.fail("curve node fallback must not run")),
    )
    data_interface_calls = []

    def _curve_observation():
        return {
            "curve_identifier": "VALMER_MXN_GOVERNMENT_BOND",
            "time_index": valuation_dt,
            "nodes": [
                {"days_to_maturity": 365, "zero": 0.09},
                {"days_to_maturity": 3650, "zero": 0.095},
            ],
            "key_nodes": [
                {
                    "days_to_maturity": 365,
                    "maturity_date": "2027-06-30",
                    "asset_identifier": "M_BONOS_KEY_NODE_1Y",
                    "instrument_type": "fixed_rate_bond",
                    "helper_type": "fixed_rate_bond_helper",
                    "quote": 101.25,
                    "quote_type": "clean_price",
                    "quote_unit": "price_per_100",
                    "quote_side": "mid",
                    "quote_source": "preciolimpio",
                    "source_quote_type": "clean_price",
                    "yield": 0.09,
                    "yield_type": "yield_to_maturity",
                    "yield_unit": "decimal",
                    "yield_source": "tasaderendimiento",
                    "face_value": 100.0,
                    "day_counter": "Actual360",
                },
                {
                    "days_to_maturity": 3650,
                    "maturity_date": "2036-06-27",
                    "asset_identifier": "M_BONOS_KEY_NODE_10Y",
                    "instrument_type": "fixed_rate_bond",
                    "helper_type": "fixed_rate_bond_helper",
                    "quote": 99.5,
                    "quote_type": "clean_price",
                    "quote_unit": "price_per_100",
                    "quote_side": "mid",
                    "quote_source": "preciolimpio",
                    "source_quote_type": "clean_price",
                    "yield": 0.095,
                    "yield_type": "yield_to_maturity",
                    "yield_unit": "decimal",
                    "yield_source": "tasaderendimiento",
                    "face_value": 100.0,
                    "day_counter": "Actual360",
                },
            ],
            "metadata_json": {},
        }

    def fake_get_historical_discount_curve_observation(self, curve_name, target_date, **_kwargs):
        data_interface_calls.append({"curve_name": curve_name, "target_date": target_date})
        return _curve_observation(), valuation_dt

    monkeypatch.setattr(
        MSDataInterface,
        "get_historical_discount_curve_observation",
        fake_get_historical_discount_curve_observation,
    )
    monkeypatch.setattr(
        MSDataInterface,
        "get_historical_discount_curve",
        lambda *args, **kwargs: pytest.fail("node-only curve read must not run"),
    )
    monkeypatch.setattr(
        MSDataInterface,
        "get_latest_discount_curve",
        lambda *args, **kwargs: pytest.fail("node-only latest curve read must not run"),
    )
    curve_building_details = types.SimpleNamespace(
        curve_uid=curve_uid,
        builder_type="bond_helper_bootstrap",
        quote_convention="key_node_quote",
        rate_unit="key_node_unit",
        day_counter_code="Actual365Fixed",
        calendar_code="TARGET",
        interpolation_method="log_linear_discount",
        compounding="continuous",
        compounding_frequency=None,
        extrapolation_policy="enabled",
        builder_payload={
            "output_quote_type": "zero_rate",
            "output_quote_unit": "decimal",
        },
    )
    monkeypatch.setattr(
        CurveBuildingDetails,
        "get_by_curve_uid",
        staticmethod(lambda uid: curve_building_details),
    )
    _patch_pricing_valuation_context(
        monkeypatch,
        index_uid=index_uid,
        market_data_set_uid=market_data_set_uid,
        curve_binding_uid=curve_binding_uid,
        curve_uid=curve_uid,
        curve_storage_uid=curve_storage_uid,
        curve_row=curve_row,
        curve_observation=_curve_observation(),
        curve_building_details=curve_building_details,
        valuation_dt=valuation_dt,
        curve_binding_calls=curve_binding_calls,
        historical_curve_calls=historical_curve_calls,
    )
    pricing_curve_calls = []

    def fake_resolve_pricing_curve(**kwargs):
        pricing_curve_calls.append(kwargs)
        assert kwargs["valuation_date"] == valuation_dt
        assert kwargs["market_data_set"] == "default"
        assert kwargs["curve_uid"] == curve_uid
        assert kwargs["validate_curve_type"] is False
        # Canonical base handle: a flat 9% continuously-compounded curve. The scenario
        # handle is this same curve with the bump overlaid, so both share one convention.
        import QuantLib as ql

        ref = ql.Date(valuation_date.day, valuation_date.month, valuation_date.year)
        base = ql.FlatForward(ref, 0.09, ql.Actual365Fixed(), ql.Continuous)
        base.enableExtrapolation()
        return ql.YieldTermStructureHandle(base)

    monkeypatch.setattr(
        pricing_resolvers,
        "resolve_pricing_curve",
        fake_resolve_pricing_curve,
    )

    result = curve_controller.run_curve_scenario(
        group_uids=["group-1"],
        portfolio_uids=["portfolio-1"],
        portfolio_notional=1_000_000.0,
        valuation_date=valuation_date,
        market_data_set="default",
        scenario_name="M_BONOS_310529 +50bp",
        curve_bumps={"VALMER_MXN_GOVERNMENT_BOND": {"parallel_bp": 50.0}},
        include_curve_nodes=True,
        include_par_curve=True,
        carry_days=30,
        use_cache=False,
    )

    assert result.errors == []
    assert any(
        call.get("market_data_set_uid") == market_data_set_uid
        and call.get("binding_keys") == (f"z_spread_base:index:{index_uid}:mid",)
        and call.get("status") == "ACTIVE"
        for call in curve_binding_calls
    )
    assert curve_uid_resolution_calls == []
    assert any(
        call.get("curve_names") == ("VALMER_MXN_GOVERNMENT_BOND",)
        and call.get("target_date") == valuation_dt
        for call in historical_curve_calls
    )
    assert pricing_curve_calls == []
    assert instrument._z_spread_calls == []
    assert result.price_breakdown.loc[0, "observed_z_spread"] == 0.0
    assert snapshot_calls[0]["include_portfolio_values"] is False
    assert snapshot_calls[0]["include_maturity_quotes"] is False

    requirement = result.curve_requirements.iloc[0].to_dict()
    assert requirement["asset_identifier"] == asset_identifier
    assert requirement["curve_role"] == "benchmark"
    assert requirement["role_key"] == "z_spread_base"
    assert requirement["quote_side"] == "mid"
    assert requirement["curve_selection_binding_uid"] == str(curve_binding_uid)
    assert requirement["index_identifier"] == "CETE_28"
    assert requirement["curve_identifier"] == "VALMER_MXN_GOVERNMENT_BOND"
    assert requirement["curve_builder_type"] == "bond_helper_bootstrap"
    assert requirement["status"] == "ready"

    base_node = result.base_curve_nodes.loc[
        result.base_curve_nodes["days_to_maturity"] == 365
    ].iloc[0]
    bumped_node = result.bumped_curve_nodes.loc[
        result.bumped_curve_nodes["days_to_maturity"] == 365
    ].iloc[0]
    assert base_node["node_yield"] == pytest.approx(0.09)
    assert base_node["asset_identifier"] == "M_BONOS_KEY_NODE_1Y"
    assert base_node["quote_type"] == "clean_price"
    assert base_node["yield"] == pytest.approx(0.09)
    assert base_node["bump_bp"] == pytest.approx(0.0)
    assert bumped_node["node_yield"] == pytest.approx(0.095)
    assert bumped_node["yield"] == pytest.approx(0.095)
    assert bumped_node["bump_bp"] == pytest.approx(50.0)

    # Scenario pricing uses a handle rebuilt from bumped input node yields. The 1Y node
    # moves from 9.0% to 9.5%, so the price falls.
    import math

    expected_base = 1_000_000.0 * math.exp(-0.09)
    expected_scenario = 1_000_000.0 * math.exp(-0.095)
    assert result.total_base_price == pytest.approx(expected_base, rel=1e-6)
    assert result.total_scenario_price == pytest.approx(expected_scenario, rel=1e-6)
    assert result.total_scenario_price < result.total_base_price
    assert result.price_breakdown.loc[0, "market_value"] == pytest.approx(expected_base, rel=1e-6)
    assert result.scenario_price_breakdown.loc[0, "market_value"] == pytest.approx(
        expected_scenario, rel=1e-6
    )
    assert result.line_impacts.loc[0, "npv_impact"] == pytest.approx(
        expected_scenario - expected_base, rel=1e-6
    )
    assert result.portfolio_impacts.loc[0, "npv_impact"] == pytest.approx(
        expected_scenario - expected_base, rel=1e-6
    )
    # A node-yield bump changes NPV, not the projected coupon amounts, so carry is flat.
    assert result.carry_impacts.loc[0, "carry_impact"] == pytest.approx(0.0, abs=1e-6)
    assert not result.par_curve_points.empty

    frames = curve_controller.result_frames(result)
    payloads = {key: value.model_dump(mode="json", by_alias=True) for key, value in frames.items()}
    for frame_key in (
        "curve_requirements",
        "base_curve_nodes",
        "bumped_curve_nodes",
        "par_curve_points",
        "effective_curve_dates",
        "price_breakdown",
        "scenario_price_breakdown",
        "line_impacts",
        "portfolio_impacts",
        "carry_impacts",
    ):
        assert payloads[frame_key]["rows"], frame_key
    assert payloads["pricing_errors"]["rows"] == []

    # Regression guard for the base-vs-scenario convention bug: with no shock the
    # scenario handle is the base handle, so the price must equal the base exactly.
    no_shock = curve_controller.run_curve_scenario(
        group_uids=["group-1"],
        portfolio_uids=["portfolio-1"],
        portfolio_notional=1_000_000.0,
        valuation_date=valuation_date,
        market_data_set="default",
        scenario_name="no shock",
        include_curve_nodes=False,
        include_par_curve=False,
        carry_days=30,
        use_cache=False,
    )
    assert no_shock.errors == []
    assert no_shock.total_scenario_price == no_shock.total_base_price
    assert no_shock.line_impacts.loc[0, "npv_impact"] == 0.0

    latest_curve = curve_controller.run_curve_scenario(
        group_uids=["group-1"],
        portfolio_uids=["portfolio-1"],
        portfolio_notional=1_000_000.0,
        valuation_date=valuation_date,
        market_data_set="default",
        scenario_name="latest curve observation",
        include_curve_nodes=True,
        include_par_curve=False,
        use_latest_curve_observation=True,
        carry_days=30,
        use_cache=False,
    )
    assert latest_curve.errors == []
    latest_observation_call = historical_curve_calls[-1]
    assert latest_observation_call["curve_names"] == ("VALMER_MXN_GOVERNMENT_BOND",)
    assert latest_observation_call["target_date"] > valuation_dt
    assert latest_curve.effective_curve_dates.iloc[0]["effective_curve_date"] == valuation_dt

    legacy_top_level_bump = curve_controller.run_curve_scenario(
        group_uids=["group-1"],
        portfolio_uids=["portfolio-1"],
        portfolio_notional=1_000_000.0,
        valuation_date=valuation_date,
        market_data_set="default",
        scenario_name="legacy top-level bump ignored",
        parallel_bp=50.0,
        include_curve_nodes=False,
        include_par_curve=False,
        carry_days=30,
        use_cache=False,
    )
    assert any(error["stage"] == "curve_bump" for error in legacy_top_level_bump.errors)
    assert legacy_top_level_bump.total_scenario_price == legacy_top_level_bump.total_base_price
    assert legacy_top_level_bump.line_impacts.loc[0, "npv_impact"] == 0.0


def test_curve_carry_impacts_keeps_base_and_scenario_columns():
    valuation_date = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    base_cashflows = pd.DataFrame(
        [
            {
                "source_label": "BBVAGLP",
                "payment_date": dt.datetime(2026, 2, 1, tzinfo=dt.UTC),
                "amount": 100.0,
            }
        ]
    )
    scenario_cashflows = pd.DataFrame(
        [
            {
                "source_label": "BBVAGLP",
                "payment_date": dt.datetime(2026, 2, 1, tzinfo=dt.UTC),
                "amount": 110.0,
            }
        ]
    )

    carry = curve_controller.carry_impacts_table(
        base_cashflows,
        scenario_cashflows,
        valuation_date=valuation_date,
        carry_days=90,
        scenario_name="Parallel 50bp",
    )

    assert carry.loc[0, "base_carry"] == 100.0
    assert carry.loc[0, "scenario_carry"] == 110.0
    assert carry.loc[0, "carry_impact"] == 10.0


def test_portfolio_competition_runtime_profile_is_limited_to_analytics():
    from msm.models import (
        IndexDatasetAvailabilityTable,
        IndexFormulaDefinitionTable,
        IndexFormulaInputTable,
        PortfolioGroupMembershipTable,
        PortfolioGroupTable,
        PortfolioTable,
    )
    from msm.time_index.assets.storage import AssetSnapshotsStorage
    from msm_portfolios.time_index.portfolios.storage import PortfolioWeightsStorage

    models = runtime.markets_analytics_models()

    assert models == [
        PortfolioTable,
        PortfolioGroupTable,
        PortfolioGroupMembershipTable,
        AssetSnapshotsStorage,
        PortfolioWeightsStorage,
        IndexFormulaDefinitionTable,
        IndexFormulaInputTable,
        IndexDatasetAvailabilityTable,
    ]


def test_portfolio_competition_core_runtime_extends_valmer_market_profile():
    from valmer_connectors.data_nodes.canonical_index_values import (
        DailyIndexValuesStorage,
    )

    selectors = runtime.markets_analytics_market_model_selectors()
    selector_names = [
        selector if isinstance(selector, str) else selector.__name__ for selector in selectors
    ]

    assert selector_names[:4] == ["AssetType", "Asset", "IndexType", "Index"]
    assert "ValmerAssetDetailsTable" in selector_names
    assert "ValmerVectorPricesStorage" in selector_names
    assert DailyIndexValuesStorage in selectors
    assert "PortfolioTable" in selector_names
    assert "PortfolioWeightsStorage" in selector_names


def test_portfolio_competition_core_runtime_passes_only_project_extras_to_valmer(
    monkeypatch,
):
    calls = []

    def fake_valmer_markets_models(*, extra_markets_models):
        calls.append(extra_markets_models)
        return ["ValmerModel", *extra_markets_models]

    fake_module = types.SimpleNamespace(_valmer_markets_models=fake_valmer_markets_models)
    monkeypatch.setitem(sys.modules, "valmer_connectors.instruments.bootstrap", fake_module)
    monkeypatch.setattr(
        runtime,
        "markets_analytics_models",
        lambda: ["PortfolioModelA", "PortfolioModelB"],
    )

    assert runtime.markets_analytics_market_model_selectors() == [
        "AssetType",
        "Asset",
        "IndexType",
        "Index",
        "ValmerModel",
        "PortfolioModelA",
        "PortfolioModelB",
    ]
    assert calls == [["PortfolioModelA", "PortfolioModelB"]]


def test_markets_analytics_runtime_schema_batches_use_canonical_resolvers():
    batches = runtime.markets_analytics_runtime_schema_batches()

    assert batches["core"] == [
        "AssetTypeTable",
        "AssetTable",
        "IndexTypeTable",
        "IndexTable",
        "IndexDatasetAvailabilityTable",
        "IndexFormulaDefinitionTable",
        "IndexFormulaInputTable",
        "CalendarTable",
        "SignalMetadataTable",
        "PortfolioTable",
        "PortfolioGroupTable",
        "PortfolioGroupMembershipTable",
        "AssetSnapshotsStorage",
        "ValmerAssetDetailsTable",
        "ValmerVectorPricesStorage",
        "IndexValuesStorage_1d",
        "PortfolioWeightsStorage",
    ]
    assert batches["pricing"] == [
        "AssetTable",
        "IndexTypeTable",
        "IndexTable",
        "IndexConventionDetailsTable",
        "CurveTable",
        "CurveBuildingDetailsTable",
        "AssetCurrentPricingDetailsTable",
        "PricingMarketDataSetTable",
        "PricingMarketDataSetBindingTable",
        "PricingMarketDataSetCurveBindingTable",
        "DiscountCurvesStorage",
        "IndexFixingsStorage",
        "AssetPricingDetailsStorage",
    ]


def test_runtime_bootstrap_short_circuits_after_first_success(monkeypatch):
    calls = []
    fake_module = types.SimpleNamespace(
        bootstrap_runtime=lambda **kwargs: calls.append(kwargs) or {"runtime": "attached"}
    )

    monkeypatch.setitem(sys.modules, "valmer_connectors.instruments.bootstrap", fake_module)
    monkeypatch.setattr(runtime, "_BOOTSTRAPPED", False)
    monkeypatch.setattr(runtime, "_BOOTSTRAP_RESULT", None)
    monkeypatch.setattr(runtime, "_STATIC_ROWS_SEEDED", False)
    monkeypatch.setattr(runtime, "_project_extra_models", lambda: ["ModelA"])

    first = runtime.bootstrap(timeout=(1.0, 2.0))
    second = runtime.bootstrap(timeout=(3.0, 4.0))

    assert first == {"runtime": "attached"}
    assert second == first
    assert len(calls) == 1
    assert calls[0]["extra_markets_models"] == ["ModelA"]
    assert calls[0]["seed_static_rows"] is False
    assert calls[0]["timeout"] == (1.0, 2.0)


def test_runtime_bootstrap_can_seed_after_attach_only(monkeypatch):
    calls = []
    fake_module = types.SimpleNamespace(
        bootstrap_runtime=lambda **kwargs: (
            calls.append(kwargs) or {"seed_static_rows": kwargs["seed_static_rows"]}
        )
    )

    monkeypatch.setitem(sys.modules, "valmer_connectors.instruments.bootstrap", fake_module)
    monkeypatch.setattr(runtime, "_BOOTSTRAPPED", False)
    monkeypatch.setattr(runtime, "_BOOTSTRAP_RESULT", None)
    monkeypatch.setattr(runtime, "_STATIC_ROWS_SEEDED", False)
    monkeypatch.setattr(runtime, "_project_extra_models", lambda: ["ModelA"])

    runtime.bootstrap()
    runtime.bootstrap(seed_static_rows=True)
    runtime.bootstrap(seed_static_rows=True)

    assert [call["seed_static_rows"] for call in calls] == [False, True]


def test_api_runtime_warmup_does_not_block_health_readiness(monkeypatch, caplog):
    _reset_api_dependency_runtime(monkeypatch)
    caplog.set_level(logging.INFO, logger=api_dependencies.__name__)
    core_entered = threading.Event()
    core_release = threading.Event()
    pricing_entered = threading.Event()
    pricing_release = threading.Event()
    captured = {"core": {}, "pricing": {}}

    def fake_core_bootstrap(**kwargs):
        captured["core"].update(kwargs)
        core_entered.set()
        core_release.wait(timeout=5.0)
        return {"runtime": "core-ready"}

    def fake_bootstrap(**kwargs):
        captured["pricing"].update(kwargs)
        pricing_entered.set()
        pricing_release.wait(timeout=5.0)
        return {"runtime": "ready", "seed_static_rows": kwargs["seed_static_rows"]}

    monkeypatch.setattr(
        api_dependencies.runtime,
        "bootstrap_markets_analytics_core",
        fake_core_bootstrap,
    )
    monkeypatch.setattr(api_dependencies.runtime, "bootstrap", fake_bootstrap)
    monkeypatch.setattr(
        api_dependencies.runtime,
        "markets_analytics_models",
        lambda: ["PortfolioCompetitionModel"],
    )
    monkeypatch.setattr(
        api_dependencies.runtime,
        "markets_analytics_runtime_schema_batches",
        lambda: {
            "core": ["AssetTable", "PortfolioTable"],
            "pricing": ["CurveTable", "DiscountCurvesStorage"],
        },
    )

    api_dependencies.start_markets_runtime_warmup()

    assert core_entered.wait(timeout=1.0)
    starting_status = api_dependencies.runtime_status()
    assert starting_status["status"] == "starting"
    assert starting_status["stages"] == [
        {
            "key": "core",
            "label": "Markets and portfolio data",
            "status": "starting",
            "detail": "Resolving and attaching 2 registered MetaTables.",
            "model_count": 2,
            "models": ["AssetTable", "PortfolioTable"],
            "elapsed_seconds": starting_status["stages"][0]["elapsed_seconds"],
        },
        {
            "key": "pricing",
            "label": "Pricing and curves",
            "status": "not_started",
            "detail": "Waiting for the preceding runtime stage.",
            "model_count": 2,
            "models": ["CurveTable", "DiscountCurvesStorage"],
            "elapsed_seconds": None,
        },
    ]
    with pytest.raises(RuntimeError, match="Markets runtime is still starting"):
        api_dependencies.require_markets_runtime(timeout=0.01)
    with pytest.raises(RuntimeError, match="Portfolio runtime is still starting"):
        api_dependencies.require_core_markets_runtime(timeout=0.01)

    core_release.set()
    assert pricing_entered.wait(timeout=1.0)
    assert api_dependencies._CORE_RUNTIME_READY.wait(timeout=1.0)
    assert api_dependencies.require_core_markets_runtime() == {"runtime": "core-ready"}
    assert api_dependencies.runtime_status()["core_status"] == "ready"
    pricing_status = api_dependencies.runtime_status()
    assert pricing_status["status"] == "starting"
    assert [stage["status"] for stage in pricing_status["stages"]] == [
        "ready",
        "starting",
    ]

    pricing_release.set()
    assert api_dependencies._RUNTIME_READY.wait(timeout=1.0)
    assert api_dependencies.runtime_status()["status"] == "ready"
    assert api_dependencies.require_markets_runtime() == {
        "runtime": "ready",
        "seed_static_rows": False,
    }
    assert captured["core"]["timeout"] == api_dependencies.DEFAULT_RUNTIME_TIMEOUT
    assert captured["pricing"]["extra_markets_models"] == ["PortfolioCompetitionModel"]
    log_messages = [record.getMessage() for record in caplog.records]
    assert any(
        "analytics_runtime_stage_started stage=core model_count=2 "
        "models=AssetTable,PortfolioTable" in message
        for message in log_messages
    )
    assert any(
        "analytics_runtime_stage_completed stage=core" in message for message in log_messages
    )
    assert any(
        "analytics_runtime_stage_started stage=pricing model_count=2 "
        "models=CurveTable,DiscountCurvesStorage" in message
        for message in log_messages
    )
    assert any(
        "analytics_runtime_stage_completed stage=pricing" in message for message in log_messages
    )


def test_api_runtime_default_gate_waits_for_warmup(monkeypatch):
    _reset_api_dependency_runtime(monkeypatch)
    entered = threading.Event()
    release = threading.Event()

    def fake_bootstrap(**_kwargs):
        entered.set()
        release.wait(timeout=5.0)
        return {"runtime": "ready"}

    monkeypatch.setattr(
        api_dependencies.runtime,
        "bootstrap_markets_analytics_core",
        lambda **_kwargs: {"runtime": "core-ready"},
    )
    monkeypatch.setattr(api_dependencies.runtime, "bootstrap", fake_bootstrap)

    api_dependencies.start_markets_runtime_warmup()

    assert entered.wait(timeout=1.0)
    result: dict[str, object] = {}
    done = threading.Event()

    def wait_for_runtime():
        try:
            result["value"] = api_dependencies.require_markets_runtime()
        except BaseException as exc:  # pragma: no cover - asserted through result.
            result["error"] = exc
        finally:
            done.set()

    thread = threading.Thread(target=wait_for_runtime)
    thread.start()
    assert not done.wait(timeout=0.05)

    release.set()

    assert done.wait(timeout=1.0)
    thread.join(timeout=1.0)
    assert result == {"value": {"runtime": "ready"}}


def test_snapshot_frames_derives_analysis_tables_without_reloading(monkeypatch):
    monkeypatch.setattr(
        analytics.snapshot,
        "build_selection_snapshot",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("must not reload snapshot")),
    )
    selection = snapshot.SelectionSnapshot(
        group_uids=["group-1"],
        groups=pd.DataFrame([{"group_uid": "group-1", "display_name": "Group 1"}]),
        portfolios=pd.DataFrame(
            [
                {
                    "portfolio_uid": "portfolio-1",
                    "portfolio_identifier": "p1",
                    "portfolio": "P1",
                }
            ]
        ),
        weights=pd.DataFrame(
            [
                {
                    "portfolio_name": "P1",
                    "asset_identifier": "CETES_001",
                    "asset_name": "Cetes",
                    "asset_ticker": "CETES",
                    "weight": 0.75,
                },
                {
                    "portfolio_name": "P1",
                    "asset_identifier": "MBONO_001",
                    "asset_name": "Mbono",
                    "asset_ticker": "MBONO",
                    "weight": 0.25,
                },
            ]
        ),
        values_long=pd.DataFrame(
            [
                {
                    "time_index": pd.Timestamp("2026-01-01"),
                    "portfolio_name": "P1",
                    "close": 100.0,
                },
                {
                    "time_index": pd.Timestamp("2026-01-02"),
                    "portfolio_name": "P1",
                    "close": 101.0,
                },
                {
                    "time_index": pd.Timestamp("2026-01-03"),
                    "portfolio_name": "P1",
                    "close": 102.0,
                },
            ]
        ),
        values_wide=pd.DataFrame(
            {"P1": [100.0, 101.0, 102.0]},
            index=pd.date_range("2026-01-01", periods=3),
        ),
        maturity_quotes=pd.DataFrame(
            [
                {
                    "asset_identifier": "CETES_001",
                    "days_to_maturity": 30,
                    "yield_rate": 9.25,
                    "time_index": pd.Timestamp("2026-01-03T00:00:00Z"),
                }
            ]
        ),
    )

    frames = analytics.snapshot_frames(
        selection,
        tokens=["CETES"],
        windows=[2],
        correlation_min_periods=2,
    )

    assert {
        "weights_by_token",
        "maturity_buckets",
        "missing_maturity_rows",
        "instrument_yields",
        "rolling_leaders",
        "correlation",
    }.issubset(frames)
    token_rows = frames["weights_by_token"].model_dump(mode="json")["rows"]
    assert any(row["token"] == "CETES" and row["weight"] == 0.75 for row in token_rows)
    yield_rows = frames["instrument_yields"].model_dump(mode="json")["rows"]
    yields_by_asset = {row["asset_identifier"]: row for row in yield_rows}
    assert yields_by_asset["CETES_001"] == {
        "asset_identifier": "CETES_001",
        "instrument_yield": pytest.approx(0.0925),
        "instrument_yield_unit": "decimal",
        "instrument_yield_source": "valmer_vector.yield_rate",
        "instrument_yield_as_of": "2026-01-03T00:00:00+00:00",
        "instrument_yield_status": "available",
    }
    assert yields_by_asset["MBONO_001"]["instrument_yield"] is None
    assert yields_by_asset["MBONO_001"]["instrument_yield_status"] == "missing"


def test_overview_frames_exclude_extraction_state():
    selection = snapshot.SelectionSnapshot(
        group_uids=["group-1"],
        groups=pd.DataFrame([{"group_uid": "group-1", "display_name": "Group 1"}]),
        portfolios=pd.DataFrame([{"portfolio_uid": "portfolio-1", "portfolio": "Portfolio 1"}]),
    )

    frames = analytics.snapshot_frames(selection, sections=["overview"])

    assert set(frames) == {"selected_groups", "selected_portfolios"}


def test_maturity_inputs_use_registered_pricing_details_before_quote_fields(monkeypatch):
    asset_uid = uuid.uuid4()
    asset = types.SimpleNamespace(
        uid=asset_uid,
        unique_identifier="M_BONOS_270603",
        asset_type="bond",
    )
    instrument = types.SimpleNamespace(
        maturity_date=dt.date(2027, 6, 3),
        issue_date=dt.date(2024, 6, 3),
        face_value=100.0,
    )
    weights = pd.DataFrame(
        [
            {
                "portfolio_name": "P1",
                "asset_identifier": "M_BONOS_270603",
                "weight": 1.0,
            }
        ]
    )
    monkeypatch.setattr(
        snapshot.pricing_assets,
        "resolve_assets_by_identifier",
        lambda identifiers: ({"M_BONOS_270603": asset}, []),
    )
    monkeypatch.setattr(
        snapshot.pricing_assets,
        "load_current_instruments",
        lambda assets: ({asset_uid: instrument}, []),
    )
    monkeypatch.setattr(
        snapshot.vector_quotes,
        "read_valmer_last_observation",
        lambda *_args, **_kwargs: pd.DataFrame({"duration": [1.0]}),
    )
    monkeypatch.setattr(
        snapshot,
        "_valmer_asset_detail_maturity_fields",
        lambda identifiers: pd.DataFrame(),
    )

    maturity_inputs = snapshot.load_maturity_quotes(
        weights,
        as_of=dt.datetime(2026, 6, 29, tzinfo=dt.UTC),
    )
    summary = analytics_tables.maturity_warning_summary(
        weights,
        maturity_inputs,
        valuation_date=dt.date(2026, 6, 29),
    )

    assert maturity_inputs.loc[0, "maturity_date"] == dt.date(2027, 6, 3)
    assert maturity_inputs.loc[0, "pricing_details_status"] == "available"
    assert summary["rows_with_maturity"] == 1
    assert summary["rows_missing_maturity"] == 0


def test_maturity_inputs_use_valmer_asset_details_when_pricing_details_missing(monkeypatch):
    asset_uid = uuid.uuid4()
    asset = types.SimpleNamespace(
        uid=asset_uid,
        unique_identifier="BI_CETES_260723",
        asset_type="unclassified__valmer",
    )
    weights = pd.DataFrame(
        [
            {
                "portfolio_name": "P1",
                "asset_identifier": "BI_CETES_260723",
                "weight": 1.0,
            }
        ]
    )
    monkeypatch.setattr(
        snapshot.pricing_assets,
        "resolve_assets_by_identifier",
        lambda identifiers: ({"BI_CETES_260723": asset}, []),
    )
    monkeypatch.setattr(
        snapshot.pricing_assets,
        "load_current_instruments",
        lambda assets: (
            {},
            [
                {
                    "stage": "pricing_details",
                    "asset_identifier": "BI_CETES_260723",
                    "asset_uid": str(asset_uid),
                    "message": "current pricing details are missing",
                }
            ],
        ),
    )
    monkeypatch.setattr(
        snapshot.vector_quotes,
        "read_valmer_last_observation",
        lambda *_args, **_kwargs: pd.DataFrame({"duration": [1.0]}),
    )
    monkeypatch.setattr(
        snapshot,
        "_valmer_asset_detail_maturity_fields",
        lambda identifiers: pd.DataFrame(
            [
                {
                    "asset_identifier": "BI_CETES_260723",
                    "valmer_maturity_date": dt.date(2026, 7, 23),
                    "maturity_date": dt.date(2026, 7, 23),
                }
            ]
        ),
    )

    maturity_inputs = snapshot.load_maturity_quotes(
        weights,
        as_of=dt.datetime(2026, 6, 29, tzinfo=dt.UTC),
    )
    summary = analytics_tables.maturity_warning_summary(
        weights,
        maturity_inputs,
        valuation_date=dt.date(2026, 6, 29),
    )

    assert maturity_inputs.loc[0, "maturity_date"] == dt.date(2026, 7, 23)
    assert maturity_inputs.loc[0, "valmer_maturity_date"] == dt.date(2026, 7, 23)
    assert maturity_inputs.loc[0, "pricing_details_status"] == "missing"
    assert summary["rows_with_maturity"] == 1
    assert summary["rows_missing_maturity"] == 0


def test_maturity_loader_reads_vector_only_for_time_series_fields(monkeypatch):
    captured: dict[str, list[str] | None] = {}
    weights = pd.DataFrame(
        [
            {
                "portfolio_name": "P1",
                "asset_identifier": "M_BONOS_341123",
                "weight": 1.0,
            }
        ]
    )

    def fake_read_valmer_last_observation(_identifiers, as_of=None, columns=None):
        captured["columns"] = columns
        return pd.DataFrame(
            [
                {
                    "asset_identifier": "M_BONOS_341123",
                    "duration": 5.1,
                }
            ]
        )

    monkeypatch.setattr(
        snapshot.vector_quotes,
        "read_valmer_last_observation",
        fake_read_valmer_last_observation,
    )
    monkeypatch.setattr(
        snapshot,
        "_valmer_asset_detail_maturity_fields",
        lambda _identifiers: pd.DataFrame(
            [
                {
                    "asset_identifier": "M_BONOS_341123",
                    "maturity_date": dt.date(2034, 11, 23),
                }
            ]
        ),
    )
    monkeypatch.setattr(
        snapshot,
        "_current_pricing_maturity_fields",
        lambda _identifiers: pd.DataFrame(
            [
                {
                    "asset_identifier": "M_BONOS_341123",
                    "pricing_details_status": "missing",
                }
            ]
        ),
    )

    maturity_inputs = snapshot.load_maturity_quotes(weights)

    assert captured["columns"] == ["yield_rate", "duration", "macaulay_duration"]
    assert "days_to_maturity" not in captured["columns"]
    assert "maturity_days" not in captured["columns"]
    assert "maturity_date" not in captured["columns"]
    assert maturity_inputs.loc[0, "maturity_date"] == dt.date(2034, 11, 23)


def test_valmer_asset_detail_loader_matches_valmer_identifier_and_asset_alias(monkeypatch):
    captured = []

    def fake_maturity_fields(identifiers):
        captured.append(list(identifiers))
        return snapshot._valmer_asset_detail_alias_frame(
            [
                {
                    "asset_uid": "asset-1",
                    "asset_table_identifier": "canonical-bono-2034",
                    "asset_identifier": "M_BONOS_341123",
                    "valmer_unique_identifier": "M_BONOS_341123",
                    "valmer_maturity_date": dt.date(2034, 11, 23),
                    "maturity_date": dt.date(2034, 11, 23),
                }
            ]
        )

    monkeypatch.setattr(
        snapshot,
        "read_valmer_asset_detail_maturity_fields",
        fake_maturity_fields,
    )

    frame = snapshot._valmer_asset_detail_maturity_fields(["M_BONOS_341123"])

    assert captured == [["M_BONOS_341123"]]
    assert set(frame["asset_identifier"]) == {
        "M_BONOS_341123",
        "canonical-bono-2034",
    }
    valmer_row = frame.loc[frame["asset_identifier"].eq("M_BONOS_341123")].iloc[0]
    assert valmer_row["maturity_date"] == dt.date(2034, 11, 23)


def test_supplemental_curve_resolves_as_display_only_analysis_curve(monkeypatch):
    from msm_pricing.api.curve_building_details import CurveBuildingDetails
    from msm_pricing.api.curves import Curve
    from msm_pricing.api.market_data_bindings import (
        PricingMarketDataSet,
        PricingMarketDataSetBinding,
    )

    curve_uid = uuid.uuid4()
    curve = types.SimpleNamespace(
        uid=curve_uid,
        unique_identifier="MXN_SUPPLEMENTAL",
        display_name="MXN Supplemental",
        curve_type="discount",
        currency_code="MXN",
        quote_side="mid",
        source="fixture",
    )
    details = types.SimpleNamespace(
        curve_uid=curve_uid,
        builder_type="zero_curve",
        interpolation_method="log_linear_discount",
        compounding="continuous",
    )
    observation = {
        "curve_identifier": curve.unique_identifier,
        "time_index": dt.datetime(2026, 6, 30, tzinfo=dt.UTC),
        "nodes": [{"days_to_maturity": 365, "zero": 0.08}],
        "key_nodes": [{"tenor": "1Y", "yield": 0.08}],
    }
    monkeypatch.setattr(
        Curve,
        "filter",
        classmethod(lambda cls, **kwargs: [curve]),
    )
    monkeypatch.setattr(
        Curve,
        "get_by_unique_identifier",
        staticmethod(
            lambda identifier: (_ for _ in ()).throw(
                AssertionError("supplemental curves must use one registry query")
            )
        ),
    )
    monkeypatch.setattr(
        CurveBuildingDetails,
        "filter_by_curve_uids",
        staticmethod(lambda curve_uids: [details] if curve_uid in curve_uids else []),
    )
    monkeypatch.setattr(
        curve_controller,
        "latest_discount_curve_observations",
        lambda interface, curve_names: {
            curve.unique_identifier: (
                observation,
                dt.datetime(2026, 6, 30, tzinfo=dt.UTC),
            )
        },
    )
    market_data_set_uid = uuid.uuid4()
    source_binding = types.SimpleNamespace(
        storage_table_uid=uuid.uuid4(),
        storage_table_identifier="discount_curves",
    )
    monkeypatch.setattr(
        PricingMarketDataSet,
        "resolve_uid",
        staticmethod(lambda set_key: market_data_set_uid),
    )
    monkeypatch.setattr(
        PricingMarketDataSetBinding,
        "get_by_set_and_concept",
        staticmethod(lambda **kwargs: source_binding),
    )
    resolved: dict[str, competition_curve_scenarios.ResolvedCurve] = {}

    errors = curve_controller._resolve_additional_curves(
        resolved,
        [curve.unique_identifier],
        pricing_context=None,
        valuation_date=dt.datetime(2026, 6, 30, tzinfo=dt.UTC),
        market_data_set="default",
        use_latest_curve_observation=True,
    )
    universe = curve_controller.curve_universe_table(
        resolved,
        pd.DataFrame(),
        additional_curve_identifiers=[curve.unique_identifier],
    )

    assert errors == []
    assert resolved["additional:MXN_SUPPLEMENTAL"].status == "ready"
    assert resolved["additional:MXN_SUPPLEMENTAL"].key_nodes == observation["key_nodes"]
    assert universe.loc[0, "selection_source"] == "supplemental"
    assert universe.loc[0, "portfolio_count"] == 0
    assert universe.loc[0, "instrument_count"] == 0


def test_discount_curve_reader_reuses_runtime_attached_storage(monkeypatch):
    from metatables import TimeIndexTableRef
    from msm_pricing.settings import PRICING_CONCEPT_DISCOUNT_CURVES
    from msm_pricing.time_index.curves.storage import DiscountCurvesStorage

    storage_uid = uuid.uuid4()
    attached_meta_table = object()
    attached_table_ref = object()
    build_calls = []
    monkeypatch.setattr(
        DiscountCurvesStorage,
        "get_meta_table",
        classmethod(lambda cls: attached_meta_table),
    )
    monkeypatch.setattr(
        DiscountCurvesStorage,
        "get_meta_table_uid",
        classmethod(lambda cls: str(storage_uid)),
    )
    monkeypatch.setattr(
        TimeIndexTableRef,
        "from_meta_table",
        classmethod(lambda cls, meta_table: build_calls.append(meta_table) or attached_table_ref),
    )
    monkeypatch.setattr(
        TimeIndexTableRef,
        "from_uid",
        classmethod(
            lambda cls, uid: (_ for _ in ()).throw(
                AssertionError("attached storage must not trigger a MetaTable catalog lookup")
            )
        ),
    )

    interface = curve_data.discount_curve_data_interface(
        types.SimpleNamespace(storage_table_uid=storage_uid)
    )

    assert build_calls == [attached_meta_table]
    assert interface._table_ref_for_concept(PRICING_CONCEPT_DISCOUNT_CURVES) is attached_table_ref


def test_discount_curve_reader_reads_other_storage_by_binding_uid(monkeypatch):
    """A binding to another curve table reads that table by uid through ms-markets 3.0's hook."""

    from metatables import TimeIndexTableRef
    from msm_pricing.data_interface import MSDataInterface
    from msm_pricing.settings import PRICING_CONCEPT_DISCOUNT_CURVES
    from msm_pricing.time_index.curves.storage import DiscountCurvesStorage

    storage_uid = uuid.uuid4()
    table_ref = object()
    monkeypatch.setattr(DiscountCurvesStorage, "get_meta_table", classmethod(lambda cls: None))
    monkeypatch.setattr(
        DiscountCurvesStorage, "get_meta_table_uid", classmethod(lambda cls: None)
    )
    requested: list[str] = []
    monkeypatch.setattr(
        TimeIndexTableRef,
        "from_uid",
        classmethod(lambda cls, uid: requested.append(uid) or table_ref),
    )

    interface = curve_data.discount_curve_data_interface(
        types.SimpleNamespace(storage_table_uid=storage_uid)
    )

    assert type(interface) is MSDataInterface
    assert interface._table_ref_for_concept(PRICING_CONCEPT_DISCOUNT_CURVES) is table_ref
    assert requested == [str(storage_uid)]


def test_curve_scenario_context_reads_observations_from_attached_storage(monkeypatch):
    from msm_pricing.settings import PRICING_CONCEPT_DISCOUNT_CURVES

    first_uid = uuid.uuid4()
    second_uid = uuid.uuid4()
    valuation_date = dt.datetime(2026, 6, 30, tzinfo=dt.UTC)
    binding = types.SimpleNamespace(storage_table_uid=uuid.uuid4())
    calls: list[tuple[tuple[str, ...], dt.datetime]] = []

    class Interface:
        def get_historical_discount_curve_observations(self, identifiers, target_date):
            calls.append((identifiers, target_date))
            return {
                "CURVE_A": ({"nodes": [[1.0, 0.08]]}, valuation_date),
                "CURVE_B": ({"nodes": [[2.0, 0.09]]}, valuation_date),
            }

    monkeypatch.setattr(
        curve_controller,
        "discount_curve_data_interface",
        lambda source_binding: (
            Interface()
            if source_binding is binding
            else (_ for _ in ()).throw(AssertionError("unexpected market-data binding"))
        ),
    )
    context = curve_controller._CurveScenarioPricingValuationContext(
        spec=types.SimpleNamespace(valuation_date=valuation_date),
        curves={
            first_uid: types.SimpleNamespace(unique_identifier="CURVE_A"),
            second_uid: types.SimpleNamespace(unique_identifier="CURVE_B"),
        },
        market_data_bindings={PRICING_CONCEPT_DISCOUNT_CURVES: binding},
    )

    context._prepare_curve_observations({first_uid, second_uid})

    assert calls == [(("CURVE_A", "CURVE_B"), valuation_date)]
    assert context.curve_observations[first_uid] == {"nodes": [[1.0, 0.08]]}
    assert context.curve_observations[second_uid] == {"nodes": [[2.0, 0.09]]}
    assert context.curve_observation_dates == {
        first_uid: valuation_date,
        second_uid: valuation_date,
    }


def test_latest_discount_curve_observations_read_exact_dates_concurrently():
    latest_dates = {
        "CURVE_A": dt.datetime(2026, 6, 29, tzinfo=dt.UTC),
        "CURVE_B": dt.datetime(2026, 6, 30, tzinfo=dt.UTC),
    }
    calls: list[tuple[str, object]] = []

    class Statistics:
        def get_last_update_for_identity(self, identifier):
            return latest_dates.get(identifier)

    class TableRef:
        def get_update_statistics(self):
            calls.append(("statistics", None))
            return Statistics()

        def get_df_between_dates(self, **kwargs):
            calls.append(("curve_frame", kwargs))
            identifier = kwargs["dimension_filters"]["curve_identifier"][0]
            return pd.DataFrame(
                [
                    {
                        "time_index": latest_dates[identifier],
                        "curve_identifier": identifier,
                        "curve": identifier.lower(),
                    },
                ]
            ).set_index(["time_index", "curve_identifier"])

    class Interface:
        def _table_ref_for_concept(self, concept_key):
            calls.append(("table_ref", concept_key))
            return TableRef()

        @staticmethod
        def _discount_curve_observation_from_row(*, row, curve_name):
            return {"curve_identifier": curve_name, "key_nodes": [], "source": row["curve"]}

    observations = curve_data.latest_discount_curve_observations(
        Interface(),
        ["CURVE_A", "CURVE_B", "CURVE_A", "MISSING"],
    )

    assert list(observations) == ["CURVE_A", "CURVE_B"]
    assert [call[0] for call in calls].count("statistics") == 1
    assert [call[0] for call in calls].count("curve_frame") == 2
    requests = [value for key, value in calls if key == "curve_frame"]
    assert {request["dimension_filters"]["curve_identifier"][0] for request in requests} == {
        "CURVE_A",
        "CURVE_B",
    }
    for request in requests:
        identifier = request["dimension_filters"]["curve_identifier"][0]
        assert request["start_date"] == latest_dates[identifier]
        assert request["end_date"] == latest_dates[identifier] + dt.timedelta(days=1)
        assert request["great_or_equal"] is True
        assert request["less_or_equal"] is False


def test_supplemental_curve_preparation_does_not_require_portfolio_positions(monkeypatch):
    resolved = competition_curve_scenarios.ResolvedCurve(
        index_uid=None,
        curve_identifier="MXN_SUPPLEMENTAL",
        role_key="supplemental",
        status="ready",
        message="ready",
    )

    def fake_resolve(resolved_by_key, identifiers, **kwargs):
        assert identifiers == ["MXN_SUPPLEMENTAL"]
        assert kwargs["pricing_context"] is None
        resolved_by_key["additional:MXN_SUPPLEMENTAL"] = resolved
        return []

    monkeypatch.setattr(curve_controller, "_resolve_additional_curves", fake_resolve)
    monkeypatch.setattr(
        curve_controller,
        "curve_universe_table",
        lambda resolved_by_key, requirements, **kwargs: pd.DataFrame(
            [{"curve_identifier": "MXN_SUPPLEMENTAL", "status": "ready"}]
        ),
    )
    monkeypatch.setattr(
        curve_controller,
        "curve_nodes_table",
        lambda *args, leg, **kwargs: pd.DataFrame(
            [{"curve_identifier": "MXN_SUPPLEMENTAL", "leg": leg}]
        ),
    )
    monkeypatch.setattr(
        curve_controller,
        "effective_curve_dates_table",
        lambda *args, **kwargs: pd.DataFrame([{"curve_identifier": "MXN_SUPPLEMENTAL"}]),
    )
    monkeypatch.setattr(
        curve_controller,
        "par_curve_points_table",
        lambda *args, **kwargs: pd.DataFrame([{"curve_identifier": "MXN_SUPPLEMENTAL"}]),
    )
    prepared = curve_controller._PreparedCurveScenario(
        result=competition_curve_scenarios.CurveScenarioServiceResult(request_hash="request-1"),
        scenario_label="Scenario",
    )

    result = curve_controller._prepare_supplemental_only_curve_context(
        prepared,
        valuation_dt=dt.datetime(2026, 6, 30, tzinfo=dt.UTC),
        market_data_set_key="default",
        scenario_name="Scenario",
        curve_bumps={"MXN_SUPPLEMENTAL": {"parallel_bp": 25.0}},
        additional_curve_identifiers=["MXN_SUPPLEMENTAL"],
        include_curve_nodes=True,
        include_par_curve=True,
        use_latest_curve_observation=False,
        trace=None,
    )

    assert result.position is None
    assert result.pricing_context is None
    assert result.resolved_by_key["additional:MXN_SUPPLEMENTAL"] is resolved
    assert result.result.curve_universe.loc[0, "curve_identifier"] == "MXN_SUPPLEMENTAL"
    assert result.result.base_curve_nodes.loc[0, "leg"] == "base"
    assert result.result.bumped_curve_nodes.loc[0, "leg"] == "scenario"
    assert result.result.par_curve_points.loc[0, "curve_identifier"] == "MXN_SUPPLEMENTAL"


def test_supplemental_only_preview_skips_portfolio_selection(monkeypatch):
    calls: list[list[str]] = []

    def supplemental_only(prepared, **kwargs):
        calls.append(list(kwargs["additional_curve_identifiers"]))
        return prepared

    monkeypatch.setattr(
        curve_controller.snapshot,
        "build_selection_snapshot",
        lambda **kwargs: (_ for _ in ()).throw(
            AssertionError("supplemental preview must not resolve portfolio selection")
        ),
    )
    monkeypatch.setattr(
        curve_controller,
        "_prepare_supplemental_only_curve_context",
        supplemental_only,
    )

    result = curve_controller._prepare_curve_scenario_context(
        request_hash="preview-1",
        group_uids=[],
        portfolio_uids=None,
        portfolio_notional=1_000_000,
        valuation_dt=dt.datetime(2026, 6, 30, tzinfo=dt.UTC),
        market_data_set_key="default",
        scenario_name="Curve node preview",
        curve_bumps={},
        curve_overrides={},
        additional_curve_identifiers=["MXN_GOVT"],
        include_curve_nodes=True,
        include_par_curve=False,
        use_latest_curve_observation=True,
        include_valuation_inputs=False,
        curve_uid=None,
        parallel_bp=0,
        key_rate_bp={},
        trace=None,
    )

    assert calls == [["MXN_GOVT"]]
    assert result.result.request_hash == "preview-1"


def test_portfolio_pricing_context_failure_still_resolves_supplemental_curves(monkeypatch):
    source_frame = pd.DataFrame([{"asset_identifier": "BI_CETES_260723"}])
    selection = types.SimpleNamespace(
        groups=pd.DataFrame([{"group_uid": "group-1"}]),
        portfolios=pd.DataFrame([{"portfolio_uid": "portfolio-1"}]),
        weights=pd.DataFrame([{"asset_identifier": "BI_CETES_260723", "weight": 1.0}]),
        errors=[],
    )
    bundle = types.SimpleNamespace(
        input_frame=source_frame,
        assets_by_identifier={},
        instruments_by_asset_uid={},
        quotes_by_identifier={},
        errors=[],
    )
    position = types.SimpleNamespace(lines=[types.SimpleNamespace(instrument=object())])
    monkeypatch.setattr(
        curve_controller.snapshot,
        "build_selection_snapshot",
        lambda **kwargs: selection,
    )
    monkeypatch.setattr(
        curve_controller.position_sources,
        "portfolio_weight_position_source",
        lambda *args, **kwargs: (source_frame, []),
    )
    monkeypatch.setattr(
        curve_controller.valuation_service,
        "build_position_inputs",
        lambda *args, **kwargs: bundle,
    )
    monkeypatch.setattr(
        curve_controller.valuation_service,
        "build_valuation_position",
        lambda *args, **kwargs: position,
    )
    monkeypatch.setattr(
        curve_controller,
        "_prepare_curve_resolution_context",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            RuntimeError("portfolio curve bindings are missing")
        ),
    )
    fallback_calls: list[list[str]] = []

    def fake_supplemental_fallback(prepared, **kwargs):
        fallback_calls.append(list(kwargs["additional_curve_identifiers"]))
        prepared.result.curve_universe = pd.DataFrame(
            [{"curve_identifier": "MXN_GOVT", "status": "ready"}]
        )
        return prepared

    monkeypatch.setattr(
        curve_controller,
        "_prepare_supplemental_only_curve_context",
        fake_supplemental_fallback,
    )

    prepared = curve_controller._prepare_curve_scenario_context(
        request_hash="request-1",
        group_uids=["group-1"],
        portfolio_uids=None,
        portfolio_notional=1_000_000.0,
        valuation_dt=dt.datetime(2026, 7, 17, tzinfo=dt.UTC),
        market_data_set_key="default",
        scenario_name="Latest curves",
        curve_bumps={},
        curve_overrides={},
        additional_curve_identifiers=["MXN_GOVT"],
        include_curve_nodes=True,
        include_par_curve=False,
        use_latest_curve_observation=True,
        include_valuation_inputs=False,
        curve_uid=None,
        parallel_bp=0.0,
        key_rate_bp=None,
    )

    assert fallback_calls == [["MXN_GOVT"]]
    assert prepared.result.curve_universe.loc[0, "curve_identifier"] == "MXN_GOVT"
    assert any(
        error["stage"] == "pricing_context"
        and "portfolio curve bindings are missing" in error["message"]
        for error in prepared.result.errors
    )


def test_curve_universe_counts_portfolio_usage_without_duplicate_curves():
    curve_row = types.SimpleNamespace(
        display_name="MXN Government",
        currency_code="MXN",
    )
    resolved = competition_curve_scenarios.ResolvedCurve(
        index_uid="index-1",
        curve_identifier="MXN_GOVT",
        curve_row=curve_row,
        curve_type="discount",
        curve_builder_type="bond_helper_bootstrap",
        market_data_set="default",
        status="ready",
        message="ready",
    )
    requirements = pd.DataFrame(
        [
            {
                "portfolio_identifier": "portfolio-1",
                "asset_identifier": "M_BONOS_1",
                "role_key": "z_spread_base",
                "index_identifier": "CETE_28",
                "curve_identifier": "MXN_GOVT",
            },
            {
                "portfolio_identifier": "portfolio-2",
                "asset_identifier": "M_BONOS_2",
                "role_key": "z_spread_base",
                "index_identifier": "CETE_28",
                "curve_identifier": "MXN_GOVT",
            },
        ]
    )

    universe = curve_controller.curve_universe_table(
        {"discount:index-1": resolved, "projection:index-1": resolved},
        requirements,
    )

    assert len(universe) == 1
    assert universe.loc[0, "selection_source"] == "portfolio requirement"
    assert universe.loc[0, "portfolio_count"] == 2
    assert universe.loc[0, "instrument_count"] == 2


def test_curve_scenario_request_normalizes_supplemental_identifiers():
    request = CurveScenarioRequest(
        group_uids=["group-1"],
        valuation_date=dt.date(2026, 6, 30),
        additional_curve_identifiers=[" MXN_GOVT ", "MXN_GOVT", ""],
    )

    kwargs = request.curve_kwargs()

    assert kwargs["additional_curve_identifiers"] == ["MXN_GOVT"]
    assert kwargs["use_latest_curve_observation"] is True


def _reset_api_dependency_runtime(monkeypatch):
    monkeypatch.setattr(api_dependencies, "_CORE_RUNTIME_READY", threading.Event())
    monkeypatch.setattr(api_dependencies, "_RUNTIME_READY", threading.Event())
    monkeypatch.setattr(
        api_dependencies,
        "_RUNTIME_SCHEMA_BATCHES_READY",
        threading.Event(),
    )
    monkeypatch.setattr(api_dependencies, "_RUNTIME_STARTED", False)
    monkeypatch.setattr(api_dependencies, "_RUNTIME_STARTED_AT", None)
    monkeypatch.setattr(api_dependencies, "_CORE_RUNTIME_FINISHED_AT", None)
    monkeypatch.setattr(api_dependencies, "_RUNTIME_FINISHED_AT", None)
    monkeypatch.setattr(api_dependencies, "_CORE_RUNTIME_ERROR", None)
    monkeypatch.setattr(api_dependencies, "_RUNTIME_ERROR", None)
    monkeypatch.setattr(api_dependencies, "_CORE_RUNTIME_RESULT", None)
    monkeypatch.setattr(api_dependencies, "_RUNTIME_RESULT", None)
    monkeypatch.setattr(api_dependencies, "_CORE_RUNTIME_MODEL_NAMES", [])
    monkeypatch.setattr(api_dependencies, "_PRICING_RUNTIME_MODEL_NAMES", [])
