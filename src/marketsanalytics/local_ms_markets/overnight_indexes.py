"""Candidate ``msm_pricing`` resolver for the overnight indexes curve key nodes name.

Curve rebuilding needs a QuantLib overnight index for each key node's ``floating_index``.
F-TIIE and SOFR are market conventions, not provider data; ms-markets should resolve them
from its own Index conventions (valmer-connectors ADR 0010, "Curve Conventions"), after
which this module goes away.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

TIIE_OVERNIGHT_INDEX_UNIQUE_IDENTIFIER = "TIIE_OVERNIGHT"
USD_SOFR_OVERNIGHT_INDEX_UNIQUE_IDENTIFIER = "USD_SOFR_OVERNIGHT"


def resolve_overnight_index(floating_index: str | None, node: Mapping[str, Any]) -> Any:
    """Return the QuantLib overnight index for a key node's ``floating_index``."""

    _ = node
    import QuantLib as ql

    token = str(floating_index or "").strip()
    if token == TIIE_OVERNIGHT_INDEX_UNIQUE_IDENTIFIER:
        return ql.OvernightIndex(
            "FTIIE",
            1,
            ql.MXNCurrency(),
            ql.Mexico(),
            ql.Actual360(),
            ql.YieldTermStructureHandle(),
        )
    if token == USD_SOFR_OVERNIGHT_INDEX_UNIQUE_IDENTIFIER:
        return ql.Sofr()
    raise ValueError(f"Unsupported overnight floating_index {floating_index!r}.")


__all__ = [
    "TIIE_OVERNIGHT_INDEX_UNIQUE_IDENTIFIER",
    "USD_SOFR_OVERNIGHT_INDEX_UNIQUE_IDENTIFIER",
    "resolve_overnight_index",
]
