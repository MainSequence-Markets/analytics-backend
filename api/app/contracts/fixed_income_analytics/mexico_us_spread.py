"""Typed API contracts for the Mexico-US Spread shell."""

from __future__ import annotations

import datetime as dt
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from api.app.contracts.tabular_frame import TabularFrameResponse

MexicoUSSpreadWindow = Literal["1y", "3y", "5y"]
BenchmarkTenor = Literal["2Y", "5Y", "10Y", "30Y"]


class MexicoUSSpreadRequest(BaseModel):
    """Valmer date, history window, and optional explicit M-Bond choices."""

    model_config = ConfigDict(extra="forbid")

    provider: Literal["valmer"] = "valmer"
    valuation_date: dt.date | None = None
    window: MexicoUSSpreadWindow = "1y"
    benchmark_overrides: dict[BenchmarkTenor, str] = Field(default_factory=dict)

    @field_validator("benchmark_overrides", mode="before")
    @classmethod
    def normalize_benchmark_overrides(cls, value: object) -> dict[str, str]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("benchmark_overrides must be an object keyed by tenor.")
        return {
            str(key).upper(): str(identifier).strip()
            for key, identifier in value.items()
            if str(identifier).strip()
        }


class MexicoUSSpreadResponse(BaseModel):
    """Canonical cross-market spread, policy, signal, and provenance frames."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ready"] = "ready"
    provider: Literal["valmer"] = "valmer"
    valuation_date: dt.date
    window: MexicoUSSpreadWindow
    benchmarks: TabularFrameResponse
    yield_history: TabularFrameResponse
    spread_history: TabularFrameResponse
    policy_history: TabularFrameResponse
    statistics: TabularFrameResponse
    source_status: TabularFrameResponse


__all__ = [
    "MexicoUSSpreadRequest",
    "MexicoUSSpreadResponse",
    "MexicoUSSpreadWindow",
]
