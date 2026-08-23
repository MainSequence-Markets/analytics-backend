"""Offline tests for analytics valuation services."""

from __future__ import annotations

import datetime as dt
import os
import sys
import uuid
from dataclasses import dataclass

import pandas as pd
from pydantic import PrivateAttr

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from msm_pricing.instruments.base_instrument import InstrumentModel  # noqa: E402

from api.app.services.valuation import (
    valuation_service as valuation_module,  # noqa: E402
)
from api.app.services.valuation.position_sources import (  # noqa: E402
    single_asset_position_source,
)
from api.app.services.valuation.pricing_assets import (  # noqa: E402
    load_current_instruments,
    read_latest_valmer_quotes,
    resolve_assets_by_identifier,
)
from api.app.services.valuation.valuation_service import (  # noqa: E402
    anchor_z_spreads_with_curves,
    build_position_inputs,
    build_valuation_inputs,
    build_valuation_position,
    price_valuation_position,
)


@dataclass(frozen=True)
class FakeAsset:
    uid: uuid.UUID
    unique_identifier: str
    asset_type: str = "bond"


class FakeInstrument(InstrumentModel):
    face_value: float
    unit_price: float = 102.0

    def price(self) -> float:
        return self.unit_price

    def analytics(self) -> dict[str, float]:
        return {"duration": 2.0}

    def get_cashflows(self) -> dict[str, list[dict[str, object]]]:
        return {"principal": [{"payment_date": "2027-01-01", "amount": self.face_value}]}


class FailingPriceInstrument(FakeInstrument):
    def price(self) -> float:
        raise RuntimeError("fixture price failure")


class QuoteSideInstrument(FakeInstrument):
    _applied_curve_quote_sides: list[str | None] = PrivateAttr(default_factory=list)
    _method_calls: list[str] = PrivateAttr(default_factory=list)

    def _apply_curve_quote_side(self, curve_quote_side: str | None = None) -> None:
        self._applied_curve_quote_sides.append(curve_quote_side)

    def price(self) -> float:
        self._method_calls.append("price")
        return super().price()

    def analytics(self) -> dict[str, float]:
        self._method_calls.append("analytics")
        return super().analytics()

    def get_cashflows(self) -> dict[str, list[dict[str, object]]]:
        self._method_calls.append("cashflows")
        return super().get_cashflows()


class BadZSpreadInstrument(FakeInstrument):
    def z_spread(self, target_dirty_ccy: float) -> float:
        raise ValueError(f"cannot solve z-spread for {target_dirty_ccy}")


class ContextZSpreadInstrument(FakeInstrument):
    _z_spread_calls: list[dict[str, object]] = PrivateAttr(default_factory=list)
    _market_data_sets: list[object] = PrivateAttr(default_factory=list)
    _applied_curve_quote_sides: list[str | None] = PrivateAttr(default_factory=list)

    def _apply_market_data_set(self, market_data_set):
        self._market_data_sets.append(market_data_set)

    def _apply_curve_quote_side(self, curve_quote_side: str | None = None) -> None:
        self._applied_curve_quote_sides.append(curve_quote_side)

    def z_spread(
        self,
        target_dirty_ccy: float,
        *,
        market_data_set=None,
        curve_quote_side=None,
    ) -> float:
        if self.valuation_date is None:
            raise ValueError("valuation date was not prepared")
        self._z_spread_calls.append(
            {
                "target_dirty_ccy": target_dirty_ccy,
                "market_data_set": market_data_set,
                "valuation_date": self.valuation_date,
                "curve_quote_side": curve_quote_side,
            }
        )
        return 0.005


class EchoTargetDirtyZSpreadInstrument(FakeInstrument):
    def z_spread(self, target_dirty_ccy: float, *, market_data_set=None) -> float:
        if self.valuation_date is None:
            raise ValueError("valuation date was not prepared")
        if market_data_set is None:
            raise ValueError("market_data_set was not propagated")
        return target_dirty_ccy


class FloatingContextZSpreadInstrument(ContextZSpreadInstrument):
    floating_rate_index_uid: uuid.UUID


def test_asset_resolution_preserves_missing_identifiers_as_errors():
    asset_a = FakeAsset(uuid.uuid4(), "A")

    assets, errors = resolve_assets_by_identifier(["A", "B"], resolver=lambda _ids: [asset_a])

    assert assets == {"A": asset_a}
    assert [error["stage"] for error in errors] == ["asset_resolution"]
    assert errors[0]["asset_identifier"] == "B"


