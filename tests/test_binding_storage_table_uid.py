"""Pricing bindings are read by their storage-table uid on every ms-markets major.

ms-markets 3.0 renamed ``data_node_uid`` to ``storage_table_uid``; 4.0 drops the old
name. A ``getattr`` default on the old name would turn into an empty uid on 4.0
without an error.
"""

from __future__ import annotations

from types import SimpleNamespace

from src.marketsanalytics.local_ms_markets.curve_data import binding_storage_table_uid

TABLE_UID = "0f2d6c1e-7a3b-4c5d-9e8f-1a2b3c4d5e6f"


def test_reads_the_pre_3_0_field() -> None:
    assert binding_storage_table_uid(SimpleNamespace(data_node_uid=TABLE_UID)) == TABLE_UID


def test_reads_the_3_0_field_first() -> None:
    binding = SimpleNamespace(storage_table_uid=TABLE_UID, data_node_uid="stale")
    assert binding_storage_table_uid(binding) == TABLE_UID


def test_reads_the_4_0_field_without_the_old_name() -> None:
    assert binding_storage_table_uid(SimpleNamespace(storage_table_uid=TABLE_UID)) == TABLE_UID


def test_missing_binding_or_value_is_empty() -> None:
    assert binding_storage_table_uid(None) == ""
    assert binding_storage_table_uid(SimpleNamespace(storage_table_uid=None)) == ""
