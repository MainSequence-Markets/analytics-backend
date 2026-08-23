"""Analytics API application-facing tabular-frame serialization."""

from __future__ import annotations

import traceback
from typing import Any

import pandas as pd

from api.app.transport.tabular import dataframe_to_tabular_frame


def dump_frames(frames: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        key: frame.model_dump(mode="json", by_alias=True, exclude_none=True)
        for key, frame in frames.items()
    }


def exception_frame(
    *,
    operation_id: str,
    frame_id: str,
    exception: Exception,
) -> dict[str, Any]:
    frame = dataframe_to_tabular_frame(
        pd.DataFrame(
            [
                {
                    "stage": operation_id,
                    "exception_type": type(exception).__name__,
                    "message": str(exception),
                    "traceback": "".join(
                        traceback.format_exception(
                            type(exception),
                            exception,
                            exception.__traceback__,
                        )
                    ),
                    "severity": "error",
                }
            ]
        ),
        frame_id=frame_id,
        operation_id=operation_id,
        status="error",
        error=str(exception),
    )
    return frame.model_dump(mode="json", by_alias=True, exclude_none=True)
