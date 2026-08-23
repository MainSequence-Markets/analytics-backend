"""Request and response contracts for Single Security analytics."""

from __future__ import annotations

import datetime as dt
from typing import Any, Literal

from pydantic import Field

from api.app.contracts.common import ApiBaseModel


class SingleSecurityValuationRequest(ApiBaseModel):
    asset_identifier: str = Field(min_length=1, max_length=255)
    target_notional: float = Field(default=1_000_000.0, gt=0)
    valuation_date: dt.date
    market_data_set: str = Field(default="default", min_length=1, max_length=255)


class SingleSecurityCurveScenarioRequest(SingleSecurityValuationRequest):
    parallel_bp: float = Field(default=50.0, ge=-10_000.0, le=10_000.0)


class SingleSecurityAnalysisResponse(ApiBaseModel):
    status: Literal["ready", "error"]
    total_base_price: float | None = None
    dirty_price_units_preview: float | None = None
    asset_detail: dict[str, Any] = Field(default_factory=dict)
    pricing_detail: dict[str, Any] = Field(default_factory=dict)
    frames: dict[str, dict[str, Any]] = Field(default_factory=dict)
