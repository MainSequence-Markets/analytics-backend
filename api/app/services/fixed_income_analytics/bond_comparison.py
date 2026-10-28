"""Valmer data API reads for the Bond Comparison universe shell."""

from __future__ import annotations

import datetime as dt
import time
from threading import Lock
from typing import Any

import pandas as pd

from api.app.contracts.fixed_income_analytics.bond_comparison import (
    BondComparisonFiltersResponse,
    BondComparisonRequest,
    BondComparisonResponse,
)
from api.app.services.fixed_income_analytics import bonds
from api.app.services.portfolio_sources.mexico_fund_competition.asset_universe import (
    resolve_portfolio_asset_universe,
)
from api.app.transport.tabular import (
    dataframe_to_tabular_frame,
    datetime_visual,
    field,
    number,
)
from src.marketsanalytics.fixed_income.bond_comparison import build_bond_comparison
from src.marketsanalytics.platform import valmer_api

MAX_COMPARISON_ROWS = 2000
DEFAULT_MIN_DAYS = 1
DEFAULT_MAX_DAYS = 12000
FILTER_CACHE_SECONDS = 5 * 60
_FILTER_CACHE_LOCK = Lock()
_FILTER_CACHE: dict[
    tuple[dt.date, str | None],
    tuple[float, BondComparisonFiltersResponse],
] = {}


class BondComparisonUniverseTooLarge(ValueError):
    """Raised when a filter would transfer an unsafe comparison universe."""


def bond_comparison_filters(
    *,
    valuation_date: dt.date | None,
    security_type: str | None,
) -> BondComparisonFiltersResponse:
    """Return dynamic Valmer dimensions without transferring the catalog."""

    selected_time = bonds.resolve_valuation_time(valuation_date)
    normalized_security_type = security_type.strip() if security_type else None
    cache_key = (selected_time.date(), normalized_security_type)
    now = time.monotonic()
    with _FILTER_CACHE_LOCK:
        cached = _FILTER_CACHE.get(cache_key)
        if cached and cached[0] > now:
            return cached[1]
    options = valmer_api.valmer_data_client().bond_comparison_filters(
        valuation_date=selected_time.date(),
        security_type=normalized_security_type,
    )
    response = BondComparisonFiltersResponse(
        valuation_dates=[value.date() for value in bonds.valuation_times()],
        selected_valuation_date=selected_time.date(),
        security_types=list(options.get("security_types") or []),
        issuers=list(options.get("issuers") or []),
        currencies=list(options.get("currencies") or []),
        sectors=list(options.get("sectors") or []),
        ratings=list(options.get("ratings") or []),
        reset_types=list(options.get("reset_types") or []),
        min_days=DEFAULT_MIN_DAYS,
        max_days=DEFAULT_MAX_DAYS,
        instrument_count=int(options.get("instrument_count") or 0),
    )
    with _FILTER_CACHE_LOCK:
        _FILTER_CACHE[cache_key] = (now + FILTER_CACHE_SECONDS, response)
        expired = [key for key, (expiry, _) in _FILTER_CACHE.items() if expiry <= now]
        for key in expired:
            _FILTER_CACHE.pop(key, None)
    return response