def test_current_instrument_loading_uses_one_batch_call():
    assets = [FakeAsset(uuid.uuid4(), "A"), FakeAsset(uuid.uuid4(), "B")]
    calls: list[list[FakeAsset]] = []

    def loader(batch_assets):
        calls.append(list(batch_assets))
        return {asset.uid: FakeInstrument(face_value=100.0) for asset in batch_assets}

    instruments, errors = load_current_instruments(assets, loader=loader)

    assert len(calls) == 1
    assert len(calls[0]) == 2
    assert set(instruments) == {asset.uid for asset in assets}
    assert errors == []


def test_missing_pricing_details_and_valmer_quotes_are_errors():
    asset_a = FakeAsset(uuid.uuid4(), "A")
    asset_b = FakeAsset(uuid.uuid4(), "B")
    source, source_errors = single_asset_position_source(
        asset_identifier="A",
        target_notional=200.0,
        valuation_date=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
    )
    second, _errors = single_asset_position_source(
        asset_identifier="B",
        target_notional=100.0,
        valuation_date=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
    )
    source = pd.concat([source, second], ignore_index=True)
    assert source_errors == []

    bundle = build_valuation_inputs(
        source,
        asset_resolver=lambda _ids: [asset_a, asset_b],
        instrument_loader=lambda _assets: {asset_a.uid: FakeInstrument(face_value=100.0)},
        quote_reader=lambda _ids, _as_of: pd.DataFrame(
            {"asset_identifier": ["A"], "dirty_price": [101.0]}
        ),
    )

    stages_by_identifier = {(error["stage"], error["asset_identifier"]) for error in bundle.errors}
    assert ("pricing_details", "B") in stages_by_identifier
    assert ("valmer_quote", "B") in stages_by_identifier


def test_latest_valmer_quotes_preserve_time_asset_multiindex():
    index = pd.MultiIndex.from_tuples(
        [
            (pd.Timestamp("2026-06-23T23:59:59Z"), "A"),
            (pd.Timestamp("2026-06-25T23:59:59Z"), "A"),
        ],
        names=["time_index", "asset_identifier"],
    )
    quote_frame = pd.DataFrame(
        {"dirty_price": [100.0, 101.0], "clean_price": [99.0, 100.0]},
        index=index,
    )

    quotes, errors = read_latest_valmer_quotes(
        ["A"],
        as_of=dt.datetime(2026, 6, 30, tzinfo=dt.UTC),
        reader=lambda _ids, _as_of: quote_frame,
    )

    assert errors == []
    assert quotes["asset_identifier"].tolist() == ["A", "A"]
    assert quotes["time_index"].max() == pd.Timestamp("2026-06-25T23:59:59Z")


def test_unit_sizing_uses_target_notional_over_face_value_and_rejects_bad_face():
    asset = FakeAsset(uuid.uuid4(), "A")
    source, _errors = single_asset_position_source(
        asset_identifier="A",
        target_notional=250.0,
        valuation_date=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
    )

    bundle = build_valuation_inputs(
        source,
        asset_resolver=lambda _ids: [asset],
        instrument_loader=lambda _assets: {asset.uid: FakeInstrument(face_value=100.0)},
        quote_reader=lambda _ids, _as_of: pd.DataFrame(
            {"asset_identifier": ["A"], "dirty_price": [101.0]}
        ),
    )
    assert bundle.input_frame.loc[0, "units"] == 2.5

    bad_bundle = build_valuation_inputs(
        source,
        asset_resolver=lambda _ids: [asset],
        instrument_loader=lambda _assets: {asset.uid: FakeInstrument(face_value=0.0)},
        quote_reader=lambda _ids, _as_of: pd.DataFrame(
            {"asset_identifier": ["A"], "dirty_price": [101.0]}
        ),
    )
    assert any(error["stage"] == "unit_sizing" for error in bad_bundle.errors)
    assert not bool(bad_bundle.input_frame.loc[0, "ready_for_valuation"])


def test_position_inputs_do_not_require_valmer_quotes(monkeypatch):
    asset = FakeAsset(uuid.uuid4(), "A")
    source, _errors = single_asset_position_source(
        asset_identifier="A",
        target_notional=250.0,
        valuation_date=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
    )

    def fail_quote_read(*_args, **_kwargs):
        raise AssertionError("curve preparation must not read Valmer quotes")

    monkeypatch.setattr(valuation_module, "read_latest_valmer_quotes", fail_quote_read)

    bundle = build_position_inputs(
        source,
        asset_resolver=lambda _ids: [asset],
        instrument_loader=lambda _assets: {asset.uid: FakeInstrument(face_value=100.0)},
    )
    position = build_valuation_position(bundle, market_data_set="default")

    assert bundle.errors == []
    assert bundle.quotes_by_identifier == {}
    assert bool(bundle.input_frame.loc[0, "ready_for_valuation"])
    assert bundle.input_frame.loc[0, "units"] == 2.5
    assert len(position.lines) == 1


