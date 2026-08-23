"""Contracts shared by all analytics API domains."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict


class ApiBaseModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


RuntimeStatus = Literal["not_started", "starting", "ready", "error"]
RuntimeWaitStage = Literal["none", "core", "pricing"]
RuntimeProgressStageKey = Literal["core", "pricing"]


class RuntimeProgressStage(ApiBaseModel):
    key: RuntimeProgressStageKey
    label: str
    status: RuntimeStatus
    detail: str
    model_count: int
    models: list[str]
    elapsed_seconds: float | None = None


class RuntimeStatusResponse(ApiBaseModel):
    status: RuntimeStatus
    core_status: RuntimeStatus
    message: str
    elapsed_seconds: float | None = None
    stages: list[RuntimeProgressStage]