def bond_comparison(request: BondComparisonRequest) -> BondComparisonResponse:
    """Return one Valmer-filtered universe and its regression analytics."""

    selected_time = bonds.resolve_valuation_time(request.valuation_date)
    scope_identifiers, scope_provenance, scope_context = _portfolio_universe_scope(request)
    universe = valmer_api.valmer_data_client().bond_comparison_universe(
        {
            "valuation_date": selected_time.date(),
            "asset_identifiers": (
                scope_identifiers if request.scope == "portfolio_universe" else None
            ),
            "security_types": request.security_types,
            "issuers": request.issuers,
            "currencies": request.currencies,
            "sectors": request.sectors,
            "ratings": request.ratings,
            "rate_types": request.rate_types,
            "reset_types": request.reset_types,
            "min_days": request.min_days,
            "max_days": request.max_days,
            "axis": request.axis,
            "max_rows": MAX_COMPARISON_ROWS,
        }
    )
    rows = valmer_api.frame_rows(universe)
    total_rows = bonds.total_rows(universe, rows)
    if total_rows > MAX_COMPARISON_ROWS:
        raise BondComparisonUniverseTooLarge(
            f"The selected filters match {total_rows:,} instruments. Narrow the universe "
            f"to {MAX_COMPARISON_ROWS:,} or fewer before running Bond Comparison."
        )
    for row in rows:
        row.update(scope_provenance.get(str(row.get("asset_identifier")), {}))

    analysis = build_bond_comparison(
        pd.DataFrame(rows),
        None,
        valuation_date=selected_time.date(),
        axis=request.axis,
    )
    common_context = {
        "provider": "Valmer",
        "valuation_date": selected_time.date().isoformat(),
        "axis": request.axis,
        "filters": _request_context(request),
        "scope": scope_context,
        "total_rows": total_rows,
        "plotted_rows": analysis.plotted_instruments,
        "maximum_rows": MAX_COMPARISON_ROWS,
        "spread_z_score_window_days": 365,
        "spread_z_score_minimum_observations": 30,
        "spread_z_score_ddof": 0,
        "coupon_carry_days": 30,
        "coupon_carry_excludes": ["funding", "roll-down"],
    }
    instruments = dataframe_to_tabular_frame(
        analysis.instruments,
        frame_id="fixed_income_analytics.bond_comparison.instruments",
        operation_id="debtAnalysisBondComparison",
        source_context=common_context,
        field_specs=_instrument_fields(),
        visual_specs=_instrument_visuals(),
    )
    scatter = dataframe_to_tabular_frame(
        analysis.scatter,
        frame_id="fixed_income_analytics.bond_comparison.scatter",
        operation_id="debtAnalysisBondComparisonScatter",
        source_context=common_context,
        field_specs=[
            field("asset_identifier", "string", label="Instrument", nullable=False),
            field("instrument_label", "string", label="Label", nullable=False),
            field("duration", "number", label="Duration", nullable=False),
            field(
                "value",
                "number",
                label="Yield (%)" if request.axis == "yield" else "Spread (%)",
                nullable=False,
            ),
            field("fitted_value", "number", label="Fitted Value"),
            field("residual", "number", label="Residual"),
            field("relative_signal", "string", label="Relative Signal"),
            field("security_type", "string", label="Security Type"),
            field("issuer", "string", label="Issuer"),
            field("rate_type", "string", label="Rate Type"),
            field("reset_type", "string", label="Reset Type"),
            field("market_segment", "string", label="Market Segment"),
            field("rating", "string", label="Rating"),
        ],
        visual_specs={
            "duration": number(4),
            "value": number(4),
            "fitted_value": number(4),
            "residual": number(4),
        },
    )
    regression = dataframe_to_tabular_frame(
        analysis.regression,
        frame_id="fixed_income_analytics.bond_comparison.regression",
        operation_id="debtAnalysisBondComparisonRegression",
        source_context=common_context,
        field_specs=[
            field("axis", "string", label="Axis", nullable=False),
            field("status", "string", label="Status", nullable=False),
            field("intercept", "number", label="Intercept"),
            field("slope", "number", label="Slope"),
            field("r_squared", "number", label="R Squared"),
            field("observation_count", "integer", label="Observations", nullable=False),
            field("x_min", "number", label="Minimum Duration"),
            field("x_max", "number", label="Maximum Duration"),
            field("y_min", "number", label="Minimum Value"),
            field("y_max", "number", label="Maximum Value"),
        ],
        visual_specs={
            "intercept": number(6),
            "slope": number(6),
            "r_squared": number(4),
        },
    )
    z_score_rows = int(analysis.instruments["spread_z_score_1y"].notna().sum())
    carry_rows = int(analysis.instruments["coupon_carry_30d_bp"].notna().sum())
    delta_rows = int(
        analysis.instruments[["yield_change_bp", "spread_change_bp"]].notna().any(axis=1).sum()
    )
    source_status_rows = [
        {
            "capability": "Comparison scope",
            "status": "ready",
            "source": (
                "Portfolio group memberships + latest portfolio weights"
                if request.scope == "portfolio_universe"
                else "Entire connected market"
            ),
            "detail": (
                f"{scope_context['portfolio_count']:,} portfolios across "
                f"{scope_context['group_count']:,} groups contributed "
                f"{scope_context['asset_count']:,} held instruments."
                if request.scope == "portfolio_universe"
                else "No portfolio restriction was applied."
            ),
        },
        {
            "capability": "Valmer comparison universe",
            "status": "ready",
            "source": "ValmerAssetDetailsTable + ValmerVectorPricesStorage",
            "detail": f"{total_rows:,} filtered instruments at the selected snapshot.",
        },
        {
            "capability": "Duration regression",
            "status": "ready" if analysis.plotted_instruments >= 2 else "partial",
            "source": "Valmer duration and selected market metric",
            "detail": f"{analysis.plotted_instruments:,} instruments have both chart fields.",
            "available_count": analysis.plotted_instruments,
            "total_count": total_rows,
        },
        {
            "capability": "Previous-observation yield/spread deltas",
            "status": _coverage_status(delta_rows, total_rows),
            "source": "Immediately preceding Valmer vector observation",
            "detail": f"{delta_rows:,} instruments have at least one prior quote metric.",
            "available_count": delta_rows,
            "total_count": total_rows,
        },
        {
            "capability": "1Y spread z-score coverage",
            "status": _coverage_status(z_score_rows, total_rows),
            "source": "Trailing 365-day Valmer SOBRETASA history",
            "detail": (
                f"{z_score_rows:,} instruments meet the 30-observation population-"
                "standard-deviation requirement."
            ),
            "available_count": z_score_rows,
            "total_count": total_rows,
        },
        {
            "capability": "30-day coupon carry",
            "status": _coverage_status(carry_rows, total_rows),
            "source": "Valmer current_coupon decimal rate",
            "detail": (
                f"{carry_rows:,} instruments have coupon carry; funding and roll-down "
                "are intentionally excluded."
            ),
            "available_count": carry_rows,
            "total_count": total_rows,
        },
    ]
    source_status = dataframe_to_tabular_frame(
        pd.DataFrame(source_status_rows),
        frame_id="fixed_income_analytics.bond_comparison.source_status",
        operation_id="debtAnalysisBondComparisonSourceStatus",
        source_context=common_context,
    )
    return BondComparisonResponse(
        valuation_date=selected_time.date(),
        axis=request.axis,
        instruments=instruments,
        scatter=scatter,
        regression=regression,
        source_status=source_status,
    )


