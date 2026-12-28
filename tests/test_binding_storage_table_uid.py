"""Pricing market-data bindings are read by their ``storage_table_uid``."""

from __future__ import annotations

from types import SimpleNamespace

from src.marketsanalytics.local_ms_markets.curve_data import binding_storage_table_uid

TABLE_UID = "0f2d6c1e-7a3b-4c5d-9e8f-1a2b3c4d5e6f"


def test_reads_the_storage_table_uid() -> None:
    assert binding_storage_table_uid(SimpleNamespace(storage_table_uid=TABLE_UID)) == TABLE_UID


def test_missing_binding_or_value_is_empty() -> None:
    assert binding_storage_table_uid(None) == ""
    assert binding_storage_table_uid(SimpleNamespace(storage_table_uid=None)) == ""
