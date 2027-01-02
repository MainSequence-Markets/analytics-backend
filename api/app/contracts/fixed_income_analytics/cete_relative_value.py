"""Typed API contracts for the CETE Relative Value shell."""

from __future__ import annotations

import datetime as dt
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from api.app.contracts.tabular_frame import TabularFrameResponse


class CeteRelativeValueRequest(BaseModel):
    """Valmer snapshot and pricing market-data set for the current CETE cross-section."""

    model_config = ConfigDict(extra="forbid")

    provider: Literal["valmer"] = "valmer"
    valuation_date: dt.date | None = None
    market_data_set: str = Field(default="default", min_length=1, max_length=64)


class CeteRelativeValueResponse(BaseModel):
    """Canonical construction-curve, CETE residual, summary, and provenance frames."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ready"] = "ready"
    provider: Literal["valmer"] = "valmer"
    valuation_date: dt.date
    curve_effective_date: dt.date
    curve_identifier: str
    curve_nodes: TabularFrameResponse
    cete_relative_value: TabularFrameResponse
    summary: TabularFrameResponse
    source_status: TabularFrameResponse


__all__ = ["CeteRelativeValueRequest", "CeteRelativeValueResponse"]