def _coverage_status(available: int, total: int) -> str:
    if available <= 0 or total <= 0:
        return "unavailable"
    if available < total:
        return "partial"
    return "ready"


def _request_context(request: BondComparisonRequest) -> dict[str, Any]:
    return {
        "scope": request.scope,
        "group_uids": request.group_uids,
        "portfolio_uids": request.portfolio_uids,
        "security_types": request.security_types,
        "issuers": request.issuers,
        "currencies": request.currencies,
        "sectors": request.sectors,
        "ratings": request.ratings,
        "rate_types": request.rate_types,
        "reset_types": request.reset_types,
        "min_days": request.min_days,
        "max_days": request.max_days,
    }


def _portfolio_universe_scope(
    request: BondComparisonRequest,
) -> tuple[list[str], dict[str, dict[str, Any]], dict[str, Any]]:
    if request.scope == "market":
        return [], {}, {"mode": "market", "group_count": 0, "portfolio_count": 0, "asset_count": 0}

    resolved = resolve_portfolio_asset_universe(
        request.group_uids,
        portfolio_uids=request.portfolio_uids,
    )
    return (
        list(resolved.asset_identifiers),
        resolved.provenance,
        {
            "mode": "portfolio_universe",
            "group_count": resolved.group_count,
            "portfolio_count": resolved.portfolio_count,
            "asset_count": resolved.asset_count,
        },
    )


