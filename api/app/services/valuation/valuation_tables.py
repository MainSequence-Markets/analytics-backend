"""API-local adapters for ``msm_pricing`` valuation scenario records."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import is_dataclass
from typing import Any

import pandas as pd
from msm_pricing.scenarios.valuation import (
    ValuationCashflow,
    ValuationLineAnalytics,
    ValuationLineImpact,
    ValuationLinePrice,
)


def price_records_frame(rows: Sequence[ValuationLinePrice]) -> pd.DataFrame:
    return _records_to_frame(_price_record(row) for row in rows)


def analytics_records_frame(rows: Sequence[ValuationLineAnalytics]) -> pd.DataFrame:
    return _records_to_frame(_analytics_record(row) for row in rows)


def analytics_totals(rows: Sequence[ValuationLineAnalytics]) -> dict[str, float]:
    totals: dict[str, float] = defaultdict(float)
    for row in rows:
        for key, value in row.scaled_analytics.items():
            totals[str(key)] += float(value)
    return dict(totals)


def cashflow_records_frame(rows: Sequence[ValuationCashflow]) -> pd.DataFrame:
    return _records_to_frame(_cashflow_record(row) for row in rows)


def line_impacts_frame(rows: Sequence[ValuationLineImpact]) -> pd.DataFrame:
    return _records_to_frame(_line_impact_record(row) for row in rows)


def diagnostics_to_errors(
    diagnostics: Iterable[Any], *, default_stage: str
) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    for diagnostic in diagnostics or ():
        if hasattr(diagnostic, "to_dict"):
            payload = diagnostic.to_dict()
        elif isinstance(diagnostic, Mapping):
            payload = dict(diagnostic)
        elif is_dataclass(diagnostic):
            payload = {
                name: getattr(diagnostic, name)
                for name in getattr(diagnostic, "__dataclass_fields__", {})
            }
        else:
            payload = {"stage": default_stage, "message": str(diagnostic)}
        errors.append(_normalize_error(payload, default_stage=default_stage))
    return errors


def _price_record(row: ValuationLinePrice) -> dict[str, Any]:
    return {
        "line_index": row.line_index,
        "instrument_type": row.instrument_type,
        "asset_uid": row.asset_uid,
        "units": row.units,
        "unit_price": _value_or_na(row.unit_price),
        "market_value": _value_or_na(row.market_value),
        "pricing_status": row.status,
        "pricing_error": row.error,
        "metadata_json": dict(row.metadata_json),
    }


def _analytics_record(row: ValuationLineAnalytics) -> dict[str, Any]:
    out: dict[str, Any] = {
        "line_index": row.line_index,
        "instrument_type": row.instrument_type,
        "asset_uid": row.asset_uid,
        "units": row.units,
        "analytics_status": row.status,
        "analytics_error": row.error,
        "metadata_json": dict(row.metadata_json),
    }
    out.update({f"raw_{key}": value for key, value in row.raw_analytics.items()})
    out.update({f"scaled_{key}": value for key, value in row.scaled_analytics.items()})
    return out


def _cashflow_record(row: ValuationCashflow) -> dict[str, Any]:
    out = dict(row.cashflow)
    if row.amount is not None:
        out["amount"] = row.amount
    out["line_index"] = row.line_index
    out["instrument_type"] = row.instrument_type
    out["asset_uid"] = row.asset_uid
    out["units"] = row.units
    out["leg"] = row.leg
    out["metadata_json"] = dict(row.metadata_json)
    return out


def _line_impact_record(row: ValuationLineImpact) -> dict[str, Any]:
    metadata = dict(row.metadata_json)
    priced = row.base_status == "priced" and row.scenario_status == "priced"
    return {
        "line_index": row.line_index,
        "asset_uid": row.asset_uid,
        "instrument_type": row.instrument_type,
        "units": row.units,
        "target_notional": metadata.get("target_notional"),
        "base_npv": _value_or_na(row.base_market_value),
        "scenario_npv": _value_or_na(row.scenario_market_value),
        "npv_impact": _value_or_na(row.market_value_delta),
        "scenario_name": row.scenario_name,
        "base_pricing_status": row.base_status,
        "scenario_pricing_status": row.scenario_status,
        "pricing_status": "priced" if priced else "error",
        "pricing_error": row.error,
        "metadata_json": metadata,
    }


def _records_to_frame(records: Iterable[Mapping[str, Any]]) -> pd.DataFrame:
    rows = []
    for raw in records:
        row = dict(raw)
        metadata = row.pop("metadata_json", None) or {}
        row.update(dict(metadata))
        rows.append(row)
    return pd.DataFrame(rows)


def _value_or_na(value: Any) -> Any:
    return pd.NA if value is None else value


def _normalize_error(payload: Mapping[str, Any], *, default_stage: str) -> dict[str, Any]:
    metadata = dict(payload.get("metadata_json") or {})
    out = {
        "stage": str(payload.get("stage") or default_stage),
        "line_index": payload.get("line_index"),
        "asset_uid": payload.get("asset_uid") or metadata.get("asset_uid"),
        "asset_identifier": metadata.get("asset_identifier"),
        "curve_identifier": payload.get("curve_identifier"),
        "role_key": payload.get("role_key"),
        "severity": str(payload.get("severity") or "error"),
        "message": str(payload.get("message") or ""),
    }
    out.update({key: value for key, value in metadata.items() if key not in out})
    return out
