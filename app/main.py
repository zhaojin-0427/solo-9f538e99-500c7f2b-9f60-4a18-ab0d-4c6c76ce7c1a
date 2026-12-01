"""FastAPI 入口：抱石馆换线、岩点批次召回与前台开闭查询 API。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
文档：http://localhost:8000/docs
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI

from . import db, service
from .schemas import (
    AcceptIn,
    BoardOut,
    RecallCreate,
    RecallOut,
    RouteCreate,
    RouteHoldBatchesIn,
    RouteOut,
    WorkOrderCreate,
    WorkOrderOut,
    WorkOrderUpdate,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    if os.environ.get("SEED_DEMO", "1") == "1":
        service.seed_demo()
    yield


app = FastAPI(
    title="抱石馆换线与岩点召回 API",
    version="2.0.0",
    description=(
        "抱石馆换线作业、岩点批次召回与前台开闭查询。\n\n"
        "落地区与换线规则：\n"
        "1. 按线路登记落地区编号，每条线只允许一张在办单；\n"
        "2. 开工时填新线落地区与新线岩点批号，之后可改填（版号 +1，填过的内容全部留痕）；\n"
        "3. 在办期间，旧线落地区与本单填过的全部区域一律封闭；\n"
        "4. 验收必须按所见版号提交，单据已改则 409 退回；\n"
        "5. 验收通过后线路换用新落地区与新岩点用料，且只解除本单的封闭。\n\n"
        "岩点批次召回规则：\n"
        "6. `PUT /routes/{id}/hold-batches` 可补登各线路现用岩点批号；\n"
        "7. `POST /recalls` 登记召回批号后，返回仍装有该批的线路与计划使用该批的在办单；\n"
        "8. 新线用料仍含召回批号时验收 409 退回，旧线用料与落地区保持原样；"
        "改填其他批次（版号 +1）并按最新版号验收通过后才换用新用料；\n"
        "9. 前台看板注明已装岩点的召回批号；有召回批号或仍受在办单封闭的线路都不可开放；\n"
        "10. 召回与验收并发按入账（提交）先后生效，每次查询在单个快照事务内只看一份已提交状态。\n\n"
        "在 `/docs` 可按 `scripts/demo_recall.sh` 的剧情演示：召回登记 → 验收被退回 → "
        "改填其他批次 → 按新版号验收通过。"
    ),
    openapi_tags=[
        {"name": "线路登记", "description": "线路登记、落地区与现用岩点批号（含补登）"},
        {"name": "岩点批次召回", "description": "召回批号登记、影响面（仍装该批线路 / 计划用该批在办单）"},
        {"name": "换线工单", "description": "开工、改填（区域/批号，版号 +1）、验收（版号 + 召回双闸）"},
        {"name": "前台查询", "description": "开闭看板：落地区封闭来源与已装岩点召回标注"},
        {"name": "演示辅助", "description": "重置演示数据与健康检查"},
    ],
    lifespan=lifespan,
)


def get_conn():
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


# ---------------------------------------------------------------- 线路登记

@app.post("/routes", response_model=RouteOut, status_code=201, tags=["线路登记"],
          summary="登记线路及其落地区编号（可同时登记现用岩点批号）")
def create_route(body: RouteCreate, conn=Depends(get_conn)):
    return service.create_route(conn, body.name, body.zones, body.hold_batches)


@app.get("/routes", response_model=list[RouteOut], tags=["线路登记"],
         summary="列出全部线路（含当前落地区、已装岩点批号与召回标注、在办单号）")
def list_routes(conn=Depends(get_conn)):
    return service.list_routes(conn)


@app.get("/routes/{route_id}", response_model=RouteOut, tags=["线路登记"],
         summary="查询单条线路")
def get_route(route_id: int, conn=Depends(get_conn)):
    return service.get_route(conn, route_id)


@app.put("/routes/{route_id}/hold-batches", response_model=RouteOut,
         tags=["线路登记"],
         summary="补登/更正线路现用的岩点批号（整体替换已装批号集合）")
def register_route_hold_batches(route_id: int, body: RouteHoldBatchesIn,
                                 conn=Depends(get_conn)):
    return service.register_route_hold_batches(conn, route_id, body.hold_batches)


# ---------------------------------------------------------------- 岩点批次召回

@app.post("/recalls", response_model=RecallOut, status_code=201, tags=["岩点批次召回"],
          summary="登记召回批号，并列出仍装该批的线路与计划用该批的在办单")
def register_recall(body: RecallCreate, conn=Depends(get_conn)):
    return service.register_recall(conn, body.batch, body.notice)


@app.get("/recalls", response_model=list[RecallOut], tags=["岩点批次召回"],
         summary="列出全部召回登记及其当前影响面")
def list_recalls(conn=Depends(get_conn)):
    return service.list_recalls(conn)


@app.get("/recalls/{recall_id}", response_model=RecallOut, tags=["岩点批次召回"],
         summary="查询单条召回登记（含仍装该批线路、计划用该批的在办单）")
def get_recall(recall_id: int, conn=Depends(get_conn)):
    return service.get_recall(conn, recall_id)


# ---------------------------------------------------------------- 换线工单

@app.post("/routes/{route_id}/work-orders", response_model=WorkOrderOut, status_code=201,
          tags=["换线工单"],
          summary="开工：为线路开一张在办单并填写新线落地区与新线岩点批号")
def open_work_order(route_id: int, body: WorkOrderCreate, conn=Depends(get_conn)):
    return service.open_work_order(conn, route_id, body.zones, body.hold_batches)


@app.get("/work-orders", response_model=list[WorkOrderOut], tags=["换线工单"],
         summary="列出全部工单（含版号、填过区域/批号、封闭区域、召回命中）")
def list_work_orders(conn=Depends(get_conn)):
    return service.list_work_orders(conn)


@app.get("/work-orders/{order_id}", response_model=WorkOrderOut, tags=["换线工单"],
         summary="查询单据（验收前先看 version，按所见版号提交）")
def get_work_order(order_id: int, conn=Depends(get_conn)):
    return service.get_work_order(conn, order_id)


@app.patch("/work-orders/{order_id}", response_model=WorkOrderOut, tags=["换线工单"],
           summary="改填新线落地区和/或岩点批号（整体替换，版号 +1，历史继续留痕）")
def update_work_order(order_id: int, body: WorkOrderUpdate,
                      conn=Depends(get_conn)):
    return service.update_work_order(
        conn, order_id, zones=body.zones, hold_batches=body.hold_batches)


@app.post("/work-orders/{order_id}/accept", response_model=WorkOrderOut,
          tags=["换线工单"],
          summary="验收：按所见版号提交；版号不符或新线用料含召回批号则 409 退回")
def accept_work_order(order_id: int, body: AcceptIn, conn=Depends(get_conn)):
    return service.accept_work_order(conn, order_id, body.version)


# ---------------------------------------------------------------- 前台查询

@app.get("/front-desk/board", response_model=BoardOut, tags=["前台查询"],
         summary="开闭看板：同一已提交状态下列出可开放线路，注明封闭来源与召回批号")
def front_desk_board(conn=Depends(get_conn)):
    return service.front_desk_board(conn)


# ---------------------------------------------------------------- 演示辅助

@app.post("/admin/reset", tags=["演示辅助"],
          summary="重置演示数据（清空所有线路/工单/召回并恢复初始四条线路）")
def admin_reset(conn=Depends(get_conn)):
    return service.reset_all(conn)


@app.get("/health", tags=["演示辅助"], summary="健康检查")
def health():
    return {"status": "ok"}
