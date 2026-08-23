"""Request model for the Daily Movers shell."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class DailyMoversRequest(BaseModel):
    """Controls for ranking changes across the latest two Valmer dates."""

    model_config = ConfigDict(extra="forbid")

    provider: Literal["valmer"] = "valmer"
    scope: Literal["market", "portfolio_universe"] = "market"
    group_uids: list[str] = Field(default_factory=list, max_length=50)
    portfolio_uids: list[str] = Field(default_factory=list, max_length=500)
    top_n: Literal[10, 15, 20, 50] = 10

    @model_validator(mode="after")
    def validate_scope(self) -> "DailyMoversRequest":
        if self.scope == "portfolio_universe" and not (self.group_uids or self.portfolio_uids):
            raise ValueError(
                "Portfolio-universe scope requires at least one portfolio group or portfolio."
            )
        return self


__all__ = ["DailyMoversRequest"]
