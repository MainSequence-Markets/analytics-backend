"""Pricing bindings are read by their storage-table uid, the ms-markets 3.0 name.

ms-markets 3.0 names the binding field ``storage_table_uid`` (ADR 0048) and 4.0 drops
its pre-3.0 alias. A ``getattr`` default on the old name would turn into an empty uid
on 4.0 without an error, so the old name is never read.
"""

from __future__ import annotations

from types import SimpleNamespace

from src.marketsanalytics.local_ms_markets.curve_data import binding_storage_table_uid

TABLE_UID = "0f2d6c1e-7a3b-4c5d-9e8f-1a2b3c4d5e6f"


def test_reads_the_3_0_field() -> None:
    assert binding_storage_table_uid(SimpleNamespace(storage_table_uid=TABLE_UID)) == TABLE_UID


def test_missing_binding_or_value_is_empty() -> None:
    assert binding_storage_table_uid(None) == ""
    assert binding_storage_table_uid(SimpleNamespace(storage_table_uid=None)) == ""
