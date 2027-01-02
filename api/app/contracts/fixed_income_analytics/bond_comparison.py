"""Typed API contracts for Fixed Income Analytics bond comparison."""

from __future__ import annotations

import datetime as dt
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from api.app.contracts.tabular_frame import TabularFrameResponse

BondComparisonAxis = Literal["yield", "spread"]
BondComparisonScope = Literal["market", "portfolio_universe"]


class BondComparisonFiltersResponse(BaseModel):
    """Available Valmer dimensions for the universe comparator."""

    model_config = ConfigDict(extra="forbid")

    providers: list[Literal["valmer"]] = Field(default_factory=lambda: ["valmer"])
    valuation_dates: list[dt.date]
    selected_valuation_date: dt.date
    security_types: list[str]
    issuers: list[str]
    currencies: list[str]
    sectors: list[str]
    ratings: list[str]
    rate_types: list[Literal["Fixed", "Floating"]] = Field(
        default_factory=lambda: ["Fixed", "Floating"]
    )
    reset_types: list[str]
    min_days: int
    max_days: int
    instrument_count: int
    unavailable_filters: list[str] = Field(
        default_factory=lambda: ["PiP", "Proprietary group", "ESG", "Client flow"]
    )


class BondComparisonRequest(BaseModel):
    """Valmer universe filters and analytical axis."""

    model_config = ConfigDict(extra="forbid")

    provider: Literal["valmer"] = "valmer"
    scope: BondComparisonScope = "market"
    group_uids: list[str] = Field(default_factory=list, max_length=50)
    portfolio_uids: list[str] = Field(default_factory=list, max_length=500)
    valuation_date: dt.date | None = None
    security_types: list[str] = Field(default_factory=list, max_length=40)
    issuers: list[str] = Field(default_factory=list, max_length=100)
    currencies: list[str] = Field(default_factory=list, max_length=30)
    sectors: list[str] = Field(default_factory=list, max_length=100)
    ratings: list[str] = Field(default_factory=list, max_length=100)
    rate_types: list[Literal["Fixed", "Floating"]] = Field(default_factory=list, max_length=2)
    reset_types: list[str] = Field(default_factory=list, max_length=100)
    min_days: int = Field(default=1, ge=0, le=36500)
    max_days: int = Field(default=12000, ge=1, le=36500)
    axis: BondComparisonAxis = "yield"

    @field_validator(
        "security_types",
        "issuers",
        "currencies",
        "sectors",
        "ratings",
        "rate_types",
        "reset_types",
        "group_uids",
        "portfolio_uids",
        mode="before",
    )
    @classmethod
    def normalize_options(cls, value: object) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("Comparison filters must be arrays.")
        normalized: list[str] = []
        for item in value:
            text = str(item).strip()
            if text and text not in normalized:
                normalized.append(text)
        return normalized

    @model_validator(mode="after")
    def validate_bounded_universe(self) -> Self:
        if self.min_days > self.max_days:
            raise ValueError("min_days must not exceed max_days.")
        categorical_filters = (
            self.security_types,
            self.issuers,
            self.currencies,
            self.sectors,
            self.ratings,
            self.rate_types,
            self.reset_types,
        )
        has_portfolio_scope = self.scope == "portfolio_universe" and bool(
            self.group_uids or self.portfolio_uids
        )
        if self.scope == "portfolio_universe" and not has_portfolio_scope:
            raise ValueError(
                "Portfolio-universe scope requires at least one portfolio group or portfolio."
            )
        if not any(categorical_filters) and not has_portfolio_scope:
            raise ValueError("Select at least one universe filter before running Bond Comparison.")
        return self


class BondComparisonResponse(BaseModel):
    """Canonical frames for the filtered universe, scatter, and regression."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ready"] = "ready"
    provider: Literal["valmer"] = "valmer"
    valuation_date: dt.date
    axis: BondComparisonAxis
    instruments: TabularFrameResponse
    scatter: TabularFrameResponse
    regression: TabularFrameResponse
    source_status: TabularFrameResponse


__all__ = [
    "BondComparisonAxis",
    "BondComparisonFiltersResponse",
    "BondComparisonRequest",
    "BondComparisonResponse",
    "BondComparisonScope",
]
