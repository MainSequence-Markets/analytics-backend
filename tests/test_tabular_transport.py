"""Focused tests for canonical tabular response helpers."""

from __future__ import annotations

import pytest

from api.app.transport.tabular import currency, number, percent


@pytest.mark.parametrize("helper", [number, percent, currency])
def test_table_visual_decimal_helpers_enforce_sdk_bounds(helper) -> None:
    assert helper(6)["decimals"] == 6

    with pytest.raises(ValueError, match="between 0 and 6"):
        helper(7)