def _instrument_fields() -> list[dict[str, Any]]:
    return [
        field("asset_uid", "string", label="Asset UID", nullable=False),
        field("asset_identifier", "string", label="Instrument", nullable=False),
        field("security_type", "string", label="Security Type"),
        field("issuer", "string", label="Issuer"),
        field("series", "string", label="Series"),
        field("name", "string", label="Name"),
        field("sector", "string", label="Sector"),
        field("currency", "string", label="Currency"),
        field("rate_type", "string", label="Rate Type", nullable=False),
        field("reset_type", "string", label="Reset Type", nullable=False),
        field("market_segment", "string", label="Market Segment", nullable=False),
        field("rating", "string", label="Rating"),
        field("rating_agency", "string", label="Rating Agency"),
        field("maturity_date", "date", label="Maturity"),
        field("days_to_maturity", "integer", label="Days to Maturity"),
        field("issue_date", "date", label="Issue Date"),
        field("issue_term", "number", label="Issue Term (days)"),
        field("issued_amount", "number", label="Issued Amount"),
        field("face_value", "number", label="Face Value"),
        field("underlying", "string", label="Underlying"),
        field("coupon_frequency", "string", label="Coupon Frequency"),
        field("coupon_rate", "number", label="Coupon Rate (%)"),
        field("coupon_rule", "string", label="Coupon Rule"),
        field("coupons_at_issue", "integer", label="Coupons at Issue"),
        field("reference_m_bond", "string", label="Reference M-Bond"),
        field("reference_m_bond_identifier", "string", label="Reference Identifier"),
        field("reference_m_bond_yield", "number", label="Reference Yield (%)"),
        field("yield_vs_reference_bp", "number", label="Yield vs Reference (bp)"),
        field("placement_yield", "number", label="Placement Yield (%)"),
        field("placement_spread", "number", label="Placement Spread (%)"),
        field("yield_rate", "number", label="Valmer Yield (%)"),
        field("spread", "number", label="Valmer Spread (%)"),
        field("previous_yield_rate", "number", label="Previous Yield (%)"),
        field("previous_spread", "number", label="Previous Spread (%)"),
        field("yield_change_bp", "number", label="Yield Change (bp)"),
        field("spread_change_bp", "number", label="Spread Change (bp)"),
        field("yield_vs_placement_bp", "number", label="Yield vs Placement (bp)"),
        field("spread_vs_placement_bp", "number", label="Spread vs Placement (bp)"),
        field("spread_mean_1y", "number", label="Spread Mean 1Y (%)"),
        field("spread_std_1y", "number", label="Spread Std 1Y (%)"),
        field(
            "spread_observations_1y",
            "integer",
            label="Spread Observations 1Y",
        ),
        field("spread_z_score_1y", "number", label="Spread Z-Score 1Y"),
        field("bid_yield", "number", label="Bid Yield (%)"),
        field("ask_yield", "number", label="Ask Yield (%)"),
        field("bid_spread", "number", label="Bid Spread (%)"),
        field("ask_spread", "number", label="Ask Spread (%)"),
        field("posted_bid", "number", label="Posted Bid"),
        field("posted_ask", "number", label="Posted Ask"),
        field("clean_price", "number", label="Clean Price"),
        field("dirty_price", "number", label="Dirty Price"),
        field("theoretical_price", "number", label="Theoretical Price"),
        field("accrued_interest", "number", label="Accrued Interest"),
        field("current_coupon", "number", label="Current Coupon (decimal rate)"),
        field("coupon_carry_30d_bp", "number", label="30D Coupon Carry (bp)"),
        field("amount_outstanding", "number", label="Amount Outstanding"),
        field("days_since_coupon", "number", label="Days Since Coupon"),
        field("coupons_remaining", "number", label="Coupons Remaining"),
        field("daily_change_pct", "number", label="Daily Price Change (%)"),
        field("weekly_change_pct", "number", label="Weekly Price Change (%)"),
        field("max_price_12m", "number", label="Maximum Price 12M"),
        field("min_price_12m", "number", label="Minimum Price 12M"),
        field("max_price_date", "datetime", label="Maximum Price Date"),
        field("min_price_date", "datetime", label="Minimum Price Date"),
        field("duration", "number", label="Duration"),
        field("macaulay_duration", "number", label="Macaulay Duration"),
        field("monetary_duration", "number", label="Monetary Duration"),
        field("convexity", "number", label="Convexity"),
        field("sensitivity", "number", label="Sensitivity"),
        field("value_at_risk", "number", label="Value at Risk"),
        field("standard_deviation", "number", label="Standard Deviation"),
        field("volatility", "number", label="Volatility"),
        field("volatility_secondary", "number", label="Secondary Volatility"),
        field("liquidity", "number", label="Liquidity"),
        field("marketability", "string", label="Marketability"),
        field("market_event", "string", label="Market Event"),
        field("suspension_status", "string", label="Suspension Status"),
        field("adjusted_face_value", "number", label="Adjusted Face Value"),
        field("hr_rating", "string", label="HR Rating"),
        field("fitch_rating", "string", label="Fitch Rating"),
        field("sp_rating", "string", label="S&P Rating"),
        field("moodys_rating", "string", label="Moody's Rating"),
        field("fitted_value", "number", label="Regression Fitted Value"),
        field("residual", "number", label="Regression Residual"),
        field("relative_signal", "string", label="Relative Signal"),
        field("previous_valuation_date", "datetime", label="Previous Valuation Date"),
        field("uh_date", "datetime", label="UH Date"),
        field("valuation_date", "datetime", label="Valuation Date"),
        field("provider", "string", label="Provider", nullable=False),
        field("portfolio_uids", "string", label="Portfolio UIDs"),
        field("portfolio_names", "string", label="Portfolios"),
        field("group_uids", "string", label="Group UIDs"),
        field("group_names", "string", label="Portfolio Groups"),
        field("portfolio_count", "integer", label="Portfolio Count"),
        field("group_count", "integer", label="Group Count"),
    ]


