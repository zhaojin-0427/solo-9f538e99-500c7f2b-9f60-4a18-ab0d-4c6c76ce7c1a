"""请求 / 响应模型。"""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator, model_validator


# ---------------------------------------------------------------- 校验工具

def clean_zones(v: list[int]) -> list[int]:
    if not v:
        raise ValueError("落地区列表不能为空")
    if any(z < 1 for z in v):
        raise ValueError("落地区编号必须为正整数")
    return sorted(set(v))


def clean_batches(v: list[str], *, required: bool) -> list[str]:
    """岩点批号清洗：去空白、去重、排序；required=False 时允许空列表（尚未填批号）。"""
    if not v:
        if required:
            raise ValueError("岩点批号列表不能为空")
        return []
    cleaned: list[str] = []
    for raw in v:
        b = raw.strip() if isinstance(raw, str) else str(raw).strip()
        if not b:
            raise ValueError("岩点批号不能为空字符串")
        if len(b) > 64:
            raise ValueError("岩点批号长度不能超过 64 个字符")
        cleaned.append(b)
    return sorted(set(cleaned))


class _ZonesMixin(BaseModel):
    zones: list[int]

    @field_validator("zones")
    @classmethod
    def _validate_zones(cls, v: list[int]) -> list[int]:
        return clean_zones(v)


# ---------------------------------------------------------------- 请求体

class RouteCreate(_ZonesMixin):
    """登记线路及其当前落地区编号（可同时登记现用岩点批号）。"""

    name: str = Field(min_length=1, max_length=100, examples=["线路E"])
    zones: list[int] = Field(examples=[[9, 10]])
    hold_batches: list[str] = Field(
        default_factory=list, examples=[["YD-E-100"]],
        description="线路当前已装岩点批号；可稍后用补登接口补录")

    @field_validator("hold_batches")
    @classmethod
    def _validate_route_batches(cls, v: list[str]) -> list[str]:
        return clean_batches(v, required=False)


class RouteHoldBatchesIn(BaseModel):
    """补登/更正各线路现用的岩点批号（整体替换该线路当前已装批号集合）。"""

    hold_batches: list[str] = Field(examples=[["YD-A-100", "YD-A-200"]])

    @field_validator("hold_batches")
    @classmethod
    def _validate_batches(cls, v: list[str]) -> list[str]:
        return clean_batches(v, required=True)


class WorkOrderCreate(_ZonesMixin):
    """开工：填写新线落地区与新线用料岩点批号。"""

    zones: list[int] = Field(examples=[[4, 5]])
    hold_batches: list[str] = Field(
        default_factory=list, examples=[["YD-REC-2024-07"]],
        description="新线计划使用的岩点批号（换线单另填）")

    @field_validator("hold_batches")
    @classmethod
    def _validate_order_batches(cls, v: list[str]) -> list[str]:
        return clean_batches(v, required=False)


class WorkOrderUpdate(BaseModel):
    """改填：整体替换本单新线落地区和/或岩点批号；任一字段提交都使单据版号 +1。"""

    zones: list[int] | None = Field(default=None, examples=[[4, 9]])
    hold_batches: list[str] | None = Field(
        default=None, examples=[["YD-OK-2024-09"]])

    @field_validator("zones")
    @classmethod
    def _validate_zones(cls, v: list[int] | None) -> list[int] | None:
        return None if v is None else clean_zones(v)

    @field_validator("hold_batches")
    @classmethod
    def _validate_batches(cls, v: list[str] | None) -> list[str] | None:
        return None if v is None else clean_batches(v, required=True)

    @model_validator(mode="after")
    def _at_least_one_field(self) -> "WorkOrderUpdate":
        if self.zones is None and self.hold_batches is None:
            raise ValueError("改填至少需要提供 zones 或 hold_batches 之一")
        return self


# 兼容旧版本的类名（旧代码/外部脚本若引用 WorkOrderZonesUpdate 仍可用）
WorkOrderZonesUpdate = WorkOrderUpdate


class AcceptIn(BaseModel):
    """验收：按所见单据版号提交；版号对不上或新线用料含召回批号即退回。"""

    version: int = Field(ge=1, examples=[1])


class RecallCreate(BaseModel):
    """库管登记岩点批次召回通知（一个批号一条）。"""

    batch: str = Field(min_length=1, max_length=64, examples=["YD-REC-2024-07"])
    notice: str | None = Field(
        default=None, max_length=500,
        examples=["岩点批次 YD-REC-2024-07 存在脆裂风险，厂商召回，立即停用"])

    @field_validator("batch")
    @classmethod
    def _strip_batch(cls, v: str) -> str:
        b = v.strip()
        if not b:
            raise ValueError("召回批号不能为空")
        return b


# ---------------------------------------------------------------- 响应体

class RouteOut(BaseModel):
    id: int
    name: str
    zones: list[int]
    hold_batches: list[str] = []        # 线路当前已装岩点批号
    recalled_batches: list[str] = []     # 其中已登记召回的批号
    open_order_id: int | None
    created_at: str


class WorkOrderOut(BaseModel):
    id: int
    route_id: int
    route_name: str
    status: str
    version: int
    new_zones: list[int]                  # 本单当前有效的新线落地区
    ever_filled_zones: list[int]         # 本单填过的全部区域（含改填历史）
    sealed_zones: list[int]               # 在办期间本单封闭的区域
    hold_batches: list[str] = []          # 本单当前有效的新线岩点批号
    ever_filled_hold_batches: list[str] = []  # 本单历次填过的批号
    recalled_hold_batches: list[str] = []     # 当前新线用料中命中召回的批号
    created_at: str
    accepted_at: str | None


class RecallHit(BaseModel):
    """线路/工单命中的一条召回登记（看板注明召回批号用）。"""

    recall_id: int
    batch: str
    registered_at: str


class SealSource(BaseModel):
    order_id: int
    route_id: int
    route_name: str
    overlap_zones: list[int]  # 该在办单封到本线路的落地区


class OpenableRoute(BaseModel):
    route_id: int
    name: str
    zones: list[int]
    hold_batches: list[str] = []       # 已装岩点批号
    recalled_batches: list[str] = []   # 已装中被召回的批号（可开放时必为空）


class BlockedRoute(OpenableRoute):
    sealed_by: list[SealSource]                 # 受哪些在办单的落地区封闭
    recall_hits: list[RecallHit] = []          # 已装岩点命中的召回（停用原因）
    planned_recall_hits: list[RecallHit] = []  # 在办单新线用料命中的召回（新线被拦）
    open_order_id: int | None = None


class BoardOut(BaseModel):
    generated_at: str
    openable_routes: list[OpenableRoute]
    blocked_routes: list[BlockedRoute]


class AffectedRoute(BaseModel):
    """召回影响面：仍装有该批岩点的线路。"""

    route_id: int
    name: str
    zones: list[int]
    hold_batches: list[str]
    matched_batches: list[str]


class AffectedOrder(BaseModel):
    """召回影响面：计划使用该批岩点的在办单。"""

    order_id: int
    route_id: int
    route_name: str
    status: str
    version: int
    new_hold_batches: list[str]
    matched_batches: list[str]


class RecallOut(BaseModel):
    id: int
    batch: str
    notice: str | None
    registered_at: str
    affected_routes: list[AffectedRoute]
    affected_orders: list[AffectedOrder]
