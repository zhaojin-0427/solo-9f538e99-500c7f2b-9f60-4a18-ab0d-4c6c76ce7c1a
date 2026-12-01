"""请求 / 响应模型。"""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


class _ZonesMixin(BaseModel):
    zones: list[int]

    @field_validator("zones")
    @classmethod
    def _validate_zones(cls, v: list[int]) -> list[int]:
        if not v:
            raise ValueError("落地区列表不能为空")
        if any(z < 1 for z in v):
            raise ValueError("落地区编号必须为正整数")
        return sorted(set(v))


class RouteCreate(_ZonesMixin):
    """登记线路及其当前落地区编号。"""

    name: str = Field(min_length=1, max_length=100, examples=["线路E"])
    zones: list[int] = Field(examples=[[9, 10]])


class WorkOrderCreate(_ZonesMixin):
    """开工：填写新线的落地区。"""

    zones: list[int] = Field(examples=[[4, 5]])


class WorkOrderZonesUpdate(_ZonesMixin):
    """改填：整体替换本单新线落地区（单据版号 +1）。"""

    zones: list[int] = Field(examples=[[4, 9]])


class AcceptIn(BaseModel):
    """验收：按所见单据版号提交；版号对不上即退回。"""

    version: int = Field(ge=1, examples=[1])


class RouteOut(BaseModel):
    id: int
    name: str
    zones: list[int]
    open_order_id: int | None
    created_at: str


class WorkOrderOut(BaseModel):
    id: int
    route_id: int
    route_name: str
    status: str
    version: int
    new_zones: list[int]          # 本单当前有效的新线落地区
    ever_filled_zones: list[int]  # 本单填过的全部区域（含改填历史）
    sealed_zones: list[int]       # 在办期间本单封闭的区域（旧线落地区 ∪ 填过的全部区域）
    created_at: str
    accepted_at: str | None


class SealSource(BaseModel):
    order_id: int
    route_id: int
    route_name: str
    overlap_zones: list[int]  # 该在办单封到本线路的落地区


class OpenableRoute(BaseModel):
    route_id: int
    name: str
    zones: list[int]


class BlockedRoute(OpenableRoute):
    sealed_by: list[SealSource]


class BoardOut(BaseModel):
    generated_at: str
    openable_routes: list[OpenableRoute]
    blocked_routes: list[BlockedRoute]
