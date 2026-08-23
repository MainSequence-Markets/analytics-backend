"""Candidate Valmer curve-runtime API built on the generic pricing preview."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from msm_pricing.scenarios.curves import CurveBumpSpec
from valmer_connectors.instruments.curve_reconstruction import resolve_valmer_overnight_index

from src.marketsanalytics.local_ms_markets.curve_observations import (
    build_curve_handle_from_observation,
)
from src.marketsanalytics.local_ms_markets.curve_scenarios import (
    build_curve_scenario_handle,
)


def build_valmer_curve_handle_from_observation(
    *,
    curve: Any,
    building_details: Any,
    observation: Mapping[str, Any],
    effective_curve_date: Any,
) -> Any:
    """Build a Valmer-backed curve with the provider's overnight-index resolver."""

    return build_curve_handle_from_observation(
        curve=curve,
        building_details=building_details,
        observation=observation,
        effective_curve_date=effective_curve_date,
        overnight_index_resolver=resolve_valmer_overnight_index,
    )


def build_valmer_curve_scenario_handle(
    *,
    curve: Any,
    building_details: Any,
    observation: Mapping[str, Any],
    key_nodes: Sequence[Mapping[str, Any]],
    effective_curve_date: Any,
    bump_spec: CurveBumpSpec,
    base_handle: Any,
) -> Any:
    """Build a Valmer scenario curve while preserving provider source-node semantics."""

    return build_curve_scenario_handle(
        curve=curve,
        building_details=building_details,
        observation=observation,
        key_nodes=key_nodes,
        effective_curve_date=effective_curve_date,
        bump_spec=bump_spec,
        base_handle=base_handle,
        overnight_index_resolver=resolve_valmer_overnight_index,
    )


__all__ = [
    "build_valmer_curve_handle_from_observation",
    "build_valmer_curve_scenario_handle",
]
