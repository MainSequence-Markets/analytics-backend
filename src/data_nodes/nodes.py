import datetime as dt

import pandas as pd
from pydantic import Field
from sqlalchemy import DateTime, Float
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from mainsequence.meta_tables import (
    PlatformTimeIndexMetaTable,
    TimeIndexTableRef,
    TimeIndexTableUpdateConfig,
    TimeIndexTableUpdater,
)


class NodeConfiguration(TimeIndexTableUpdateConfig):
    argument_1: float = Field(
        ...,
        title="Argument 1",
        description="Argument 1 placeholder this argument will be taking in count for update and storage",
    )
    argument_2: float = Field(
        ...,
        title="Argument 2",
        description="Argument 2 placeholder this argument will not be taking in count for update and storage",
        json_schema_extra={"hash_excluded": True},
    )


class SampleBase(DeclarativeBase):
    pass


class SampleOutputTable(PlatformTimeIndexMetaTable, SampleBase):
    __tablename__ = "markets_analytics_sample_output"
    __metatable_identifier__ = "MarketsAnalyticsSampleOutput"
    __metatable_namespace__ = "marketsanalytics"
    __metatable_description__ = "Sample output for the markets analytics updater scaffold."
    __time_index_name__ = "time_index"
    __index_names__ = ["time_index"]
    __cadence__ = "1d"

    time_index: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    argument_1: Mapped[float] = mapped_column(Float, nullable=False)
    argument_2: Mapped[float] = mapped_column(Float, nullable=False)


class SampleNode(TimeIndexTableUpdater):

    def __init__(self, configuration: NodeConfiguration):
        self.node_configuration = configuration
        super().__init__(config=configuration, output_table=SampleOutputTable)

    def dependencies(self) -> dict[str, TimeIndexTableUpdater | TimeIndexTableRef]:
        return {}

    def update(self) -> pd.DataFrame:
        return pd.DataFrame(
            columns=["argument_1", "argument_2"],
            index=pd.DatetimeIndex([], name="time_index"),
        )
