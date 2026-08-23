"""Request and response contracts for Portfolio Analytics."""

from __future__ import annotations

import datetime as dt
from typing import Any, Literal

from pydantic import Field, model_validator

from api.app.contracts.common import (
    ApiBaseModel,
)
from api.app.contracts.common import (
    RuntimeStatusResponse as RuntimeStatusResponse,
)
from api.app.contracts.common import (
    RuntimeWaitStage as RuntimeWaitStage,
)

MatchMode = Literal["contains", "delimited", "prefix", "regex"]
CorrelationMode = Literal["returns", "prices", "corr"]
CorrelationShape = Literal["long", "matrix"]
PortfolioSnapshotSection = Literal[
    "overview",
    "holdings",
    "performance",
    "exposures",
    "token_exposures",
    "maturity_exposures",
    "relative",
    "diagnostics",
]
CurveResolutionState = Literal["ready", "partial", "blocked", "not_required"]
CurveScenarioSection = Literal[
    "source_frame",
    "valuation_inputs",
    "curve_requirements",
    "curve_universe",
    "base_curve_nodes",
    "bumped_curve_nodes",
    "par_curve_points",
    "effective_curve_dates",
    "price_breakdown",
    "scenario_price_breakdown",
    "analytics_lines",
    "analytics_totals",
    "cashflows",
    "line_impacts",
    "portfolio_impacts",
    "carry_impacts",
    "pricing_errors",
]


class PortfolioGroupSearchRequest(ApiBaseModel):
    query: str = Field(
        default="",
        max_length=255,
        description="Case-insensitive text matched against group name, identifier, and description.",
    )
    limit: int = Field(
        default=50,
        ge=1,
        le=500,
        description="Maximum number of matching portfolio groups to return.",
    )


class PortfolioSelectionRequest(ApiBaseModel):
    group_uids: list[str] = Field(default_factory=list)
    portfolio_uids: list[str] | None = None
    value_start: dt.date | None = None
    value_end: dt.date | None = None
    value_row_limit: int = Field(default=5000, ge=1, le=100_000)
    include_asset_detail: bool = True

    def selection_kwargs(self) -> dict:
        return {
            "group_uids": self.group_uids,
            "portfolio_uids": self.portfolio_uids,
            "value_start": self.value_start,
            "value_end": self.value_end,
            "value_row_limit": self.value_row_limit,
        }


class TokenExposureRequest(PortfolioSelectionRequest):
    tokens: list[str] = Field(default_factory=list, max_length=100)
    match_mode: MatchMode = "contains"
    case_insensitive: bool = True
    include_others: bool = True


class MaturityBucketsRequest(PortfolioSelectionRequest):
    bucket_days: list[int] = Field(default_factory=lambda: [365, 730, 1825, 3650, 7300])
    valuation_date: dt.date | None = None


class RollingLeadersRequest(PortfolioSelectionRequest):
    windows: list[int] = Field(default_factory=lambda: [21, 63, 126])
    top_n: int = Field(default=3, ge=1, le=25)


class CorrelationRequest(PortfolioSelectionRequest):
    mode: CorrelationMode = "returns"
    min_periods: int = Field(default=20, ge=2, le=1000)
    shape: CorrelationShape = "long"


class MarketDataSetListRequest(ApiBaseModel):
    include_inactive: bool = False


class CurveSearchRequest(ApiBaseModel):
    query: str = Field(default="", max_length=255)
    limit: int = Field(default=25, ge=1, le=100)


class PortfolioSnapshotRequest(PortfolioSelectionRequest):
    sections: list[PortfolioSnapshotSection] | None = Field(
        default=None,
        description=("Optional view sections to calculate. Omit for the complete legacy payload."),
    )
    tokens: list[str] = Field(default_factory=list, max_length=100)
    match_mode: MatchMode = "contains"
    case_insensitive: bool = True
    include_others: bool = True
    bucket_days: list[int] = Field(default_factory=lambda: [365, 730, 1825, 3650, 7300])
    valuation_date: dt.date | None = None
    windows: list[int] = Field(default_factory=lambda: [21, 63, 126])
    top_n: int = Field(default=3, ge=1, le=25)
    correlation_mode: CorrelationMode = "prices"
    correlation_min_periods: int = Field(default=20, ge=2, le=1000)
    correlation_shape: CorrelationShape = "long"


class CurveBumpRequest(ApiBaseModel):
    parallel_bp: float = 0.0
    keyrate_bp: dict[str, float] = Field(default_factory=dict)


