"""Typed API contracts for TIIE vs M-Bond Relative Value."""

from __future__ import annotations

import datetime as dt
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from api.app.contracts.tabular_frame import TabularFrameResponse


class TiieMBondRelativeValueRequest(BaseModel):
    """Valmer snapshot and pricing market-data set for the current cross-section."""

    model_config = ConfigDict(extra="forbid")

    provider: Literal["valmer"] = "valmer"
    valuation_date: dt.date | None = None
    market_data_set: str = Field(default="default", min_length=1, max_length=64)


class TiieMBondRelativeValueResponse(BaseModel):
    """Canonical TIIE nodes, M-Bond spreads, summary, and provenance frames."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ready"] = "ready"
    provider: Literal["valmer"] = "valmer"
    valuation_date: dt.date
    curve_effective_date: dt.date
    curve_identifier: str
    curve_nodes: TabularFrameResponse
    relative_value: TabularFrameResponse
    summary: TabularFrameResponse
    source_status: TabularFrameResponse


__all__ = ["TiieMBondRelativeValueRequest", "TiieMBondRelativeValueResponse"]
