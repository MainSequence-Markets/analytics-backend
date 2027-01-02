"""Typed API contracts for Fixed Income Analytics bond views."""

from __future__ import annotations

import datetime as dt
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from api.app.contracts.tabular_frame import TabularFrameResponse

BondSortField = Literal[
    "instrument",
    "issuer",
    "series",
    "name",
    "rating",
    "spread",
    "yield_rate",
    "clean_price",
    "dirty_price",
    "duration",
    "maturity_date",
    "liquidity",
]


class BondFiltersResponse(BaseModel):
    """Cascading values available for a Valmer valuation snapshot."""

    model_config = ConfigDict(extra="forbid")

    providers: list[Literal["valmer"]] = Field(default_factory=lambda: ["valmer"])
    valuation_dates: list[dt.date]
    selected_valuation_date: dt.date
    security_types: list[str]
    issuers: list[str]
    series: list[str]
    instrument_count: int


class BondSearchRequest(BaseModel):
    """Server-side bond filters, ordering, and pagination."""

    model_config = ConfigDict(extra="forbid")

    provider: Literal["valmer"] = "valmer"
    valuation_date: dt.date | None = None
    security_type: str | None = Field(default="M", max_length=64)
    issuer: str | None = Field(default=None, max_length=128)
    series: str | None = Field(default=None, max_length=128)
    query: str = Field(default="", max_length=120)
    page: int = Field(default=1, ge=1)
    page_size: Literal[25, 50, 100] = 25
    sort_by: BondSortField = "instrument"
    sort_direction: Literal["asc", "desc"] = "asc"


class BondHistoryRequest(BaseModel):
    """History controls for one Valmer bond observation series."""

    model_config = ConfigDict(extra="forbid")

    provider: Literal["valmer"] = "valmer"
    asset_identifier: str = Field(min_length=1, max_length=255)
    valuation_date: dt.date | None = None
    metric: Literal["yield", "spread"] = "yield"
    period: Literal["1m", "3m", "6m", "1y", "all"] = "1y"


class BondHistoryInstrument(BaseModel):
    """Identity shown with the selected history."""

    asset_identifier: str
    security_type: str | None = None
    issuer: str | None = None
    series: str | None = None
    name: str | None = None


class BondHistoryResponse(BaseModel):
    """Canonical series/statistics frames for one bond history request."""

    status: Literal["ready"] = "ready"
    instrument: BondHistoryInstrument
    metric: Literal["yield", "spread"]
    period: Literal["1m", "3m", "6m", "1y", "all"]
    series: TabularFrameResponse
    statistics: TabularFrameResponse
    source_status: TabularFrameResponse


__all__ = [
    "BondFiltersResponse",
    "BondHistoryRequest",
    "BondHistoryResponse",
    "BondSearchRequest",
    "BondSortField",
]
