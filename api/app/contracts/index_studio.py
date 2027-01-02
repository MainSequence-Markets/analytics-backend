"""Typed contracts for the project-owned Index Studio surface."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, Literal

from msm.analytics.indices import IndexFormulaDefinition, IndexFormulaInput
from msm.api import Index
from msm.services.indices import IndexFormulaDetail, IndexFormulaSummary
from pydantic import BaseModel, ConfigDict, Field, model_validator

from api.app.contracts.tabular_frame import TabularFrameResponse


class IndexStudioModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class IndexStudioIndexTypeResponse(IndexStudioModel):
    index_type: str
    display_name: str | None = None
    description: str | None = None


class IndexStudioIndexTypesResponse(IndexStudioModel):
    results: tuple[IndexStudioIndexTypeResponse, ...]
    refreshing: bool = False


class IndexStudioCatalogResponse(IndexStudioModel):
    count: int
    limit: int
    offset: int
    results: tuple[Index, ...]


class IndexStudioIndexDetailResponse(IndexStudioModel):
    index: Index
    formulas: tuple[IndexFormulaSummary, ...]
    active_formula: IndexFormulaDetail | None = None


class IndexStudioFormulaSourceOption(IndexStudioModel):
    uid: uuid.UUID
    identifier: str
    label: str
    kind: Literal["asset", "index"]
    type_code: str | None = None


class IndexStudioFormulaSourceSearchResponse(IndexStudioModel):
    results: tuple[IndexStudioFormulaSourceOption, ...]


class IndexStudioObservableOption(IndexStudioModel):
    meta_table_uid: uuid.UUID
    table_identifier: str
    table_label: str
    observable: str
    data_type: str
    reference_expression: str


class IndexStudioObservablesResponse(IndexStudioModel):
    source: IndexStudioFormulaSourceOption
    results: tuple[IndexStudioObservableOption, ...]


class IndexStudioIdentityDraft(IndexStudioModel):
    unique_identifier: str = Field(min_length=1, max_length=255)
    display_name: str = Field(min_length=1, max_length=255)
    index_type: str = Field(min_length=1, max_length=64)
    calculation_method: Literal["formula", "custom"]
    value_format: Literal["decimal", "percent"]
    value_suffix: str | None = Field(default=None, max_length=32)
    description: str | None = None
    metadata_json: dict[str, Any] | None = None


class IndexStudioFormulaDraft(IndexStudioModel):
    valid_from: dt.datetime
    valid_to: dt.datetime | None = None
    formula: str = Field(min_length=1)
    alignment_policy: Literal["exact", "asof"] = "exact"
    alignment_parameters_json: dict[str, Any] | None = None
    missing_data_policy: Literal["drop", "fail"] = "drop"
    metadata_json: dict[str, Any] | None = None


class IndexStudioDraftRequest(IndexStudioModel):
    identity: IndexStudioIdentityDraft
    formula: IndexStudioFormulaDraft | None = None
    inputs: tuple[IndexFormulaInput, ...] = ()

    @model_validator(mode="after")
    def validate_method_contract(self) -> IndexStudioDraftRequest:
        if self.identity.calculation_method == "formula" and self.formula is None:
            raise ValueError("formula calculation requires a formula definition")
        if self.identity.calculation_method == "custom" and (
            self.formula is not None or self.inputs
        ):
            raise ValueError("custom calculation does not accept formula fields or inputs")
        return self


class IndexStudioValidationResponse(IndexStudioModel):
    status: Literal["valid"] = "valid"
    canonical_formula: str | None = None
    definition_hash: str | None = None
    definition: IndexFormulaDefinition | None = None
    inputs: tuple[IndexFormulaInput, ...] = ()


class IndexStudioSaveResponse(IndexStudioModel):
    status: Literal["saved"] = "saved"
    index: Index
    definition: IndexFormulaDefinition | None = None
    inputs: tuple[IndexFormulaInput, ...] = ()
    reused_existing_definition: bool = False


class IndexStudioLifecycleRequest(IndexStudioModel):
    valid_to: dt.datetime | None = None


class IndexStudioLifecycleResponse(IndexStudioModel):
    status: Literal["active", "retired"]
    index: Index
    definition: IndexFormulaDefinition


class IndexStudioPreviewRequest(IndexStudioModel):
    start: dt.datetime
    end: dt.datetime


class IndexStudioPreviewResponse(IndexStudioModel):
    status: Literal["ready"] = "ready"
    index_identifier: str
    definition_uid: uuid.UUID
    values: TabularFrameResponse


__all__ = [name for name in globals() if name.startswith("IndexStudio")]
