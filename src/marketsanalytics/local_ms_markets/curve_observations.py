"""Candidate ``msm_pricing`` API for materialized curve observations."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from types import SimpleNamespace
from typing import Any

from msm_pricing.pricing_engine.resolvers import build_curve_from_curve_observation
from msm_pricing.scenarios.curves import (
    key_nodes_to_curve_observation_nodes,
    runtime_observation_building_details,
)

from src.marketsanalytics.local_ms_markets.curve_key_nodes import project_curve_key_node

CurveBuilder = Callable[..., Any]


def build_curve_handle_from_observation(
    *,
    curve: Any,
    building_details: Any,
    observation: Mapping[str, Any],
    effective_curve_date: Any,
    overnight_index_resolver: Callable[..., Any] | None = None,
    curve_builder: CurveBuilder | None = None,
) -> Any:
    """Build a curve from persisted runtime nodes or materialized key-node rates."""

    runtime_details, runtime_observation = materialize_curve_observation(
        building_details=building_details,
        observation=observation,
        effective_curve_date=effective_curve_date,
    )
    builder = curve_builder or build_curve_from_curve_observation
    return builder(
        curve=curve,
        building_details=runtime_details,
        observation=runtime_observation,
        effective_curve_date=effective_curve_date,
        overnight_index_resolver=overnight_index_resolver,
    )


def materialize_curve_observation(
    *,
    building_details: Any,
    observation: Mapping[str, Any],
    effective_curve_date: Any,
) -> tuple[Any, dict[str, Any]]:
    """Convert materialized rate key nodes to the canonical observation-node contract."""

    runtime_observation = dict(observation)
    runtime_details = building_details
    rate_nodes = runtime_rate_key_nodes(runtime_observation.get("key_nodes"))
    if rate_nodes:
        runtime_details = materialized_curve_building_details(building_details)
        runtime_observation["nodes"] = key_nodes_to_curve_observation_nodes(
            rate_nodes,
            building_details=runtime_details,
            effective_curve_date=effective_curve_date,
        )
    return runtime_details, runtime_observation


def materialized_curve_building_details(building_details: Any) -> Any:
    """Resolve explicit output metadata for already-materialized curve nodes."""

    quote_convention = str(getattr(building_details, "quote_convention", "") or "").lower()
    rate_unit = str(getattr(building_details, "rate_unit", "") or "").lower()
    if quote_convention != "helper_quote" and rate_unit != "helper_unit":
        return runtime_observation_building_details(building_details)

    payload = getattr(building_details, "builder_payload", None)
    if not isinstance(payload, Mapping):
        raise ValueError("Helper-curve yield nodes require CurveBuildingDetails.builder_payload.")
    runtime_quote = str(
        payload.get("output_quote_convention") or payload.get("output_quote_type") or ""
    ).lower()
    runtime_unit = str(
        payload.get("output_rate_unit") or payload.get("output_quote_unit") or ""
    ).lower()
    if runtime_quote not in {"zero", "zero_rate", "forward", "forward_rate"}:
        raise ValueError(
            "Helper-curve builder_payload must declare output_quote_convention "
            "as zero_rate or forward_rate."
        )
    if runtime_unit not in {"decimal", "percent"}:
        raise ValueError(
            "Helper-curve builder_payload must declare output_rate_unit as decimal or percent."
        )
    updates = {
        "builder_type": (
            "zero_rate_curve" if runtime_quote in {"zero", "zero_rate"} else "forward_rate_curve"
        ),
        "quote_convention": runtime_quote,
        "rate_unit": runtime_unit,
    }
    model_copy = getattr(building_details, "model_copy", None)
    if callable(model_copy):
        return model_copy(update=updates)
    return SimpleNamespace(**{**vars(building_details), **updates})


def runtime_rate_key_nodes(key_nodes: Any) -> list[Mapping[str, Any]]:
    """Return persisted key nodes that explicitly project to a rate."""

    if not isinstance(key_nodes, Sequence) or isinstance(key_nodes, str | bytes):
        return []
    selected: list[Mapping[str, Any]] = []
    for node in key_nodes:
        if not isinstance(node, Mapping):
            continue
        projection = project_curve_key_node(node)
        if projection.quote_family == "rate" and projection.key_rate is not None:
            selected.append(node)
    return selected


__all__ = [
    "build_curve_handle_from_observation",
    "materialize_curve_observation",
    "materialized_curve_building_details",
    "runtime_rate_key_nodes",
]
