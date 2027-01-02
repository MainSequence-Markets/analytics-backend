"""TabularFrame formatters for valuation and curve outputs.

Pure frame-shaping helpers consumed by ``curve_controller.result_frames``; the curve-keyed
scenario pricing itself lives in ``curve_controller`` + ``pricing/``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pandas as pd

from api.app.contracts.tabular_frame import TabularFrameResponse
from api.app.transport.tabular import (
    currency,
    dataframe_to_tabular_frame,
    field,
    number,
    percent,
)


def valuation_inputs_dataframe_frame(
    frame: pd.DataFrame,
    *,
    operation_id: str,
) -> TabularFrameResponse:
    columns = [
        "portfolio_name",
        "portfolio_identifier",
        "asset_identifier",
        "asset_name",
        "asset_ticker",
        "instrument_type",
        "weight",
        "face_value",
        "portfolio_value",
        "target_notional",
        "observed_dirty_price",
        "quote_time_index",
        "units",
        "valuation_date",
        "ready_for_valuation",
        "error_stages",
    ]
    frame = _with_columns(frame, columns)
    return dataframe_to_tabular_frame(
        frame[columns],
        frame_id="portfolio_analytics.valuation_inputs",
        operation_id=operation_id,
        field_specs=[
            field("portfolio_name", "string", label="Portfolio"),
            field("portfolio_identifier", "string", label="Portfolio Identifier"),
            field("asset_identifier", "string", label="Asset Identifier"),
            field("asset_name", "string", label="Asset Name"),
            field("asset_ticker", "string", label="Asset Ticker"),
            field("instrument_type", "string", label="Instrument Type"),
            field("weight", "number", label="Weight"),
            field("face_value", "number", label="Face Value"),
            field("portfolio_value", "number", label="Portfolio Value"),
            field("target_notional", "number", label="Target Notional"),
            field("observed_dirty_price", "number", label="Observed Dirty Price"),
            field("quote_time_index", "datetime", label="Quote Time"),
            field("units", "number", label="Units"),
            field("valuation_date", "datetime", label="Valuation Date"),
            field("ready_for_valuation", "boolean", label="Ready"),
            field("error_stages", "string", label="Error Stages"),
        ],
        visual_specs={
            "weight": percent(),
            "portfolio_value": currency(),
            "target_notional": currency(),
            "face_value": number(4),
            "observed_dirty_price": number(6),
            "units": number(4),
        },
    )


def price_breakdown_dataframe_frame(
    frame: pd.DataFrame,
    *,
    operation_id: str,
) -> TabularFrameResponse:
    columns = [
        "portfolio_name",
        "portfolio_identifier",
        "asset_identifier",
        "asset_name",
        "asset_ticker",
        "instrument_type",
        "target_notional",
        "units",
        "unit_price",
        "market_value",
        "observed_dirty_price",
        "observed_z_spread",
        "pricing_status",
        "pricing_error",
    ]
    frame = _with_columns(frame, columns)
    return dataframe_to_tabular_frame(
        frame[columns],
        frame_id="portfolio_analytics.price_breakdown",
        operation_id=operation_id,
        field_specs=[
            field("portfolio_name", "string", label="Portfolio"),
            field("portfolio_identifier", "string", label="Portfolio Identifier"),
            field("asset_identifier", "string", label="Asset Identifier"),
            field("asset_name", "string", label="Asset Name"),
            field("asset_ticker", "string", label="Asset Ticker"),
            field("instrument_type", "string", label="Instrument Type"),
            field("target_notional", "number", label="Target Notional"),
            field("units", "number", label="Units"),
            field("unit_price", "number", label="Unit Price"),
            field("market_value", "number", label="Market Value"),
            field("observed_dirty_price", "number", label="Observed Dirty Price"),
            field("observed_z_spread", "number", label="Observed Z Spread"),
            field("pricing_status", "string", label="Pricing Status"),
            field("pricing_error", "string", label="Pricing Error"),
        ],
        visual_specs={
            "units": number(4),
            "unit_price": currency(),
            "target_notional": currency(),
            "market_value": currency(),
            "observed_dirty_price": number(6),
            "observed_z_spread": number(6),
        },
    )


def analytics_lines_dataframe_frame(
    frame: pd.DataFrame,
    *,
    operation_id: str,
) -> TabularFrameResponse:
    ordered = _ordered_display_frame(
        frame,
        preferred=[
            "portfolio_name",
            "portfolio_identifier",
            "asset_identifier",
            "asset_name",
            "asset_ticker",
            "instrument_type",
            "target_notional",
            "units",
            "observed_dirty_price",
            "quote_time_index",
            "analytics_status",
            "analytics_error",
        ],
        omit={"line_index", "line_id", "source_label", "metadata_json", "asset_uid"},
    )
    return dataframe_to_tabular_frame(
        ordered,
        frame_id="portfolio_analytics.analytics_lines",
        operation_id=operation_id,
    )


def analytics_totals_dataframe_frame(
    frame: pd.DataFrame,
    *,
    operation_id: str,
) -> TabularFrameResponse:
    columns = ["metric", "value", "unit"]
    frame = _with_columns(frame, columns)
    return dataframe_to_tabular_frame(
        frame[columns],
        frame_id="portfolio_analytics.analytics_totals",
        operation_id=operation_id,
        field_specs=[
            field("metric", "string", label="Metric"),
            field("value", "number", label="Value"),
            field("unit", "string", label="Unit"),
        ],
        visual_specs={"value": number(6)},
    )


def cashflows_dataframe_frame(
    frame: pd.DataFrame,
    *,
    operation_id: str,
) -> TabularFrameResponse:
    ordered = _ordered_display_frame(
        frame,
        preferred=[
            "portfolio_name",
            "portfolio_identifier",
            "asset_identifier",
            "asset_name",
            "asset_ticker",
            "instrument_type",
            "leg",
            "payment_date",
            "cashflow_date",
            "date",
            "time_index",
            "amount",
            "units",
            "target_notional",
        ],
        omit={"line_index", "line_id", "source_label", "metadata_json", "asset_uid"},
    )
    return dataframe_to_tabular_frame(
        ordered,
        frame_id="portfolio_analytics.cashflows",
        operation_id=operation_id,
        time_series={
            "shape": "long",
            "timeField": _cashflow_time_column(ordered),
            "valueField": _cashflow_value_column(ordered),
            "seriesField": "asset_identifier" if "asset_identifier" in ordered.columns else None,
            "sorted": False,
        },
    )


def line_impacts_dataframe_frame(
    frame: pd.DataFrame,
    *,
    operation_id: str,
) -> TabularFrameResponse:
    ordered = _ordered_display_frame(
        frame,
        preferred=[
            "portfolio_name",
            "portfolio_identifier",
            "asset_identifier",
            "asset_name",
            "asset_ticker",
            "instrument_type",
            "target_notional",
            "units",
            "scenario_name",
            "base_npv",
            "scenario_npv",
            "npv_impact",
            "pricing_status",
            "pricing_error",
            "base_pricing_status",
            "scenario_pricing_status",
            "base_pricing_error",
            "scenario_pricing_error",
        ],
        omit={"line_index", "line_id", "source_label", "metadata_json", "asset_uid"},
    )
    visuals = {
        "target_notional": currency(),
        "base_npv": currency(),
        "scenario_npv": currency(),
        "npv_impact": currency(),
    }
    return dataframe_to_tabular_frame(
        ordered,
        frame_id="portfolio_analytics.scenario_line_impacts",
        operation_id=operation_id,
        visual_specs={key: value for key, value in visuals.items() if key in ordered.columns},
    )


def portfolio_impacts_dataframe_frame(
    frame: pd.DataFrame,
    *,
    operation_id: str,
) -> TabularFrameResponse:
    columns = [
        "portfolio_name",
        "scenario_name",
        "base_npv",
        "scenario_npv",
        "npv_impact",
        "line_count",
        "priced_line_count",
        "failed_line_count",
    ]
    if frame is None:
        frame = pd.DataFrame(columns=columns)
    frame = frame.copy()
    if "portfolio_name" not in frame.columns and "source_label" in frame.columns:
        frame["portfolio_name"] = frame["source_label"]
    frame = _with_columns(frame, columns)
    visuals = {
        "base_npv": currency(),
        "scenario_npv": currency(),
        "npv_impact": currency(),
        "line_count": number(0),
    }
    return dataframe_to_tabular_frame(
        frame[columns],
        frame_id="portfolio_analytics.scenario_portfolio_impacts",
        operation_id=operation_id,
        visual_specs={key: value for key, value in visuals.items() if key in columns},
    )


def errors_dataframe_frame(
    frame: pd.DataFrame,
    *,
    operation_id: str,
) -> TabularFrameResponse:
    columns = [
        "asset_identifier",
        "stage",
        "exception_type",
        "leg",
        "message",
        "traceback",
        "severity",
    ]
    frame = _with_columns(frame, columns)
    if not frame.empty:
        frame["severity"] = frame["severity"].fillna("error")
    return dataframe_to_tabular_frame(
        frame[columns],
        frame_id="portfolio_analytics.pricing_errors",
        operation_id=operation_id,
        field_specs=[
            field("asset_identifier", "string", label="Asset Identifier"),
            field("stage", "string", label="Stage"),
            field("exception_type", "string", label="Exception Type"),
            field("leg", "string", label="Leg"),
            field("message", "string", label="Message"),
            field("traceback", "string", label="Traceback"),
            field("severity", "string", label="Severity"),
        ],
    )


def _totals_long(frame: pd.DataFrame) -> pd.DataFrame:
    if frame is None or frame.empty:
        return pd.DataFrame(columns=["metric", "value", "unit", "source_label"])
    rows: list[dict[str, Any]] = []
    for raw in frame.to_dict(orient="records"):
        source_label = raw.get("source_label")
        for key, value in raw.items():
            if key == "source_label":
                continue
            rows.append(
                {
                    "metric": str(key),
                    "value": value,
                    "unit": _unit_for_metric(str(key)),
                    "source_label": source_label,
                }
            )
    return pd.DataFrame(rows)


def _unit_for_metric(metric: str) -> str | None:
    lowered = metric.lower()
    if "dv01" in lowered or "duration" in lowered:
        return "risk"
    if "price" in lowered or "value" in lowered or "npv" in lowered:
        return "currency"
    if "spread" in lowered or lowered.endswith("_bp"):
        return "bps"
    return None


def _cashflow_time_column(frame: pd.DataFrame) -> str:
    for column in ("cashflow_date", "date", "payment_date", "time_index"):
        if column in frame.columns:
            return column
    return "cashflow_date"


def _cashflow_value_column(frame: pd.DataFrame) -> str:
    for column in ("amount", "cashflow", "value"):
        if column in frame.columns:
            return column
    return "amount"


def _ordered_display_frame(
    frame: pd.DataFrame,
    *,
    preferred: Sequence[str],
    omit: set[str],
) -> pd.DataFrame:
    if frame is None or frame.empty:
        return pd.DataFrame(columns=list(preferred))
    columns = [
        column
        for column in [*preferred, *frame.columns]
        if column in frame.columns and column not in omit
    ]
    return frame.loc[:, list(dict.fromkeys(columns))]


def _with_columns(frame: pd.DataFrame, columns: Sequence[str]) -> pd.DataFrame:
    out = pd.DataFrame() if frame is None else frame.copy()
    for column in columns:
        if column not in out.columns:
            out[column] = pd.NA
    return out
