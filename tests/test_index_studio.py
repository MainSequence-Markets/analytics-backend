from __future__ import annotations

import asyncio
import os
import sys
import uuid

import pytest
from fastapi import FastAPI
from msm.analytics.indices import IndexFormulaDefinition
from msm.api import FormulaIndex, Index
from pydantic import ValidationError

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from api.app.contracts.index_studio import IndexStudioDraftRequest
from api.app.routers import index_studio as router_module
from api.app.routers.index_studio import router as index_studio_router
from api.app.services import index_studio as service

INDEX_UID = uuid.UUID("11111111-1111-1111-1111-111111111111")
TABLE_UID = uuid.UUID("22222222-2222-2222-2222-222222222222")
DEFINITION_UID = uuid.UUID("33333333-3333-3333-3333-333333333333")


def test_formula_validation_uses_core_formula_contract() -> None:
    response = service.index_studio_validate(_formula_request())

    assert response.status == "valid"
    assert response.definition_hash is not None and len(response.definition_hash) == 64
    assert response.canonical_formula == '(asset["M_5Y"].yield-asset["M_2Y"].yield)'
    assert response.definition is not None
    assert response.definition.alignment_policy == "exact"
    assert len(response.inputs) == 2


def test_formula_contract_rejects_a_reference_without_exact_binding() -> None:
    payload = _formula_request().model_dump()
    payload["inputs"] = payload["inputs"][:1]

    with pytest.raises(ValueError, match="references"):
        service.index_studio_validate(IndexStudioDraftRequest.model_validate(payload))


def test_custom_calculation_accepts_identity_only_and_rejects_formula_fields() -> None:
    request = IndexStudioDraftRequest.model_validate(
        {
            "identity": {
                "unique_identifier": "CUSTOM_RATE",
                "display_name": "Custom Rate",
                "index_type": "interest_rate",
                "calculation_method": "custom",
                "value_format": "percent",
            },
            "formula": None,
            "inputs": [],
        }
    )
    assert service.index_studio_validate(request).definition is None

    payload = request.model_dump()
    payload["formula"] = _formula_request().formula.model_dump()
    with pytest.raises(ValidationError, match="custom calculation"):
        IndexStudioDraftRequest.model_validate(payload)


def test_save_delegates_formula_authoring_to_public_formula_index_api(monkeypatch) -> None:
    request = _formula_request()
    index = _index()
    saved_definition = IndexFormulaDefinition(
        uid=DEFINITION_UID,
        index_uid=INDEX_UID,
        version=1,
        status="draft",
        **request.formula.model_dump(),
        definition_hash="a" * 64,
    )
    calls: list[dict] = []

    monkeypatch.setattr(service.Index, "get_by_unique_identifier", lambda _identifier: None)
    monkeypatch.setattr(
        service.FormulaIndex,
        "upsert",
        lambda **kwargs: (
            calls.append(kwargs)
            or FormulaIndex(
                index=index,
                definition=saved_definition,
                inputs=request.inputs,
            )
        ),
    )

    response = service.index_studio_save(request)

    assert response.index.unique_identifier == "MX_GOVT_2Y5Y"
    assert response.definition == saved_definition
    assert response.reused_existing_definition is False
    assert calls[0]["index_type"] == "interest_rate"
    assert calls[0]["inputs"] == request.inputs
    assert "provider" not in calls[0]


def test_index_studio_openapi_exposes_formula_sources_and_lifecycle_only() -> None:
    app = FastAPI()
    app.include_router(index_studio_router)
    paths = app.openapi()["paths"]

    assert (
        paths["/workspace/index-studio/formula-sources/catalog"]["get"]["operationId"]
        == "indexStudioFormulaSourceCatalog"
    )
    assert (
        paths["/workspace/index-studio/formula-sources/search"]["get"]["operationId"]
        == "indexStudioFormulaSourceSearch"
    )
    assert (
        paths["/workspace/index-studio/formulas/validate"]["post"]["operationId"]
        == "indexStudioValidateFormula"
    )
    assert (
        paths["/workspace/index-studio/formulas/save"]["post"]["operationId"]
        == "indexStudioSaveFormula"
    )
    assert "/workspace/index-studio/capabilities" not in paths
    assert "/workspace/index-studio/components/search" not in paths
    assert not any("methodologies" in path for path in paths)


def test_formula_source_search_runs_bounded_identity_operations_concurrently(monkeypatch) -> None:
    from msm.api import base as api_base
    from msm.models import AssetTable, IndexTable
    from msm.repositories import base as repository_base

    context = object()
    compiled_operations: list[object] = []
    executed_operations: list[object] = []
    rows = [
        {
            "uid": INDEX_UID,
            "identifier": "91_MBONO_310529",
            "label": "91_MBONO_310529",
            "kind": "asset",
            "type_code": "FIXED_RATE_BOND",
        }
    ]

    branch_tables = {AssetTable.__table__: "AssetTable", IndexTable.__table__: "IndexTable"}

    def compile_operation(statement, *, context, operation):
        compiled_operations.append(statement)
        assert operation == "select"
        (table,) = statement.get_final_froms()
        return branch_tables[table]

    def execute_operation(operation, *, context):
        executed_operations.append(operation)
        return operation

    monkeypatch.setattr(service, "_formula_source_context", lambda: context)
    monkeypatch.setattr(repository_base, "compile_markets_statement", compile_operation)
    monkeypatch.setattr(repository_base, "execute_markets_operation", execute_operation)
    monkeypatch.setattr(
        api_base,
        "operation_result_rows",
        lambda value: rows if value == "AssetTable" else [],
    )
    monkeypatch.setattr(service, "_FORMULA_SOURCE_CATALOG_CACHE", None)
    service._FORMULA_SOURCE_SEARCH_CACHE.clear()

    response = service.index_studio_formula_source_search(
        kind="all",
        query="MBONO",
        limit=20,
    )

    assert len(compiled_operations) == 2
    assert set(executed_operations) == {"AssetTable", "IndexTable"}
    assert "replace" in str(compiled_operations[0]).lower()
    assert response.results[0].identifier == "91_MBONO_310529"


