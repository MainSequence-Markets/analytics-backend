"""Unit tests for reusable Main Sequence curve key-node presentation."""

from __future__ import annotations

import pytest

from src.marketsanalytics.local_ms_markets.curve_key_nodes import (
    bump_curve_key_node,
    project_curve_key_node,
)


def test_projects_yield_and_par_quote_nodes_as_decimal_key_rates() -> None:
    bond = project_curve_key_node(
        {
            "helper_type": "fixed_rate_bond_helper",
            "quote": 101.25,
            "quote_type": "clean_price",
            "quote_unit": "price_per_100",
            "yield": 8.75,
            "yield_unit": "percent",
        }
    )
    ois = project_curve_key_node(
        {
            "helper_type": "ois_rate_helper",
            "quote": 0.0825,
            "quote_type": "par_swap_rate",
            "quote_unit": "decimal",
        }
    )

    assert bond.key_rate == pytest.approx(0.0875)
    assert bond.key_rate_type == "yield"
    assert bond.plot_panel == "key_rate"
    assert bond.shockable is True
    assert ois.key_rate == pytest.approx(0.0825)
    assert ois.key_rate_type == "par_swap_rate"


def test_projects_source_context_into_separate_non_rate_panels() -> None:
    spot = project_curve_key_node(
        {
            "quote": 18.25,
            "quote_type": "fx_spot",
            "quote_unit": "mxn_per_usd",
        }
    )
    forward = project_curve_key_node(
        {
            "quote": 0.075,
            "quote_type": "fx_forward_points",
            "quote_unit": "mxn_per_usd",
            "point_scale": 10_000,
        }
    )

    assert spot.plot_panel == "fx_spot"
    assert spot.plot_value == pytest.approx(18.25)
    assert spot.key_rate is None
    assert spot.shockable is False
    assert forward.plot_panel == "fx_forward_points"
    assert forward.plot_value == pytest.approx(0.075)
    assert forward.key_rate is None
    assert forward.shockable is False


def test_key_rate_bumps_copy_nodes_and_preserve_non_rate_context() -> None:
    basis = {
        "quote": 12.0,
        "quote_type": "basis_spread",
        "quote_unit": "basis_points",
    }
    spot = {
        "quote": 18.25,
        "quote_type": "fx_spot",
        "quote_unit": "mxn_per_usd",
    }

    bumped_basis, basis_applied = bump_curve_key_node(basis, bump_bp=5.0)
    bumped_spot, spot_applied = bump_curve_key_node(spot, bump_bp=5.0)

    assert basis["quote"] == 12.0
    assert bumped_basis["quote"] == pytest.approx(17.0)
    assert project_curve_key_node(bumped_basis).key_rate == pytest.approx(0.0017)
    assert basis_applied is True
    assert bumped_spot == spot
    assert spot_applied is False


def test_sofr_future_key_rate_bump_keeps_price_and_implied_rate_aligned() -> None:
    future = {
        "instrument_type": "sofr_future",
        "helper_type": "sofr_future_rate_helper",
        "quote": 95.25,
        "quote_type": "futures_price",
        "quote_unit": "price",
        "implied_rate": 0.0475,
        "implied_rate_unit": "decimal",
    }

    bumped, applied = bump_curve_key_node(future, bump_bp=25.0)

    assert applied is True
    assert future["quote"] == pytest.approx(95.25)
    assert bumped["quote"] == pytest.approx(95.0)
    assert bumped["implied_rate"] == pytest.approx(0.05)
    assert project_curve_key_node(bumped).key_rate == pytest.approx(0.05)