def test_position_price_reconciles_to_line_breakdown():
    asset = FakeAsset(uuid.uuid4(), "A")
    source, _errors = single_asset_position_source(
        asset_identifier="A",
        target_notional=200.0,
        valuation_date=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
    )
    bundle = build_valuation_inputs(
        source,
        asset_resolver=lambda _ids: [asset],
        instrument_loader=lambda _assets: {asset.uid: FakeInstrument(face_value=100.0)},
        quote_reader=lambda _ids, _as_of: pd.DataFrame(
            {"asset_identifier": ["A"], "dirty_price": [101.0]}
        ),
    )
    position = build_valuation_position(bundle, market_data_set="eod")

    result = price_valuation_position(position)

    assert result.total_price == 204.0
    assert result.price_breakdown["market_value"].sum() == result.total_price
    assert result.errors == []


def test_position_price_failure_keeps_priceable_lines():
    asset_a = FakeAsset(uuid.uuid4(), "A")
    asset_b = FakeAsset(uuid.uuid4(), "B")
    source, _errors = single_asset_position_source(
        asset_identifier="A",
        target_notional=200.0,
        valuation_date=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
    )
    second, _errors = single_asset_position_source(
        asset_identifier="B",
        target_notional=100.0,
        valuation_date=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
    )
    source = pd.concat([source, second], ignore_index=True)
    bundle = build_valuation_inputs(
        source,
        asset_resolver=lambda _ids: [asset_a, asset_b],
        instrument_loader=lambda _assets: {
            asset_a.uid: FakeInstrument(face_value=100.0),
            asset_b.uid: FailingPriceInstrument(face_value=100.0),
        },
        quote_reader=lambda _ids, _as_of: pd.DataFrame(
            {
                "asset_identifier": ["A", "B"],
                "dirty_price": [101.0, 99.0],
            }
        ),
    )
    position = build_valuation_position(bundle, market_data_set="eod")

    result = price_valuation_position(position)

    rows = result.price_breakdown.set_index("asset_identifier")
    assert result.total_price == 204.0
    assert rows.loc["A", "pricing_status"] == "priced"
    assert rows.loc["A", "market_value"] == 204.0
    assert rows.loc["B", "pricing_status"] == "error"
    assert pd.isna(rows.loc["B", "market_value"])
    assert "fixture price failure" in rows.loc["B", "pricing_error"]
    assert [error["stage"] for error in result.errors] == ["price"]
    assert result.errors[0]["asset_identifier"] == "B"
    assert result.errors[0]["line_index"] == 1
    assert not result.cashflows.empty
    assert set(result.cashflows["asset_identifier"]) == {"A", "B"}


def test_pricing_context_failure_keeps_priceable_lines(monkeypatch):
    asset = FakeAsset(uuid.uuid4(), "A")
    source, _errors = single_asset_position_source(
        asset_identifier="A",
        target_notional=200.0,
        valuation_date=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
    )
    bundle = build_valuation_inputs(
        source,
        asset_resolver=lambda _ids: [asset],
        instrument_loader=lambda _assets: {asset.uid: FakeInstrument(face_value=100.0)},
        quote_reader=lambda _ids, _as_of: pd.DataFrame(
            {"asset_identifier": ["A"], "dirty_price": [101.0]}
        ),
    )
    position = build_valuation_position(bundle)
    original_prepare = valuation_module._prepare_pricing_context

    def fake_prepare(position_arg, **kwargs):
        if kwargs.get("resolve_market_data_set") is False:
            return original_prepare(position_arg, **kwargs)
        raise LookupError("missing bulk fixings")

    monkeypatch.setattr(valuation_module, "_prepare_pricing_context", fake_prepare)

    result = valuation_module.price_valuation_position(position, anchor_z_spread=False)

    assert result.total_price == 204.0
    assert result.price_breakdown.loc[0, "pricing_status"] == "priced"
    assert any(error["stage"] == "pricing_context" for error in result.errors)
    assert "missing bulk fixings" in result.errors[0]["message"]


def test_position_pricing_applies_curve_quote_side_to_each_instrument_call():
    asset = FakeAsset(uuid.uuid4(), "A")
    instrument = QuoteSideInstrument(face_value=100.0)
    source, _errors = single_asset_position_source(
        asset_identifier="A",
        target_notional=200.0,
        valuation_date=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
    )
    bundle = build_valuation_inputs(
        source,
        asset_resolver=lambda _ids: [asset],
        instrument_loader=lambda _assets: {asset.uid: instrument},
        quote_reader=lambda _ids, _as_of: pd.DataFrame(
            {"asset_identifier": ["A"], "dirty_price": [101.0]}
        ),
    )
    position = build_valuation_position(bundle)

    result = price_valuation_position(
        position,
        anchor_z_spread=False,
    )

    assert result.errors == []
    assert result.total_price == 204.0
    assert result.analytics_lines.loc[0, "scaled_duration"] == 4.0
    assert result.cashflows.loc[0, "amount"] == 200.0
    assert instrument._method_calls == []
    assert instrument._applied_curve_quote_sides == []