def test_formula_source_search_compacts_common_identifier_separators() -> None:
    assert service._compact_search_text("M_BONOS") == "mbonos"
    assert service._compact_search_text("M BONO") == "mbono"


def test_formula_source_catalog_filters_mbono_to_canonical_m_bonos() -> None:
    rows = (
        {
            "uid": INDEX_UID,
            "identifier": "M_BONOS_310529",
            "label": "M_BONOS_310529",
            "kind": "asset",
            "type_code": "bond",
        },
        {
            "uid": TABLE_UID,
            "identifier": "TIIE_28",
            "label": "TIIE 28",
            "kind": "index",
            "type_code": "interest_rate",
        },
    )

    matches = service._filter_formula_source_catalog(
        rows,
        kind="all",
        query="MBONO",
        limit=20,
    )

    assert [row["identifier"] for row in matches] == ["M_BONOS_310529"]


def test_formula_source_route_does_not_wait_for_portfolio_runtime(monkeypatch) -> None:
    expected = service.IndexStudioFormulaSourceSearchResponse(results=())
    monkeypatch.setattr(
        router_module,
        "require_core_markets_runtime",
        lambda: (_ for _ in ()).throw(AssertionError("portfolio runtime must not be requested")),
    )
    monkeypatch.setattr(
        router_module,
        "index_studio_formula_source_search",
        lambda **_kwargs: expected,
    )

    response = asyncio.run(
        router_module.get_index_studio_formula_sources(
            query="MBONO",
            kind="all",
            limit=20,
        )
    )

    assert response == expected


def test_index_types_return_immediately_while_the_open_registry_refreshes(monkeypatch) -> None:
    refresh_calls = []
    monkeypatch.setattr(service, "_INDEX_TYPE_CACHE", None)
    monkeypatch.setattr(service, "_start_index_type_refresh", lambda: refresh_calls.append(True))

    fallback = service.index_studio_index_types()

    assert fallback.refreshing is True
    assert {item.index_type for item in fallback.results} == {"interest_rate", "portfolio"}
    assert refresh_calls == [True]

    registered = service.IndexStudioIndexTypesResponse(
        results=(
            service.IndexStudioIndexTypeResponse(
                index_type="project_custom",
                display_name="Project Custom",
            ),
        )
    )
    monkeypatch.setattr(service, "_INDEX_TYPE_CACHE", (service.monotonic(), registered))

    cached = service.index_studio_index_types()

    assert cached == registered
    assert cached.refreshing is False
    assert refresh_calls == [True]


def test_index_types_route_does_not_wait_for_portfolio_runtime(monkeypatch) -> None:
    expected = service.IndexStudioIndexTypesResponse(results=())
    monkeypatch.setattr(
        router_module,
        "require_core_markets_runtime",
        lambda: (_ for _ in ()).throw(AssertionError("portfolio runtime must not be requested")),
    )
    monkeypatch.setattr(router_module, "index_studio_index_types", lambda: expected)

    response = asyncio.run(router_module.get_index_studio_index_types())

    assert response == expected


def _formula_request() -> IndexStudioDraftRequest:
    return IndexStudioDraftRequest.model_validate(
        {
            "identity": {
                "unique_identifier": "MX_GOVT_2Y5Y",
                "display_name": "Mexico government 2Y–5Y spread",
                "index_type": "interest_rate",
                "calculation_method": "formula",
                "value_format": "percent",
                "value_suffix": "bp",
            },
            "formula": {
                "valid_from": "2026-07-20T00:00:00Z",
                "formula": 'asset["M_5Y"].yield - asset["M_2Y"].yield',
                "alignment_policy": "exact",
                "missing_data_policy": "drop",
            },
            "inputs": [
                {
                    "source_reference": {"type": "asset", "identifier": "M_2Y"},
                    "meta_table_uid": str(TABLE_UID),
                    "observable": "yield",
                },
                {
                    "source_reference": {"type": "asset", "identifier": "M_5Y"},
                    "meta_table_uid": str(TABLE_UID),
                    "observable": "yield",
                },
            ],
        }
    )


def _index() -> Index:
    return Index(
        uid=INDEX_UID,
        unique_identifier="MX_GOVT_2Y5Y",
        index_type="interest_rate",
        display_name="Mexico government 2Y–5Y spread",
        calculation_method="formula",
        value_format="percent",
        value_suffix="bp",
    )