class CurveScenarioRequest(PortfolioSelectionRequest):
    portfolio_notional: float | dict[str, float] = Field(default=1_000_000.0)
    valuation_date: dt.date
    market_data_set: str | None = "default"
    scenario_name: str | None = None
    curve_bumps: dict[str, CurveBumpRequest] = Field(
        default_factory=dict,
        description="Per-curve bumps keyed by Curve.unique_identifier.",
    )
    curve_overrides: dict[str, str] = Field(default_factory=dict)
    additional_curve_identifiers: list[str] = Field(
        default_factory=list,
        max_length=25,
        description=(
            "Supplemental Curve.unique_identifier values to include in the displayed "
            "curve universe even when no selected portfolio line references them."
        ),
    )
    include_curve_nodes: bool = True
    include_par_curve: bool = True
    use_latest_curve_observation: bool = Field(
        default=True,
        description=(
            "Use the latest available discount-curve observation by default instead of "
            "requiring an observation on valuation_date. Set false for an exact-date lookup."
        ),
    )
    carry_days: int = Field(default=365, ge=0, le=3660)
    curve_uid: str | None = Field(
        default=None,
        description="Deprecated manual single-curve override kept for compatibility.",
    )
    parallel_bp: float = Field(
        default=0.0,
        description="Deprecated. Curve bumps must be supplied in curve_bumps.",
    )
    key_rate_bp: dict[int, float] = Field(
        default_factory=dict,
        description="Deprecated. Curve bumps must be supplied in curve_bumps.",
    )
    sections: list[CurveScenarioSection] | None = Field(
        default=None,
        description=(
            "Optional response frames for /curve-scenario/prepare. Omit for the "
            "default curve-only prepare payload. Include valuation_inputs only when "
            "dirty quote-backed valuation rows are needed."
        ),
    )

    @model_validator(mode="after")
    def reject_legacy_default_bumps(self) -> "CurveScenarioRequest":
        if float(self.parallel_bp or 0.0) != 0.0 or self.key_rate_bp:
            raise ValueError(
                "Curve scenario bumps are curve-by-curve only. Use curve_bumps keyed by "
                "Curve.unique_identifier; top-level parallel_bp/key_rate_bp are not supported."
            )
        return self

    def curve_kwargs(self) -> dict:
        curve_bumps: dict[str, dict[str, Any]] = {
            str(key): value.model_dump() for key, value in self.curve_bumps.items()
        }
        return {
            "group_uids": self.group_uids,
            "portfolio_uids": self.portfolio_uids,
            "portfolio_notional": self.portfolio_notional,
            "valuation_date": self.valuation_date,
            "market_data_set": self.market_data_set,
            "scenario_name": self.scenario_name,
            "curve_bumps": curve_bumps,
            "curve_overrides": self.curve_overrides,
            "additional_curve_identifiers": list(
                dict.fromkeys(
                    identifier.strip()
                    for identifier in self.additional_curve_identifiers
                    if identifier.strip()
                )
            ),
            "include_curve_nodes": self.include_curve_nodes,
            "include_par_curve": self.include_par_curve,
            "use_latest_curve_observation": self.use_latest_curve_observation,
            "carry_days": self.carry_days,
            "curve_uid": self.curve_uid,
        }


class PortfolioSnapshotResponse(ApiBaseModel):
    status: Literal["ready", "error"]
    frames: dict[str, dict[str, Any]] = Field(default_factory=dict)


class CurveResolutionSummary(ApiBaseModel):
    """Truthful domain state for portfolio-to-curve resolution.

    The HTTP/composite response can be valid even when the selected portfolio cannot
    be converted into a priceable curve universe.  Clients must use this summary
    instead of interpreting an empty ``curve_universe`` frame as proof that curves do
    not exist in the registry.
    """

    state: CurveResolutionState
    source_position_count: int = Field(default=0, ge=0)
    requirement_count: int = Field(default=0, ge=0)
    resolved_curve_count: int = Field(default=0, ge=0)
    unresolved_requirement_count: int = Field(default=0, ge=0)
    error_count: int = Field(default=0, ge=0)
    warning_count: int = Field(default=0, ge=0)
    message: str


class PortfolioCurveScenarioRunResponse(ApiBaseModel):
    status: Literal["ready", "error"]
    request_hash: str | None = None
    total_base_price: float | None = None
    total_scenario_price: float | None = None
    resolution: CurveResolutionSummary | None = None
    frames: dict[str, dict[str, Any]] = Field(default_factory=dict)
