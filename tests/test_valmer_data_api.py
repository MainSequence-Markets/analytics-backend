"""The Valmer data API client and the valuation quotes read through it (valmer-connectors ADR 0010)."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pandas as pd
import pytest
from conftest import FAKE_VALMER_DATA_API_URL, FakeValmerDataApi, tabular_frame

from src.marketsanalytics import valuation_quotes
from src.marketsanalytics.platform import valmer_api


def _client(fake: FakeValmerDataApi, **kwargs) -> valmer_api.ValmerDataClient:
    return valmer_api.ValmerDataClient(FAKE_VALMER_DATA_API_URL, session=fake, **kwargs)


def test_paged_reads_repeat_with_offsets_until_a_short_page(monkeypatch) -> None:
    monkeypatch.setattr(valmer_api, "PAGE_SIZE", 2)
    fake = FakeValmerDataApi()
    pages = [
        [{"asset_identifier": "A"}, {"asset_identifier": "B"}],
        [{"asset_identifier": "C"}],
    ]
    fake.on("POST", "/api/v1/assets/details/", lambda call: tabular_frame(pages.pop(0)))

    frame = _client(fake).asset_details(columns=["issuer"])

    assert frame["asset_identifier"].tolist() == ["A", "B", "C"]
    assert [call["json"] for call in fake.calls] == [
        {"columns": ["issuer"], "limit": 2, "offset": 0},
        {"columns": ["issuer"], "limit": 2, "offset": 2},
    ]


def test_identifier_reads_are_batched_and_vector_times_are_utc(monkeypatch) -> None:
    monkeypatch.setattr(valmer_api, "MAX_IDENTIFIERS", 2)
    fake = FakeValmerDataApi()
    fake.on(
        "POST",
        "/api/v1/vector/latest/",
        lambda call: tabular_frame(
            [
                {
                    "time_index": "2026-08-20T23:59:59Z",
                    "asset_identifier": identifier,
                    "dirty_price": 99.0,
                }
                for identifier in call["json"]["asset_identifiers"]
            ]
        ),
    )
    as_of = dt.datetime(2026, 8, 20, 23, 59, 59, tzinfo=dt.UTC)

    frame = _client(fake).vector_latest(["A", "B", "A", "C"], as_of=as_of, columns=["dirty_price"])

    assert [call["json"]["asset_identifiers"] for call in fake.calls] == [["A", "B"], ["C"]]
    assert fake.calls[0]["json"]["as_of"] == "2026-08-20T23:59:59+00:00"
    assert frame["asset_identifier"].tolist() == ["A", "B", "C"]
    assert frame["time_index"].iloc[0] == pd.Timestamp("2026-08-20T23:59:59Z")


def test_a_401_refreshes_the_credential_once() -> None:
    fake = FakeValmerDataApi()
    answers = [(401, {"detail": "expired"}), {"valuation_dates": ["2026-07-17T23:59:59Z"]}]
    fake.on("GET", "/api/v1/vector/valuation-dates/", lambda call: answers.pop(0))
    forced: list[bool] = []

    def headers(force: bool) -> dict[str, str]:
        forced.append(force)
        return {"Authorization": "Bearer fresh" if force else "Bearer stale"}

    dates = _client(fake, headers=headers).valuation_dates(limit=5)

    assert dates == [dt.datetime(2026, 7, 17, 23, 59, 59, tzinfo=dt.UTC)]
    assert forced == [False, True]
    assert fake.calls[0]["params"] == {"limit": 5}


def test_errors_carry_the_status_and_detail() -> None:
    fake = FakeValmerDataApi()
    fake.on(
        "GET",
        "/api/v1/bonds/filters/",
        (404, {"detail": "No Valmer vector snapshot is available for 2026-07-18."}),
    )

    with pytest.raises(valmer_api.ValmerDataApiError) as error:
        _client(fake).bond_filters(
            valuation_date=dt.date(2026, 7, 18),
            security_type="M",
            issuer=None,
        )

    assert error.value.status_code == 404
    assert error.value.detail == "No Valmer vector snapshot is available for 2026-07-18."
    assert fake.calls[0]["params"] == {"valuation_date": "2026-07-18", "security_type": "M"}


def test_unset_request_fields_are_omitted_and_an_empty_scope_is_sent() -> None:
    fake = FakeValmerDataApi()
    fake.on("POST", "/api/v1/bond-comparison/universe/", tabular_frame([]))
    client = _client(fake)

    client.bond_comparison_universe(
        {"valuation_date": dt.date(2026, 7, 17), "asset_identifiers": None, "axis": "yield"}
    )
    client.bond_comparison_universe(
        {"valuation_date": dt.date(2026, 7, 17), "asset_identifiers": [], "axis": "yield"}
    )

    assert fake.calls[0]["json"] == {"valuation_date": "2026-07-17", "axis": "yield"}
    assert fake.calls[1]["json"]["asset_identifiers"] == []


def test_url_override_sends_the_bearer_token(monkeypatch) -> None:
    monkeypatch.setenv(valmer_api.VALMER_DATA_API_URL_ENV, "http://127.0.0.1:8001/")
    monkeypatch.setenv(valmer_api.VALMER_DATA_API_TOKEN_ENV, "local-token")

    endpoint = valmer_api.resolve_valmer_data_api_endpoint()

    assert endpoint.url == "http://127.0.0.1:8001"
    assert endpoint.headers(False) == {"Authorization": "Bearer local-token"}


def test_url_override_rejects_credentials_and_queries(monkeypatch) -> None:
    monkeypatch.setenv(valmer_api.VALMER_DATA_API_URL_ENV, "https://user:secret@valmer.test/?a=1")

    with pytest.raises(valmer_api.ValmerDataApiError):
        valmer_api.resolve_valmer_data_api_endpoint()


def test_discovery_selects_the_valmer_connectors_release_of_the_callers_environment(
    monkeypatch,
) -> None:
    import mainsequence.client as client_module
    import mainsequence.code_repository_context as context_module

    for name in (
        valmer_api.VALMER_DATA_API_URL_ENV,
        valmer_api.VALMER_DATA_API_RELEASE_UID_ENV,
        valmer_api.VALMER_DATA_API_RELEASE_NAME_ENV,
        valmer_api.VALMER_DATA_API_REPOSITORY_NAME_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    queried: dict[str, object] = {}

    def filter_admin(**kwargs):
        queried.update(kwargs)
        return [
            SimpleNamespace(uid="other-repo", name="valmer_data_api", code_repository_branch_uid="b1"),
            SimpleNamespace(uid="other-env", name="valmer_data_api", code_repository_branch_uid="b2"),
            SimpleNamespace(uid="valmer", name="valmer_data_api", code_repository_branch_uid="b3"),
        ]

    branches = {
        "b1": SimpleNamespace(uid="b1", organization_environment_uid="env", code_repository_uid="r1"),
        "b2": SimpleNamespace(uid="b2", organization_environment_uid="prod", code_repository_uid="r2"),
        "b3": SimpleNamespace(uid="b3", organization_environment_uid="env", code_repository_uid="r2"),
    }
    names = {"r1": "MainSequenceMarkets", "r2": "valmer-connectors"}
    monkeypatch.setattr(
        client_module.ResourceRelease, "filter_admin", staticmethod(filter_admin), raising=False
    )
    monkeypatch.setattr(
        client_module.CodeRepositoryBranch,
        "filter",
        staticmethod(lambda uid__in, timeout: [branches[uid] for uid in uid__in]),
        raising=False,
    )
    monkeypatch.setattr(
        client_module.CodeRepository,
        "get",
        staticmethod(lambda uid: SimpleNamespace(code_repository_name=names[uid])),
        raising=False,
    )
    monkeypatch.setattr(context_module, "resolve_organization_environment_uid", lambda _why: "env")

    assert valmer_api._discover_release_uid() == "valmer"
    assert queried == {"name": "valmer_data_api", "release_kind": "fastapi", "timeout": 30}


def test_latest_valuation_quotes_request_the_valuation_columns(valmer_data_api) -> None:
    as_of = dt.datetime(2026, 8, 20, 23, 59, 59, tzinfo=dt.UTC)
    valmer_data_api.on(
        "POST",
        "/api/v1/vector/latest/",
        tabular_frame(
            [
                {
                    "time_index": "2026-08-20T23:59:59Z",
                    "asset_identifier": "M_BONOS_310529",
                    "dirty_price": "99.018491",
                }
            ],
            meta={"source": "latest"},
        ),
    )

    quotes = valuation_quotes.read_latest_valuation_quotes(["M_BONOS_310529", " "], as_of)

    (call,) = valmer_data_api.calls
    assert call["json"]["asset_identifiers"] == ["M_BONOS_310529"]
    assert call["json"]["columns"][:2] == ["dirty_price", "clean_price"]
    assert call["json"]["as_of"] == "2026-08-20T23:59:59+00:00"
    assert quotes.loc[0, "dirty_price"] == pytest.approx(99.018491)
    assert quotes.loc[0, "time_index"] == pd.Timestamp(as_of)


def test_latest_valuation_quotes_without_identifiers_send_nothing(valmer_data_api) -> None:
    quotes = valuation_quotes.read_latest_valuation_quotes([], None)

    assert valmer_data_api.calls == []
    assert list(quotes.columns) == ["asset_identifier", "dirty_price"]


def test_an_empty_latest_answer_keeps_the_quote_columns(valmer_data_api) -> None:
    valmer_data_api.on("POST", "/api/v1/vector/latest/", tabular_frame([]))

    quotes = valuation_quotes.read_latest_valuation_quotes(
        ["MISSING"],
        dt.datetime(2026, 8, 20, tzinfo=dt.UTC),
    )

    assert quotes.empty
    assert list(quotes.columns) == ["asset_identifier", "dirty_price"]
