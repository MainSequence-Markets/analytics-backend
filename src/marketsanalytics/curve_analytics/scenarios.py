"""Fund-competition curve scenario results and source-node projections."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import pandas as pd
from msm_pricing.scenarios.curves import CurveScenario

from src.marketsanalytics.local_ms_markets.curve_key_nodes import (
    bump_curve_key_node,
    project_curve_key_node,
)
from src.marketsanalytics.local_ms_markets.curve_scenarios import (
    key_node_days_to_maturity,
    key_node_maturity_date,
)


@dataclass
class ResolvedCurve:
    """Curve registry, storage, and runtime handles for one index requirement."""

    index_uid: str | None
    index_identifier: str | None = None
    index_display_name: str | None = None
    role_key: str | None = None
    quote_side: str | None = None
    curve_selection_binding_uid: str | None = None
    curve_uid: str | None = None
    curve_identifier: str | None = None
    curve_type: str | None = None
    curve_row: Any = None
    curve_builder_type: str | None = None
    curve_interpolation_method: str | None = None
    curve_compounding: str | None = None
    curve_table_source: str | None = None
    curve_building_details: Any = None
    market_data_set: str | None = None
    market_data_set_uid: str | None = None
    market_data_set_binding_uid: str | None = None
    curve_storage_table_uid: str | None = None
    curve_storage_table_identifier: str | None = None
    effective_curve_date: Any = None
    curve_observation: dict[str, Any] = field(default_factory=dict)
    base_nodes: list[dict[str, Any]] = field(default_factory=list)
    runtime_nodes: list[dict[str, Any]] = field(default_factory=list)
    key_nodes: list[dict[str, Any]] = field(default_factory=list)
    base_handle: Any = None
    convention: Any = None
    status: str = "error"
    message: str | None = None


@dataclass
class CurveScenarioServiceResult:
    """Domain frames produced by one curve scenario request."""

    request_hash: str
    source_frame: pd.DataFrame = field(default_factory=pd.DataFrame)
    valuation_inputs: pd.DataFrame = field(default_factory=pd.DataFrame)
    curve_requirements: pd.DataFrame = field(default_factory=pd.DataFrame)
    curve_universe: pd.DataFrame = field(default_factory=pd.DataFrame)
    base_curve_nodes: pd.DataFrame = field(default_factory=pd.DataFrame)
    bumped_curve_nodes: pd.DataFrame = field(default_factory=pd.DataFrame)
    par_curve_points: pd.DataFrame = field(default_factory=pd.DataFrame)
    effective_curve_dates: pd.DataFrame = field(default_factory=pd.DataFrame)
    price_breakdown: pd.DataFrame = field(default_factory=pd.DataFrame)
    scenario_price_breakdown: pd.DataFrame = field(default_factory=pd.DataFrame)
    analytics_lines: pd.DataFrame = field(default_factory=pd.DataFrame)
    analytics_totals: pd.DataFrame = field(default_factory=pd.DataFrame)
    cashflows: pd.DataFrame = field(default_factory=pd.DataFrame)
    line_impacts: pd.DataFrame = field(default_factory=pd.DataFrame)
    portfolio_impacts: pd.DataFrame = field(default_factory=pd.DataFrame)
    carry_impacts: pd.DataFrame = field(default_factory=pd.DataFrame)
    errors: list[dict[str, Any]] = field(default_factory=list)
    total_base_price: float | None = None
    total_scenario_price: float | None = None


def curve_nodes_table(
    resolved_curves: Sequence[ResolvedCurve],
    scenario: CurveScenario,
    *,
    leg: str,
    scenario_name: str,
) -> pd.DataFrame:
    """Return base or scenario source key nodes, bumped by curve identity."""

    rows: list[dict[str, Any]] = []
    for resolved in resolved_curves:
        spec = scenario.shock_for(resolved.curve_identifier)
        for node_index, raw_node in enumerate(resolved.key_nodes or []):
            node = dict(raw_node)
            days = key_node_days_to_maturity(
                node,
                effective_curve_date=resolved.effective_curve_date,
            )
            plot_days = max(int(days or 0), 0)
            base_plot = project_curve_key_node(node)
            if base_plot.shockable and plot_days <= 0:
                continue
            requested_bump_bp = (
                0.0 if leg == "base" or plot_days <= 0 else spec.total_bp_for_days(plot_days)
            )
            display_node, bump_applied = bump_curve_key_node(
                node,
                bump_bp=requested_bump_bp,
            )
            display_plot = project_curve_key_node(display_node)
            maturity_date = key_node_maturity_date(node)
            tenor = str(
                display_node.get("tenor")
                or ("Spot" if plot_days == 0 and base_plot.quote_family == "fx_spot" else None)
                or _days_to_label(plot_days)
            )
            rows.append(
                {
                    "index_uid": resolved.index_uid,
                    "index_identifier": resolved.index_identifier,
                    "curve_uid": resolved.curve_uid,
                    "curve_identifier": resolved.curve_identifier,
                    "effective_curve_date": resolved.effective_curve_date,
                    "valuation_date": _to_utc_datetime(
                        resolved.curve_observation.get("time_index")
                    ),
                    "node_index": node_index,
                    "key_rate_key": str(plot_days) if plot_days > 0 else None,
                    "key_rate_label": tenor,
                    "asset_identifier": display_node.get("asset_identifier"),
                    "instrument_type": display_node.get("instrument_type"),
                    "helper_type": display_node.get("helper_type"),
                    "tenor": tenor,
                    "maturity_date": maturity_date,
                    "pillar_date": _to_utc_datetime(display_node.get("pillar_date")),
                    "earliest_date": _to_utc_datetime(display_node.get("earliest_date")),
                    "days_to_maturity": plot_days,
                    "years_to_maturity": float(plot_days) / 365.0,
                    "quote": _numeric_or_na(display_node.get("quote")),
                    "quote_type": display_node.get("quote_type"),
                    "quote_unit": display_node.get("quote_unit"),
                    "quote_side": display_node.get("quote_side"),
                    "quote_source": display_node.get("quote_source"),
                    "source_quote": _numeric_or_value(display_node.get("source_quote")),
                    "source_quote_unit": display_node.get("source_quote_unit"),
                    "source_quote_type": display_node.get("source_quote_type"),
                    "yield": _numeric_or_na(display_node.get("yield")),
                    "yield_type": display_node.get("yield_type"),
                    "yield_unit": display_node.get("yield_unit"),
                    "implied_rate": _numeric_or_na(display_node.get("implied_rate")),
                    "implied_rate_unit": display_node.get("implied_rate_unit"),
                    "key_rate": _numeric_or_na(display_plot.key_rate),
                    "base_key_rate": _numeric_or_na(base_plot.key_rate),
                    "key_rate_type": display_plot.key_rate_type,
                    "display_rate": _numeric_or_na(display_plot.key_rate),
                    "display_rate_type": display_plot.key_rate_type,
                    "node_yield": _numeric_or_na(display_plot.key_rate),
                    "quote_family": display_plot.quote_family,
                    "plot_panel": display_plot.plot_panel,
                    "plot_value": _numeric_or_na(display_plot.plot_value),
                    "plot_unit": display_plot.plot_unit,
                    "shockable": bool(base_plot.shockable),
                    "shock_field": base_plot.shock_field,
                    "bump_bp": requested_bump_bp if bump_applied else 0.0,
                    "requested_bump_bp": requested_bump_bp,
                    "node_details_json": json.dumps(
                        display_node,
                        default=str,
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    "scenario": leg,
                    "scenario_name": scenario_name,
                    "status": resolved.status,
                    "message": resolved.message,
                }
            )
    return pd.DataFrame(rows)


def _days_to_label(days: int) -> str:
    if days % 365 == 0:
        return f"{days // 365}Y"
    if days % 30 == 0:
        return f"{days // 30}M"
    return f"{days}D"


def _numeric_or_na(value: Any) -> float | Any:
    if value in (None, ""):
        return pd.NA
    try:
        return float(value)
    except (TypeError, ValueError):
        return pd.NA


def _numeric_or_value(value: Any) -> Any:
    if value in (None, ""):
        return pd.NA
    try:
        return float(value)
    except (TypeError, ValueError):
        return value


def _to_utc_datetime(value: Any) -> dt.datetime | None:
    if value in (None, ""):
        return None
    timestamp = pd.Timestamp(value)
    if pd.isna(timestamp):
        return None
    if timestamp.tzinfo is None:
        timestamp = timestamp.tz_localize("UTC")
    else:
        timestamp = timestamp.tz_convert("UTC")
    return timestamp.to_pydatetime()


__all__ = [
    "CurveScenarioServiceResult",
    "ResolvedCurve",
    "curve_nodes_table",
]
