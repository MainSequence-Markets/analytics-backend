"""Candidate ``msm_pricing`` curve-scenario API for persisted key nodes."""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import pandas as pd
from msm_pricing.pricing_engine.curves import is_rate_helper_curve_build
from msm_pricing.scenarios.curves import CurveBumpSpec, build_scenario_curve_handle, tenor_to_days

from src.marketsanalytics.local_ms_markets.curve_key_nodes import (
    bump_curve_key_node,
    project_curve_key_node,
)
from src.marketsanalytics.local_ms_markets.curve_observations import (
    build_curve_handle_from_observation,
    runtime_rate_key_nodes,
)


def build_curve_scenario_handle(
    *,
    curve: Any,
    building_details: Any,
    observation: Mapping[str, Any],
    key_nodes: Sequence[Mapping[str, Any]],
    effective_curve_date: Any,
    bump_spec: CurveBumpSpec,
    base_handle: Any,
    overnight_index_resolver: Callable[..., Any] | None = None,
) -> Any:
    """Build one scenario handle from the curve's persisted source representation."""

    if bump_spec.is_empty():
        return base_handle
    if runtime_rate_key_nodes(key_nodes):
        return _build_materialized_rate_scenario_handle(
            curve=curve,
            building_details=building_details,
            observation=observation,
            key_nodes=key_nodes,
            effective_curve_date=effective_curve_date,
            bump_spec=bump_spec,
            overnight_index_resolver=overnight_index_resolver,
        )
    if is_rate_helper_curve_build(building_details):
        return _build_rate_helper_scenario_handle(
            curve=curve,
            building_details=building_details,
            observation=observation,
            key_nodes=key_nodes,
            effective_curve_date=effective_curve_date,
            bump_spec=bump_spec,
            base_handle=base_handle,
            overnight_index_resolver=overnight_index_resolver,
        )
    return build_scenario_curve_handle(
        curve=curve,
        building_details=building_details,
        observation=observation,
        bump_spec=bump_spec,
        effective_curve_date=effective_curve_date,
        overnight_index_resolver=overnight_index_resolver,
    )


def _build_rate_helper_scenario_handle(
    *,
    curve: Any,
    building_details: Any,
    observation: Mapping[str, Any],
    key_nodes: Sequence[Mapping[str, Any]],
    effective_curve_date: Any,
    bump_spec: CurveBumpSpec,
    base_handle: Any,
    overnight_index_resolver: Callable[..., Any] | None,
) -> Any:
    bumped_key_nodes: list[dict[str, Any]] = []
    applied_count = 0
    for raw_node in key_nodes:
        days = key_node_days_to_maturity(
            raw_node,
            effective_curve_date=effective_curve_date,
        )
        projection = project_curve_key_node(raw_node)
        if days is None or days <= 0:
            if projection.shockable:
                raise ValueError(
                    f"Shockable curve key node is missing positive maturity: {raw_node!r}."
                )
            bumped_key_nodes.append(dict(raw_node))
            continue
        bumped_node, applied = bump_curve_key_node(
            raw_node,
            bump_bp=bump_spec.total_bp_for_days(days),
        )
        bumped_key_nodes.append(bumped_node)
        applied_count += int(applied)

    if applied_count == 0:
        return base_handle

    scenario_observation = dict(observation)
    scenario_observation.update(
        {
            "curve_identifier": getattr(curve, "unique_identifier", None),
            "time_index": effective_curve_date,
            "key_nodes": bumped_key_nodes,
        }
    )
    return build_curve_handle_from_observation(
        curve=curve,
        building_details=building_details,
        observation=scenario_observation,
        effective_curve_date=effective_curve_date,
        overnight_index_resolver=overnight_index_resolver,
    )


def _build_materialized_rate_scenario_handle(
    *,
    curve: Any,
    building_details: Any,
    observation: Mapping[str, Any],
    key_nodes: Sequence[Mapping[str, Any]],
    effective_curve_date: Any,
    bump_spec: CurveBumpSpec,
    overnight_index_resolver: Callable[..., Any] | None,
) -> Any:
    bumped_key_nodes: list[dict[str, Any]] = []
    for raw_node in key_nodes:
        days = key_node_days_to_maturity(
            raw_node,
            effective_curve_date=effective_curve_date,
        )
        if days is None or days <= 0:
            raise ValueError(f"Curve key node is missing positive maturity: {raw_node!r}.")
        bumped_node, _ = bump_curve_key_node(
            raw_node,
            bump_bp=bump_spec.total_bp_for_days(days),
        )
        bumped_key_nodes.append(bumped_node)

    scenario_observation = dict(observation)
    scenario_observation.update(
        {
            "curve_identifier": getattr(curve, "unique_identifier", None),
            "time_index": effective_curve_date,
            "key_nodes": bumped_key_nodes,
        }
    )
    return build_curve_handle_from_observation(
        curve=curve,
        building_details=building_details,
        observation=scenario_observation,
        effective_curve_date=effective_curve_date,
        overnight_index_resolver=overnight_index_resolver,
    )


def key_node_days_to_maturity(
    node: Mapping[str, Any],
    *,
    effective_curve_date: Any,
) -> int | None:
    """Resolve explicit days, maturity/pillar date, then approximate tenor."""

    raw_days = node.get("days_to_maturity")
    if raw_days not in (None, ""):
        try:
            return int(float(raw_days))
        except (TypeError, ValueError):
            pass

    maturity = key_node_maturity_date(node)
    effective = _to_utc_datetime(effective_curve_date)
    if maturity is not None and effective is not None:
        return int((pd.Timestamp(maturity).date() - effective.date()).days)

    parsed_tenor = tenor_to_days(node.get("tenor"))
    return int(parsed_tenor) if parsed_tenor is not None else None


def key_node_maturity_date(node: Mapping[str, Any]) -> dt.datetime | None:
    value = node.get("maturity_date") or node.get("pillar_date")
    return _to_utc_datetime(value)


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
    "build_curve_scenario_handle",
    "key_node_days_to_maturity",
    "key_node_maturity_date",
]
