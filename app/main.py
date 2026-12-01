"""FastAPI 入口：抱石馆换线与开闭查询 API。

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
    RouteCreate,
    RouteOut,
    WorkOrderCreate,
    WorkOrderOut,
    WorkOrderZonesUpdate,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    if os.environ.get("SEED_DEMO", "1") == "1":
        service.seed_demo()
    yield


app = FastAPI(
    title="抱石馆换线与开闭查询 API",
    version="1.0.0",
    description=(
        "抱石馆换线作业与前台开闭查询。\n\n"
        "核心规则：\n"
        "1. 按线路登记落地区编号，每条线只允许一张在办单；\n"
        "2. 开工时填新线落地区，之后可改填（单据版号 +1，填过的区域全部留痕）；\n"
        "3. 在办期间，旧线落地区与本单填过的全部区域一律封闭；\n"
        "4. 验收必须按所见版号提交，单据已改则 409 退回；\n"
        "5. 验收通过后线路换用新落地区，且只解除本单的封闭；\n"
        "6. 前台查询在单个读事务快照内完成，列出同一已提交状态下可开放的线路，"
        "并注明其余线路被哪些在办单封闭。"
    ),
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
          summary="登记线路及其落地区编号")
def create_route(body: RouteCreate, conn=Depends(get_conn)):
    return service.create_route(conn, body.name, body.zones)


@app.get("/routes", response_model=list[RouteOut], tags=["线路登记"],
         summary="列出全部线路（含当前落地区与在办单号）")
def list_routes(conn=Depends(get_conn)):
    return service.list_routes(conn)


@app.get("/routes/{route_id}", response_model=RouteOut, tags=["线路登记"],
         summary="查询单条线路")
def get_route(route_id: int, conn=Depends(get_conn)):
    return service.get_route(conn, route_id)


# ---------------------------------------------------------------- 换线工单

@app.post("/routes/{route_id}/work-orders", response_model=WorkOrderOut, status_code=201,
          tags=["换线工单"], summary="开工：为线路开一张在办单并填写新线落地区")
def open_work_order(route_id: int, body: WorkOrderCreate, conn=Depends(get_conn)):
    return service.open_work_order(conn, route_id, body.zones)


@app.get("/work-orders", response_model=list[WorkOrderOut], tags=["换线工单"],
         summary="列出全部工单（含版号、填过区域、封闭区域）")
def list_work_orders(conn=Depends(get_conn)):
    return service.list_work_orders(conn)


@app.get("/work-orders/{order_id}", response_model=WorkOrderOut, tags=["换线工单"],
         summary="查询单据（验收前先看 version，按所见版号提交）")
def get_work_order(order_id: int, conn=Depends(get_conn)):
    return service.get_work_order(conn, order_id)


@app.patch("/work-orders/{order_id}", response_model=WorkOrderOut, tags=["换线工单"],
           summary="改填新线落地区（整体替换，版号 +1，历史区域继续封闭）")
def update_work_order_zones(order_id: int, body: WorkOrderZonesUpdate,
                            conn=Depends(get_conn)):
    return service.update_work_order_zones(conn, order_id, body.zones)


@app.post("/work-orders/{order_id}/accept", response_model=WorkOrderOut, tags=["换线工单"],
          summary="验收：按所见版号提交；单据已改（版号不符）则 409 退回")
def accept_work_order(order_id: int, body: AcceptIn, conn=Depends(get_conn)):
    return service.accept_work_order(conn, order_id, body.version)


# ---------------------------------------------------------------- 前台查询

@app.get("/front-desk/board", response_model=BoardOut, tags=["前台查询"],
         summary="开闭看板：同一已提交状态下列出可开放线路及封闭来源")
def front_desk_board(conn=Depends(get_conn)):
    return service.front_desk_board(conn)


# ---------------------------------------------------------------- 演示辅助

@app.post("/admin/reset", tags=["演示辅助"],
          summary="重置演示数据（清空所有线路/工单并恢复初始四条线路）")
def admin_reset(conn=Depends(get_conn)):
    return service.reset_all(conn)


@app.get("/health", tags=["演示辅助"], summary="健康检查")
def health():
    return {"status": "ok"}
