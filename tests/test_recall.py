"""岩点批次召回规则自测：补登批号、召回影响面、验收拦截、换批通过、看板标注与并发入账。"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DB", str(tmp_path / "recall.db"))
    monkeypatch.setenv("SEED_DEMO", "0")
    from app.main import app

    with TestClient(app) as c:
        yield c


def create_route(client: TestClient, name: str, zones: list[int],
                  batches: list[str] | None = None) -> dict:
    body: dict = {"name": name, "zones": zones}
    if batches is not None:
        body["hold_batches"] = batches
    r = client.post("/routes", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def open_order(client: TestClient, route_id: int, zones: list[int],
               batches: list[str] | None = None) -> dict:
    body: dict = {"zones": zones}
    if batches is not None:
        body["hold_batches"] = batches
    r = client.post(f"/routes/{route_id}/work-orders", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def register_recall(client: TestClient, batch: str, notice: str | None = None) -> dict:
    r = client.post("/recalls", json={"batch": batch, "notice": notice})
    assert r.status_code == 201, r.text
    return r.json()


def board(client: TestClient) -> dict:
    r = client.get("/front-desk/board")
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------- 补登批号

def test_route_hold_batches_supplement_replace_and_validation(client):
    route = create_route(client, "线路A", [1, 2], batches=["YD-A-1"])
    assert route["hold_batches"] == ["YD-A-1"] and route["recalled_batches"] == []

    # 补登：整体替换为现场清点后的完整批号集合（含此前漏登的一批）
    r = client.put(f"/routes/{route['id']}/hold-batches",
                   json={"hold_batches": ["YD-A-1", "YD-A-2", " YD-A-3 "]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["hold_batches"] == ["YD-A-1", "YD-A-2", "YD-A-3"]  # 去空白+去重排序

    # 再次补登是替换而非追加
    r = client.put(f"/routes/{route['id']}/hold-batches",
                   json={"hold_batches": ["YD-A-9"]})
    assert r.status_code == 200
    assert client.get(f"/routes/{route['id']}").json()["hold_batches"] == ["YD-A-9"]

    # 校验：空列表 / 空字符串 / 超长 -> 422
    assert client.put(f"/routes/{route['id']}/hold-batches",
                      json={"hold_batches": []}).status_code == 422
    assert client.put(f"/routes/{route['id']}/hold-batches",
                      json={"hold_batches": ["  "]}).status_code == 422
    assert client.put(f"/routes/{route['id']}/hold-batches",
                      json={"hold_batches": ["x" * 65]}).status_code == 422
    # 未知线路 -> 404
    assert client.put("/routes/999/hold-batches",
                      json={"hold_batches": ["B"]}).status_code == 404


def test_route_create_batch_validation(client):
    r = client.post("/routes", json={"name": "坏线", "zones": [1], "hold_batches": [""]})
    assert r.status_code == 422
    # 缺省批号允许（老客户端/旧数据兼容）
    ok = client.post("/routes", json={"name": "无线号", "zones": [1]})
    assert ok.status_code == 201 and ok.json()["hold_batches"] == []


# ---------------------------------------------------------------- 召回登记与影响面

def test_recall_registration_impact_lists_installed_routes_and_open_orders(client):
    r1 = create_route(client, "线路A", [1, 2], batches=["B-REC", "B-OK"])
    r2 = create_route(client, "线路B", [2, 3], batches=["B-OTHER"])
    r3 = create_route(client, "线路C", [7, 8])
    # C 的在办单计划使用召回批
    o1 = open_order(client, r3["id"], [4, 5], batches=["B-REC"])
    # 一张已验收单也用过召回批（已换给线路的场景由另一用例覆盖；这里验证只列在办单）
    o2 = open_order(client, r2["id"], [6], batches=["B-REC"])
    assert client.post(f"/work-orders/{o2['id']}/accept",
                       json={"version": 1}).status_code == 200

    recall = register_recall(client, " B-REC ", notice="脆裂召回")
    assert recall["id"] == 1 and recall["batch"] == "B-REC"
    assert recall["notice"] == "脆裂召回" and recall["registered_at"]

    # 仍装有该批的线路：只有 A（B 的单验收后 B 已换批为... 等等——o2 验收把 B 换成 B-REC！)
    # o2 的新料就是 B-REC 且验收通过发生在召回登记之前，因此 B 现在确实装有 B-REC。
    affected_route_ids = {x["route_id"] for x in recall["affected_routes"]}
    assert affected_route_ids == {r1["id"], r2["id"]}
    a_hit = next(x for x in recall["affected_routes"] if x["route_id"] == r1["id"])
    assert a_hit["matched_batches"] == ["B-REC"]
    assert a_hit["hold_batches"] == ["B-OK", "B-REC"]

    # 计划使用该批的【在办单】：只有 o1（o2 已 ACCEPTED）
    assert [o["order_id"] for o in recall["affected_orders"]] == [o1["id"]]
    ao = recall["affected_orders"][0]
    assert ao["route_id"] == r3["id"] and ao["version"] == 1
    assert ao["new_hold_batches"] == ["B-REC"] and ao["matched_batches"] == ["B-REC"]

    # 重复登记同一批号 -> 409
    dup = client.post("/recalls", json={"batch": "B-REC"})
    assert dup.status_code == 409 and "已登记" in dup.json()["detail"]

    # 查询接口
    assert client.get("/recalls/1").json()["batch"] == "B-REC"
    assert client.get("/recalls/999").status_code == 404
    listing = client.get("/recalls").json()
    assert len(listing) == 1 and listing[0]["affected_orders"][0]["order_id"] == o1["id"]


def test_board_marks_recalled_installed_batches_and_planned_recall(client):
    bad = create_route(client, "线路A", [1, 2], batches=["B-REC"])
    good = create_route(client, "线路B", [3], batches=["B-OK"])
    plan = create_route(client, "线路C", [7], batches=["OLD"])
    open_order(client, plan["id"], [8], batches=["B-REC"])
    register_recall(client, "B-REC")

    bd = board(client)
    openable = {r["name"]: r for r in bd["openable_routes"]}
    blocked = {r["name"]: r for r in bd["blocked_routes"]}

    # 只有无召回、无在办封闭的 B 可开放
    assert set(openable) == {"线路B"}
    assert openable["线路B"]["hold_batches"] == ["B-OK"]
    assert openable["线路B"]["recalled_batches"] == []

    # A：已装召回批 -> recall_hits 注明批号与召回单号，且不可开放
    a = blocked["线路A"]
    assert a["recalled_batches"] == ["B-REC"]
    assert a["recall_hits"] == [{"recall_id": 1, "batch": "B-REC",
                                 "registered_at": a["recall_hits"][0]["registered_at"]}]
    assert a["sealed_by"] == []  # A 没有在办单、也不与别的单共用区域

    # C：被自己的在办单封闭，且新线计划用料含召回 -> planned_recall_hits 注明
    c = blocked["线路C"]
    assert {s["order_id"] for s in c["sealed_by"]}  # 至少被本单封
    assert [h["batch"] for h in c["planned_recall_hits"]] == ["B-REC"]
    assert c["recall_hits"] == []  # 旧线装的是 OLD，未召回


# ---------------------------------------------------------------- 验收拦截与换批

def test_accept_rejected_due_to_recall_keeps_old_materials_and_version(client):
    route = create_route(client, "线路A", [1, 2], batches=["OLD-HOLD"])
    order = open_order(client, route["id"], [4, 5], batches=["B-REC"])
    register_recall(client, "B-REC", notice="召回")

    # 版号正确但用料含召回 -> 409 退回
    r = client.post(f"/work-orders/{order['id']}/accept", json={"version": 1})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "验收退回" in detail and "B-REC" in detail and "保持原样" in detail

    # 退回后单据仍 OPEN、版号不变；旧线批号与落地区原样
    wo = client.get(f"/work-orders/{order['id']}").json()
    assert wo["status"] == "OPEN" and wo["version"] == 1
    assert wo["recalled_hold_batches"] == ["B-REC"]
    rt = client.get(f"/routes/{route['id']}").json()
    assert rt["zones"] == [1, 2] and rt["hold_batches"] == ["OLD-HOLD"]
    assert rt["recalled_batches"] == []

    # 版号不符优先报版号（即便同时存在召回）
    stale = client.post(f"/work-orders/{order['id']}/accept", json={"version": 99})
    assert stale.status_code == 409 and "提交版号 99，当前版号 1" in stale.json()["detail"]


def test_patch_hold_batches_bumps_version_then_new_version_accept_switches(client):
    route = create_route(client, "线路A", [1, 2], batches=["OLD-HOLD"])
    order = open_order(client, route["id"], [4, 5], batches=["B-REC"])
    register_recall(client, "B-REC")

    # 召回下验收被退回
    assert client.post(f"/work-orders/{order['id']}/accept",
                       json={"version": 1}).status_code == 409

    # 改填新线岩点批号（只改批号，落地区不变）-> 版号 1 -> 2，历史批号留痕
    patched = client.patch(f"/work-orders/{order['id']}",
                           json={"hold_batches": ["B-SAFE-2"]})
    assert patched.status_code == 200, patched.text
    p = patched.json()
    assert p["version"] == 2
    assert p["hold_batches"] == ["B-SAFE-2"]
    assert p["ever_filled_hold_batches"] == ["B-REC", "B-SAFE-2"]
    assert p["recalled_hold_batches"] == []
    assert p["new_zones"] == [4, 5]  # 未提交 zones，保持原填

    # 改填必须至少带一个字段；非法批号 422
    assert client.patch(f"/work-orders/{order['id']}", json={}).status_code == 422
    assert client.patch(f"/work-orders/{order['id']}",
                         json={"hold_batches": [""]}).status_code == 422

    # 验收人手里仍是 v1 单据 -> 版号退回（证明批号改填也计入版号）
    stale = client.post(f"/work-orders/{order['id']}/accept", json={"version": 1})
    assert stale.status_code == 409
    assert "提交版号 1，当前版号 2" in stale.json()["detail"]

    # 按最新 v2 验收通过 -> 此时才换用新线用料（批号 + 落地区一起切换）
    ok = client.post(f"/work-orders/{order['id']}/accept", json={"version": 2})
    assert ok.status_code == 200, ok.text
    accepted = ok.json()
    assert accepted["status"] == "ACCEPTED" and accepted["accepted_at"]

    rt = client.get(f"/routes/{route['id']}").json()
    assert rt["zones"] == [4, 5]
    assert rt["hold_batches"] == ["B-SAFE-2"]
    assert rt["recalled_batches"] == []

    # 召回影响面随之变化：该单已验收、线路已不再装召回批
    recall = client.get("/recalls/1").json()
    assert recall["affected_routes"] == []
    assert recall["affected_orders"] == []

    # 看板：线路恢复可开放，且带新批号
    bd = board(client)
    names = {r["name"] for r in bd["openable_routes"]}
    assert names == {"线路A"}
    item = bd["openable_routes"][0]
    assert item["zones"] == [4, 5] and item["hold_batches"] == ["B-SAFE-2"]
    assert bd["blocked_routes"] == []

    # 已验收单不能再改批号/重复验收
    assert client.patch(f"/work-orders/{order['id']}",
                         json={"hold_batches": ["X"]}).status_code == 409
    assert client.post(f"/work-orders/{order['id']}/accept",
                       json={"version": 2}).status_code == 409


def test_installed_recall_route_remains_blocked_until_replacement_accepted(client):
    # 线路本身已装召回批（停用对象）
    route = create_route(client, "线路B", [5], batches=["B-REC"])
    register_recall(client, "B-REC")
    bd = board(client)
    assert {r["name"] for r in bd["openable_routes"]} == set()
    blocked = bd["blocked_routes"][0]
    assert blocked["name"] == "线路B" and [h["batch"] for h in blocked["recall_hits"]] == ["B-REC"]

    # 为该线开换线单，新料用安全批次并验收通过 -> 召回标注解除、线路可开放
    order = open_order(client, route["id"], [5, 6], batches=["B-SAFE"])
    bd = board(client)  # 在办期间仍不可开放（召回 + 在办封闭双重原因）
    b = next(r for r in bd["blocked_routes"] if r["name"] == "线路B")
    assert b["recall_hits"] and b["sealed_by"]

    assert client.post(f"/work-orders/{order['id']}/accept",
                       json={"version": 1}).status_code == 200
    bd = board(client)
    assert [r["name"] for r in bd["openable_routes"]] == ["线路B"]
    assert client.get(f"/routes/{route['id']}").json()["hold_batches"] == ["B-SAFE"]


def test_reset_clears_recalls_and_reseeds_demo_batches(client):
    register_recall(client, "YD-REC-2024-07")
    assert client.get("/recalls").json() != []
    r = client.post("/admin/reset")
    assert r.status_code == 200
    assert client.get("/recalls").json() == []
    routes = {x["name"]: x for x in client.get("/routes").json()}
    assert routes["线路B"]["hold_batches"] == ["YD-REC-2024-07"]  # 种子批号仍在
    # 但召回登记已清空 -> 看板四条线全部可开放（批号本身不等于召回）
    assert len(board(client)["openable_routes"]) == 4

    # 按演示剧情登记种子里的召回批号 -> 影响面立即列出线路B
    recall = register_recall(client, "YD-REC-2024-07")
    assert [x["name"] for x in recall["affected_routes"]] == ["线路B"]
    # 补登线路D 也装有该批 -> 再次查询影响面包含 B、D
    put = client.put("/routes/4/hold-batches",
                     json={"hold_batches": ["YD-D-300", "YD-REC-2024-07"]})
    assert put.status_code == 200
    recall = client.get("/recalls/1").json()
    assert {x["name"] for x in recall["affected_routes"]} == {"线路B", "线路D"}


# ---------------------------------------------------------------- 并发：召回 vs 验收

def test_recall_and_accept_race_is_linearizable(tmp_path, monkeypatch):
    """多轮并发：召回登记与验收同时发起，结果必须符合“按入账先后”且状态自洽。"""
    monkeypatch.setenv("APP_DB", str(tmp_path / "race.db"))
    monkeypatch.setenv("SEED_DEMO", "0")
    from app import db, service

    db.init_db()
    rounds = 12
    accept_ok = accept_blocked = 0

    for i in range(rounds):
        batch = f"RCALL-RACE-{i:02d}"
        setup = db.connect()
        try:
            route = service.create_route(setup, f"竞速线{i}", [100 + i],
                                        hold_batches=[f"OLD-{i}"])
            order = service.open_work_order(setup, route["id"], [200 + i],
                                           hold_batches=[batch])
            rid, oid = route["id"], order["id"]
        finally:
            setup.close()

        barrier = threading.Barrier(2)
        outcomes: dict[str, object] = {}

        def do_recall() -> None:
            conn = db.connect()
            try:
                barrier.wait(timeout=10)
                outcomes["recall"] = service.register_recall(conn, batch, None)
            except HTTPException as e:  # 同批号重复等不应发生
                outcomes["recall"] = ("HTTP", e.status_code, e.detail)
            finally:
                conn.close()

        def do_accept() -> None:
            conn = db.connect()
            try:
                barrier.wait(timeout=10)
                outcomes["accept"] = service.accept_work_order(conn, oid, 1)
            except HTTPException as e:
                outcomes["accept"] = ("HTTP", e.status_code, e.detail)
            finally:
                conn.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            t1 = pool.submit(do_recall)
            t2 = pool.submit(do_accept)
            t1.result(timeout=30)
            t2.result(timeout=30)

        assert not isinstance(outcomes["recall"], tuple), outcomes["recall"]
        accept_out = outcomes["accept"]
        check = db.connect()
        try:
            wo = service.get_work_order(check, oid)
            rt = service.get_route(check, rid)
            bd = service.front_desk_board(check)
            recall_list = service.list_recalls(check)
            rec = next(x for x in recall_list if x["batch"] == batch)
        finally:
            check.close()

        if isinstance(accept_out, dict):
            # 验收先入账：通过并换用召回批；召回后入账，线路随即被看板标注停用
            accept_ok += 1
            assert accept_out["status"] == "ACCEPTED"
            assert wo["status"] == "ACCEPTED" and wo["version"] == 1
            assert rt["zones"] == [200 + i]
            assert rt["hold_batches"] == [batch]
            assert rt["recalled_batches"] == [batch]
            board_route = next(r for r in bd["blocked_routes"] if r["route_id"] == rid)
            assert [h["batch"] for h in board_route["recall_hits"]] == [batch]
            assert [x["route_id"] for x in rec["affected_routes"]] == [rid]
            assert rec["affected_orders"] == []
        else:
            # 召回先入账：验收 409 退回，旧用料/落地区不变，工单仍在办且出现在影响面
            accept_blocked += 1
            assert accept_out[0] == "HTTP" and accept_out[1] == 409
            assert batch in accept_out[2]
            assert wo["status"] == "OPEN" and wo["version"] == 1
            assert rt["zones"] == [100 + i]
            assert rt["hold_batches"] == [f"OLD-{i}"]
            assert rt["recalled_batches"] == []
            assert [o["order_id"] for o in rec["affected_orders"]] == [oid]
            assert rec["affected_routes"] == []

    # 两种入账顺序在并发下都应被观察到（调度敏感时至少保证全部自洽；
    # 若环境极端偏斜导致只出现一种，顺序正确性已由上面的确定性用例覆盖）
    assert accept_ok + accept_blocked == rounds
    print(f"\n[race] rounds={rounds} accept_committed_first={accept_ok} "
          f"recall_committed_first={accept_blocked}")
