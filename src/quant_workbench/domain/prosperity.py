"""赛道景气度人工观察（M4-4H）。

自动指标只做描述性展示；产品价格、订单、产能和库存这类不可稳定获取的字段
由人工录入，保留数据日期与来源，不参与自动调权。
"""

from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field

PROSPERITY_ITEMS: tuple[str, ...] = (
    "产品价格",
    "订单/招标",
    "产能利用率",
    "库存",
    "其他",
)


class ProsperityNote(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    note_id: str = Field(min_length=1)
    track_id: str = Field(min_length=1)
    item: str = Field(min_length=1)
    value: float | None = None
    unit: str = ""
    as_of: date
    source: str = "manual"
    note: str = ""
    created_at: datetime | None = None