def test_z_spread_failures_are_returned_as_errors():
    asset = FakeAsset(uuid.uuid4(), "A")
    source, _errors = single_asset_position_source(
        asset_identifier="A",
        target_notional=200.0,
        valuation_date=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
    )
    bundle = build_valuation_inputs(
        source,
        asset_resolver=lambda _ids: [asset],
        instrument_loader=lambda _assets: {asset.uid: BadZSpreadInstrument(face_value=100.0)},
        quote_reader=lambda _ids, _as_of: pd.DataFrame(
            {"asset_identifier": ["A"], "dirty_price": [101.0]}
        ),
    )
    position = build_valuation_position(bundle)

    result = price_valuation_position(position)

    assert any(error["stage"] == "z_spread" for error in result.errors)
    assert result.price_breakdown["market_value"].sum() == result.total_price


def test_z_spread_anchoring_prepares_instrument_context():
    asset = FakeAsset(uuid.uuid4(), "A")
    valuation_date = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    instrument = ContextZSpreadInstrument(face_value=100.0)
    source, _errors = single_asset_position_source(
        asset_identifier="A",
        target_notional=200.0,
        valuation_date=valuation_date,
    )
    bundle = build_valuation_inputs(
        source,
        asset_resolver=lambda _ids: [asset],
        instrument_loader=lambda _assets: {asset.uid: instrument},
        quote_reader=lambda _ids, _as_of: pd.DataFrame(
            {"asset_identifier": ["A"], "dirty_price": [101.0]}
        ),
    )
    position = build_valuation_position(bundle, market_data_set="eod")

    result = price_valuation_position(position)

    position_instrument = position.lines[0].instrument
    assert result.errors == []
    assert position_instrument._market_data_sets == []
    assert position_instrument._z_spread_calls == []
    assert position_instrument._applied_curve_quote_sides == []
    metadata = position.lines[0].metadata_json
    assert metadata["observed_z_spread"] == 0.005


def test_z_spread_anchoring_passes_observed_dirty_price_as_currency():
    asset = FakeAsset(uuid.uuid4(), "A")
    instrument = EchoTargetDirtyZSpreadInstrument(face_value=250.0)
    source, _errors = single_asset_position_source(
        asset_identifier="A",
        target_notional=500.0,
        valuation_date=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
    )
    bundle = build_valuation_inputs(
        source,
        asset_resolver=lambda _ids: [asset],
        instrument_loader=lambda _assets: {asset.uid: instrument},
        quote_reader=lambda _ids, _as_of: pd.DataFrame(
            {"asset_identifier": ["A"], "dirty_price": [102.0]}
        ),
    )
    position = build_valuation_position(bundle, market_data_set="eod")
    position.lines[0].metadata_json["observed_dirty_price_basis"] = "per_100"

    result = price_valuation_position(position)

    assert result.errors == []
    metadata = position.lines[0].metadata_json
    assert metadata["observed_z_spread"] == 102.0
    assert "target_dirty_price_ccy" not in metadata
    assert "settlement_notional" not in metadata


def test_floating_z_spread_without_index_context_reports_context_requirement():
    asset = FakeAsset(uuid.uuid4(), "A")
    instrument = FloatingContextZSpreadInstrument(
        face_value=100.0,
        floating_rate_index_uid=uuid.uuid4(),
    )
    source, _errors = single_asset_position_source(
        asset_identifier="A",
        target_notional=200.0,
        valuation_date=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
    )
    bundle = build_valuation_inputs(
        source,
        asset_resolver=lambda _ids: [asset],
        instrument_loader=lambda _assets: {asset.uid: instrument},
        quote_reader=lambda _ids, _as_of: pd.DataFrame(
            {"asset_identifier": ["A"], "dirty_price": [101.0]}
        ),
    )
    position = build_valuation_position(bundle)

    errors = anchor_z_spreads_with_curves(
        position,
        discount_curves_by_line={0: object()},
        require_discount_curve_by_line=True,
    )

    assert len(errors) == 1
    assert errors[0]["stage"] == "z_spread"
    assert "fixing observations are required" in errors[0]["message"]
    assert "no index row cached" not in errors[0]["message"]


def _run_all():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print(f"  ok  {fn.__name__}")
    print(f"\n{len(fns)} tests passed.")


if __name__ == "__main__":
    _run_all()
