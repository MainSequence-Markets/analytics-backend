from __future__ import annotations

import asyncio
import datetime as dt
import os
import sys
import uuid
from types import SimpleNamespace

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


def test_formula_source_search_runs_bounded_row_filters_and_ranks_them(monkeypatch) -> None:
    asset_calls: list[dict] = []
    index_calls: list[dict] = []
    assets = [
        SimpleNamespace(uid=uuid.uuid4(), unique_identifier="91_MBONO_310529", asset_type="bond"),
        SimpleNamespace(uid=uuid.uuid4(), unique_identifier="MBONO", asset_type="bond"),
    ]
    index = _index()

    def fake_asset_filter(**kwargs):
        asset_calls.append(kwargs)
        return assets

    def fake_index_filter(**kwargs):
        index_calls.append(kwargs)
        return [index] if kwargs.get("display_name_contains") else []

    monkeypatch.setattr(service.Asset, "filter", fake_asset_filter)
    monkeypatch.setattr(service.Index, "filter", fake_index_filter)
    monkeypatch.setattr(service, "_FORMULA_SOURCE_CATALOG_CACHE", None)
    service._FORMULA_SOURCE_SEARCH_CACHE.clear()

    response = service.index_studio_formula_source_search(kind="all", query="MBONO", limit=20)

    # One Markets row filter per searched column, each bounded; no catalog query.
    assert asset_calls == [
        {"unique_identifier_contains": "MBONO", "limit": 100, "order_by": "unique_identifier"}
    ]
    assert [
        next(key for key in call if key.endswith("_contains")) for call in index_calls
    ] == ["unique_identifier_contains", "display_name_contains", "description_contains"]
    assert [row.identifier for row in response.results] == [
        "MBONO",
        "91_MBONO_310529",
        "MX_GOVT_2Y5Y",
    ]
    assert response.results[2].kind == "index"


def test_formula_source_catalog_reads_indexes_then_assets_in_pages(monkeypatch) -> None:
    calls: list[tuple[str, dict]] = []
    assets = [
        SimpleNamespace(uid=uuid.uuid4(), unique_identifier=f"ASSET_{n:04d}", asset_type="bond")
        for n in range(3)
    ]

    def page(rows, name):
        def fetch(**kwargs):
            calls.append((name, kwargs))
            return rows[kwargs["offset"] : kwargs["offset"] + kwargs["limit"]]

        return fetch

    monkeypatch.setattr(service.Index, "filter", page([_index()], "index"))
    monkeypatch.setattr(service.Asset, "filter", page(assets, "asset"))
    monkeypatch.setattr(service, "_FORMULA_SOURCE_CATALOG_CACHE", None)

    response = service.index_studio_formula_source_catalog()

    assert [call[0] for call in calls] == ["index", "asset"]
    assert calls[0][1] == {"limit": 500, "offset": 0, "order_by": "unique_identifier"}
    assert [row.kind for row in response.results] == ["asset", "asset", "asset", "index"]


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


def test_index_studio_routes_never_wait_for_the_markets_runtime() -> None:
    import inspect

    # Every Index Studio read and write goes through the Markets API.
    assert "require_core_markets_runtime" not in vars(router_module)
    assert "require_markets_runtime" not in vars(router_module)
    assert "runtime" not in inspect.getsource(router_module._call_service)


def test_formula_source_route_calls_the_search_service(monkeypatch) -> None:
    expected = service.IndexStudioFormulaSourceSearchResponse(results=())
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


def test_index_types_route_returns_the_service_response(monkeypatch) -> None:
    expected = service.IndexStudioIndexTypesResponse(results=())
    monkeypatch.setattr(router_module, "index_studio_index_types", lambda: expected)

    response = asyncio.run(router_module.get_index_studio_index_types())

    assert response == expected


def test_registered_index_types_are_read_with_index_type_filter(monkeypatch) -> None:
    calls: list[dict] = []

    def fake_filter(**kwargs):
        calls.append(kwargs)
        return [
            SimpleNamespace(
                index_type="interest_rate",
                display_name="Interest Rate",
                description=None,
            )
        ]

    monkeypatch.setattr(service.IndexType, "filter", fake_filter)

    response = service._load_registered_index_types()

    assert calls == [{"limit": 500, "offset": 0, "order_by": ["display_name", "index_type"]}]
    assert [item.index_type for item in response.results] == ["interest_rate"]


class _FakeMarketsClient:
    def __init__(self, responses: dict[str, object]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str, object]] = []

    def request(self, method, path, *, json=None, params=None):
        self.calls.append((method, path, json))
        action = path.rstrip("/").rsplit("/", 1)[-1]
        response = self.responses[action]
        if isinstance(response, Exception):
            raise response
        return response