def _instrument_visuals() -> dict[str, dict[str, Any]]:
    visuals = {
        key: number(4)
        for key in (
            "reference_m_bond_yield",
            "coupon_rate",
            "placement_yield",
            "placement_spread",
            "yield_rate",
            "spread",
            "previous_yield_rate",
            "previous_spread",
            "spread_mean_1y",
            "spread_std_1y",
            "spread_z_score_1y",
            "bid_yield",
            "ask_yield",
            "bid_spread",
            "ask_spread",
            "posted_bid",
            "posted_ask",
            "clean_price",
            "dirty_price",
            "theoretical_price",
            "accrued_interest",
            "current_coupon",
            "daily_change_pct",
            "weekly_change_pct",
            "max_price_12m",
            "min_price_12m",
            "duration",
            "macaulay_duration",
            "monetary_duration",
            "convexity",
            "sensitivity",
            "value_at_risk",
            "standard_deviation",
            "volatility",
            "volatility_secondary",
            "liquidity",
            "fitted_value",
            "residual",
        )
    }
    for key in (
        "yield_vs_reference_bp",
        "yield_change_bp",
        "spread_change_bp",
        "yield_vs_placement_bp",
        "spread_vs_placement_bp",
        "coupon_carry_30d_bp",
    ):
        visuals[key] = number(2)
    for key in (
        "previous_valuation_date",
        "uh_date",
        "max_price_date",
        "min_price_date",
        "valuation_date",
    ):
        visuals[key] = datetime_visual()
    return visuals


__all__ = [
    "BondComparisonUniverseTooLarge",
    "bond_comparison",
    "bond_comparison_filters",
]
