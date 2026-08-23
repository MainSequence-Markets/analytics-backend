"""Typed contracts for reverse portfolio-holdings lookup."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class PortfolioHoldersRequest(BaseModel):
    """Canonical assets whose current portfolio holders should be resolved."""

    model_config = ConfigDict(extra="forbid")

    asset_uids: list[uuid.UUID] = Field(
        min_length=1,
        max_length=2000,
        description=(
            "Canonical AssetTable UIDs from the filtered application result. "
            "Duplicates are removed while preserving request order."
        ),
    )

    @field_validator("asset_uids")
    @classmethod
    def unique_asset_uids(cls, values: list[uuid.UUID]) -> list[uuid.UUID]:
        return list(dict.fromkeys(values))


class PortfolioHolderGroup(BaseModel):
    """Optional group classification attached to one holding portfolio."""

    model_config = ConfigDict(extra="forbid")

    group_uid: uuid.UUID
    display_name: str


class PortfolioHolder(BaseModel):
    """One portfolio's latest non-zero position in one canonical asset."""

    model_config = ConfigDict(extra="forbid")

    asset_uid: uuid.UUID
    asset_identifier: str
    portfolio_uid: uuid.UUID
    portfolio_identifier: str
    weight: float
    side: Literal["long", "short"]
    weights_at: dt.datetime
    groups: list[PortfolioHolderGroup] = Field(default_factory=list)


class PortfolioHoldersResponse(BaseModel):
    """Bounded current holders for the requested canonical assets."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ready"] = "ready"
    requested_asset_count: int
    matched_asset_count: int
    portfolio_count: int
    holdings: list[PortfolioHolder]


__all__ = [
    "PortfolioHolder",
    "PortfolioHolderGroup",
    "PortfolioHoldersRequest",
    "PortfolioHoldersResponse",
]