def _formula_detail(status: str) -> dict:
    return {
        "uid": str(DEFINITION_UID),
        "index_uid": str(INDEX_UID),
        "version": 1,
        "status": status,
        "valid_from": "2026-07-20T00:00:00Z",
        "valid_to": None,
        "formula": 'asset["M_5Y"].yield - asset["M_2Y"].yield',
        "alignment_policy": "exact",
        "missing_data_policy": "drop",
        "definition_hash": "a" * 64,
        "input_count": 2,
        "alignment_parameters_json": None,
        "metadata_json": None,
        "inputs": [],
    }


def test_activate_and_retire_use_the_markets_formula_lifecycle_routes(monkeypatch) -> None:
    client = _FakeMarketsClient(
        {"activate": _formula_detail("active"), "retire": _formula_detail("retired")}
    )
    monkeypatch.setattr(service, "markets_client", lambda: client)
    monkeypatch.setattr(service.Index, "get_by_unique_identifier", lambda _identifier: _index())
    valid_to = dt.datetime(2026, 9, 1, tzinfo=dt.UTC)

    activated = service.index_studio_activate("MX_GOVT_2Y5Y", DEFINITION_UID)
    retired = service.index_studio_retire("MX_GOVT_2Y5Y", DEFINITION_UID, valid_to=valid_to)

    base = f"/api/v1/index/{INDEX_UID}/formulas/{DEFINITION_UID}"
    assert client.calls == [
        ("POST", f"{base}/activate/", None),
        ("POST", f"{base}/retire/", {"valid_to": valid_to.isoformat()}),
    ]
    assert (activated.status, activated.definition.status) == ("active", "active")
    assert (retired.status, retired.definition.status) == ("retired", "retired")
    assert activated.index.uid == INDEX_UID and activated.definition.uid == DEFINITION_UID


def test_lifecycle_of_a_formula_of_another_index_is_not_found(monkeypatch) -> None:
    client = _FakeMarketsClient({"activate": LookupError("Index formula was not found.")})
    monkeypatch.setattr(service, "markets_client", lambda: client)
    monkeypatch.setattr(service.Index, "get_by_unique_identifier", lambda _identifier: _index())

    with pytest.raises(LookupError, match="was not found for 'MX_GOVT_2Y5Y'"):
        service.index_studio_activate("MX_GOVT_2Y5Y", DEFINITION_UID)


def test_preview_returns_the_markets_epoch_millisecond_frame_with_iso_times(monkeypatch) -> None:
    time_ms = 1_784_505_600_000  # 2026-07-20T00:00:00Z
    client = _FakeMarketsClient(
        {
            "preview": {
                "columns": [
                    "time_index",
                    "index_identifier",
                    "value",
                    "definition_uid",
                    "observation_status",
                    "source_as_of",
                    "metadata_json",
                ],
                "rows": [
                    {
                        "time_index": time_ms,
                        "index_identifier": "MX_GOVT_2Y5Y",
                        "value": 1.25,
                        "definition_uid": str(DEFINITION_UID),
                        "observation_status": "ready",
                        "source_as_of": time_ms,
                    }
                ],
            }
        }
    )
    monkeypatch.setattr(service, "markets_client", lambda: client)
    monkeypatch.setattr(service.Index, "get_by_unique_identifier", lambda _identifier: _index())
    start = dt.datetime(2026, 7, 1, tzinfo=dt.UTC)
    end = dt.datetime(2026, 8, 1, tzinfo=dt.UTC)

    response = service.index_studio_preview(
        "MX_GOVT_2Y5Y",
        DEFINITION_UID,
        service.IndexStudioPreviewRequest(start=start, end=end),
    )

    assert client.calls == [
        (
            "POST",
            f"/api/v1/index/{INDEX_UID}/formulas/{DEFINITION_UID}/preview/",
            {"start": start.isoformat(), "end": end.isoformat()},
        )
    ]
    payload = response.values.model_dump(mode="json", by_alias=True, exclude_none=True)
    (row,) = payload["rows"]
    assert row["time_index"] == "2026-07-20T00:00:00+00:00"
    assert row["source_as_of"] == "2026-07-20T00:00:00+00:00"
    assert row["value"] == 1.25 and row["definition_uid"] == str(DEFINITION_UID)
    fields = {field["key"]: field["type"] for field in payload["fields"]}
    assert fields["time_index"] == "datetime" and fields["value"] == "number"
    assert payload["columns"][0] == "time_index"
    assert payload["meta"]["timeSeries"]["timeField"] == "time_index"
    assert payload["meta"]["timeSeries"]["valueField"] == "value"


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
