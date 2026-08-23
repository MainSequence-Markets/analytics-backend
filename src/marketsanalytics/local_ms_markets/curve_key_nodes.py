"""Candidate generic plotting and shocking behavior for pricing curve key nodes."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

from msm_pricing.pricing_engine.curves.quote_units import (
    BASIS_SPREAD_QUOTE_TYPES,
    FX_FORWARD_POINT_QUOTE_TYPES,
    PRICE_QUOTE_TYPES,
    RATE_QUOTE_TYPES,
    key_node_basis_spread,
    key_node_decimal_rate,
    key_node_fx_forward_points,
)
from msm_pricing.scenarios.curves.key_node_bumps import bumped_raw_rate

_BOND_HELPER_TYPES = frozenset({"zero_coupon_bond_helper", "fixed_rate_bond_helper"})
_PRICE_LIKE_QUOTE_TYPES = PRICE_QUOTE_TYPES | frozenset(
    {"clean_price", "dirty_price", "price_per_100", "price_per_face"}
)
_FX_SPOT_QUOTE_TYPES = frozenset({"fx_spot", "spot"})


@dataclass(frozen=True)
class CurveKeyNodePlot:
    """Normalized plotting semantics for one persisted construction node."""

    quote_family: str
    plot_panel: str
    plot_value: float | None
    plot_unit: str | None
    key_rate: float | None
    key_rate_type: str | None
    shockable: bool
    shock_field: str | None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def project_curve_key_node(node: Mapping[str, Any]) -> CurveKeyNodePlot:
    """Convert one standard pricing key node into typed plotting semantics."""

    rate_field, rate_type = _key_rate_field(node)
    if rate_field is not None:
        key_rate = key_node_decimal_rate(node)
        return CurveKeyNodePlot(
            quote_family="rate",
            plot_panel="key_rate",
            plot_value=key_rate,
            plot_unit="decimal",
            key_rate=key_rate,
            key_rate_type=rate_type,
            shockable=True,
            shock_field=rate_field,
        )

    quote_type = _token(node.get("quote_type"))
    if quote_type in BASIS_SPREAD_QUOTE_TYPES:
        key_rate = key_node_basis_spread(node)
        return CurveKeyNodePlot(
            quote_family="basis_spread",
            plot_panel="basis_spread",
            plot_value=key_rate,
            plot_unit="decimal",
            key_rate=key_rate,
            key_rate_type="basis_spread",
            shockable=True,
            shock_field="quote",
        )

    if quote_type in FX_FORWARD_POINT_QUOTE_TYPES:
        return CurveKeyNodePlot(
            quote_family="fx_forward_points",
            plot_panel="fx_forward_points",
            plot_value=key_node_fx_forward_points(node),
            plot_unit=_optional_token(node.get("quote_unit")),
            key_rate=None,
            key_rate_type=None,
            shockable=False,
            shock_field=None,
        )

    quote = _optional_finite_float(node.get("quote"))
    if quote_type in _FX_SPOT_QUOTE_TYPES:
        return CurveKeyNodePlot(
            quote_family="fx_spot",
            plot_panel="fx_spot",
            plot_value=quote,
            plot_unit=_optional_token(node.get("quote_unit")),
            key_rate=None,
            key_rate_type=None,
            shockable=False,
            shock_field=None,
        )

    if quote_type in _PRICE_LIKE_QUOTE_TYPES or "price" in quote_type:
        return CurveKeyNodePlot(
            quote_family="price",
            plot_panel="price",
            plot_value=quote,
            plot_unit=_optional_token(node.get("quote_unit")),
            key_rate=None,
            key_rate_type=None,
            shockable=False,
            shock_field=None,
        )

    family = quote_type or "quote"
    return CurveKeyNodePlot(
        quote_family=family,
        plot_panel=family,
        plot_value=quote,
        plot_unit=_optional_token(node.get("quote_unit")),
        key_rate=None,
        key_rate_type=None,
        shockable=False,
        shock_field=None,
    )


def bump_curve_key_node(
    node: Mapping[str, Any],
    *,
    bump_bp: float,
) -> tuple[dict[str, Any], bool]:
    """Return a copied key node with a supported key-rate bump applied."""

    out = dict(node)
    requested_bump = _finite_float(bump_bp, field_name="bump_bp")
    projection = project_curve_key_node(out)
    if not projection.shockable or abs(requested_bump) <= 1e-12:
        return out, False

    field = projection.shock_field
    if field in {"yield", "yield_value"}:
        out[field] = bumped_raw_rate(
            out[field],
            unit=_first_present(out, "yield_unit", "quote_unit", "rate_unit"),
            bump_bp=requested_bump,
        )
        return out, True

    if projection.quote_family == "basis_spread":
        out["quote"] = _bump_basis_spread_raw(
            out["quote"],
            unit=_first_present(out, "quote_unit", "rate_unit"),
            bump_bp=requested_bump,
        )
        return out, True

    if field == "quote":
        out["quote"] = bumped_raw_rate(
            out["quote"],
            unit=_first_present(out, "quote_unit", "rate_unit"),
            bump_bp=requested_bump,
        )
        return out, True

    if field == "implied_rate":
        out["implied_rate"] = bumped_raw_rate(
            out["implied_rate"],
            unit=_first_present(out, "implied_rate_unit", "rate_unit", "quote_unit"),
            bump_bp=requested_bump,
        )
        _align_rate_future_price(out, bump_bp=requested_bump)
        return out, True

    raise ValueError(f"Unsupported key-rate shock field {field!r} for node {node!r}.")


def _key_rate_field(node: Mapping[str, Any]) -> tuple[str | None, str | None]:
    helper_type = _token(node.get("helper_type"))
    if _has_value(node.get("yield")):
        return "yield", _optional_token(node.get("yield_type")) or "yield"
    if _has_value(node.get("yield_value")):
        return "yield_value", _optional_token(node.get("yield_type")) or "yield"

    quote_type = _token(node.get("quote_type"))
    if quote_type in RATE_QUOTE_TYPES and _has_value(node.get("quote")):
        return "quote", quote_type
    if _has_value(node.get("implied_rate")):
        return "implied_rate", "implied_rate"

    if helper_type in _BOND_HELPER_TYPES:
        return None, None
    return None, None


def _align_rate_future_price(node: dict[str, Any], *, bump_bp: float) -> None:
    """Keep standard 100-minus-rate future prices aligned with implied rates."""

    quote_type = _token(node.get("quote_type"))
    helper_type = _token(node.get("helper_type"))
    instrument_type = _token(node.get("instrument_type"))
    if quote_type not in PRICE_QUOTE_TYPES:
        return
    if "future" not in helper_type and "future" not in instrument_type:
        return
    quote = _optional_finite_float(node.get("quote"))
    if quote is None:
        return
    node["quote"] = quote - float(bump_bp) / 100.0


def _bump_basis_spread_raw(value: Any, *, unit: Any, bump_bp: float) -> float:
    raw = _finite_float(value, field_name="basis_spread")
    unit_text = _token(unit)
    if unit_text in {"decimal", "decimals"}:
        return raw + float(bump_bp) / 10_000.0
    if unit_text in {"percent", "percentage"}:
        return raw + float(bump_bp) / 100.0
    if unit_text in {"bp", "bps", "basis_point", "basis_points"}:
        return raw + float(bump_bp)
    raise ValueError(f"Cannot bump basis spread without an explicit supported unit: {unit!r}.")


def _first_present(node: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        value = node.get(key)
        if _has_value(value):
            return value
    return None


def _has_value(value: Any) -> bool:
    return value not in (None, "")


def _optional_finite_float(value: Any) -> float | None:
    if not _has_value(value):
        return None
    return _finite_float(value, field_name="quote")


def _finite_float(value: Any, *, field_name: str) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a finite number.") from exc
    if not math.isfinite(out):
        raise ValueError(f"{field_name} must be a finite number.")
    return out


def _token(value: Any) -> str:
    return str(value or "").strip().lower()


def _optional_token(value: Any) -> str | None:
    token = _token(value)
    return token or None


__all__ = [
    "CurveKeyNodePlot",
    "bump_curve_key_node",
    "project_curve_key_node",
]
