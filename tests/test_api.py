"""业务规则自测：每条线一张在办单、版号乐观验收、封闭与解除范围、前台看板。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DB", str(tmp_path / "test.db"))
    monkeypatch.setenv("SEED_DEMO", "0")
    from app.main import app

    with TestClient(app) as c:
        yield c


def create_route(client: TestClient, name: str, zones: list[int]) -> dict:
    r = client.post("/routes", json={"name": name, "zones": zones})
    assert r.status_code == 201, r.text
    return r.json()


def open_order(client: TestClient, route_id: int, zones: list[int]) -> dict:
    r = client.post(f"/routes/{route_id}/work-orders", json={"zones": zones})
    assert r.status_code == 201, r.text
    return r.json()


def board(client: TestClient) -> dict:
    r = client.get("/front-desk/board")
    assert r.status_code == 200, r.text
    return r.json()


def test_route_registration_and_duplicate_name(client):
    a = create_route(client, "线路A", [1, 2])
    assert a["id"] == 1 and a["zones"] == [1, 2] and a["open_order_id"] is None
    assert create_route(client, "线路B", [3])["id"] == 2

    r = client.post("/routes", json={"name": "线路A", "zones": [9]})
    assert r.status_code == 409


@pytest.mark.parametrize("zones", [[], [0], [-1], [1, 0]])
def test_zone_validation(client, zones):
    r = client.post("/routes", json={"name": "坏线路", "zones": zones})
    assert r.status_code == 422


def test_unknown_route_and_order_404(client):
    assert client.get("/routes/999").status_code == 404
    assert client.get("/work-orders/999").status_code == 404
    assert client.post("/routes/999/work-orders", json={"zones": [1]}).status_code == 404
    assert client.post("/work-orders/999/accept", json={"version": 1}).status_code == 404


def test_one_open_order_per_route(client):
    route = create_route(client, "线路A", [1, 2])
    order = open_order(client, route["id"], [4, 5])
    assert order["version"] == 1 and order["status"] == "OPEN"

    # 同一条线再开一张在办单 -> 409
    r = client.post(f"/routes/{route['id']}/work-orders", json={"zones": [6]})
    assert r.status_code == 409

    # 线路列表应回显在办单号
    listed = client.get("/routes").json()
    assert listed[0]["open_order_id"] == order["id"]


def test_patch_bumps_version_and_keeps_all_filled_zones_sealed(client):
    route = create_route(client, "线路A", [1, 2])
    order = open_order(client, route["id"], [4, 5])

    patched = client.patch(f"/work-orders/{order['id']}", json={"zones": [4, 9]})
    assert patched.status_code == 200
    body = patched.json()
    assert body["version"] == 2                 # 版号 +1
    assert body["new_zones"] == [4, 9]          # 当前新填
    assert body["ever_filled_zones"] == [4, 5, 9]  # 填过的全部留痕
    # 封闭 = 旧线落地区 {1,2} ∪ 填过的全部 {4,5,9}
    assert body["sealed_zones"] == [1, 2, 4, 5, 9]


def test_stale_accept_is_rejected_and_current_version_accepts(client):
    route = create_route(client, "线路A", [1, 2])
    order = open_order(client, route["id"], [4, 5])

    # 按看到的 v1 验收；期间没有改单，应通过
    ok = client.post(f"/work-orders/{order['id']}/accept", json={"version": 1})
    assert ok.status_code == 200
    accepted = ok.json()
    assert accepted["status"] == "ACCEPTED" and accepted["accepted_at"]

    # 验收后线路换用新落地区
    assert client.get(f"/routes/{route['id']}").json()["zones"] == [4, 5]

    # 已验收单据不能再改填 / 重复验收
    assert client.patch(f"/work-orders/{order['id']}", json={"zones": [7]}).status_code == 409
    assert client.post(f"/work-orders/{order['id']}/accept", json={"version": 1}).status_code == 409

    # 验收后可以为该线开新单
    again = open_order(client, route["id"], [8])
    assert again["id"] == 2 and again["version"] == 1


def test_accept_with_stale_version_after_edit_is_returned(client):
    route = create_route(client, "线路A", [1, 2])
    order = open_order(client, route["id"], [4, 5])
    client.patch(f"/work-orders/{order['id']}", json={"zones": [4, 9]})  # v1 -> v2

    # 前台/验收人手里还是 v1 的单据 -> 退回
    stale = client.post(f"/work-orders/{order['id']}/accept", json={"version": 1})
    assert stale.status_code == 409
    assert "版号 1" in stale.json()["detail"] and "当前版号 2" in stale.json()["detail"]

    # 旧版验收被退回后，线路落地区尚未切换
    assert client.get(f"/routes/{route['id']}").json()["zones"] == [1, 2]

    # 按最新 v2 验收通过
    ok = client.post(f"/work-orders/{order['id']}/accept", json={"version": 2})
    assert ok.status_code == 200
    assert client.get(f"/routes/{route['id']}").json()["zones"] == [4, 9]


def test_board_two_orders_share_zone_and_only_own_seal_released(client):
    # A{1,2} 与 B{2,3} 共用旧落地区 2；D{5}
    a = create_route(client, "线路A", [1, 2])
    b = create_route(client, "线路B", [2, 3])
    c = create_route(client, "线路C", [7, 8])
    d = create_route(client, "线路D", [5])

    # 两单的新填区域共用 5：单1 填 {4,5}，单2 填 {5,6}
    o1 = open_order(client, a["id"], [4, 5])
    o2 = open_order(client, b["id"], [5, 6])

    bd = board(client)
    openable_names = {r["name"] for r in bd["openable_routes"]}
    assert openable_names == {"线路C"}  # 只有 C 无任何封闭

    blocked = {r["name"]: r for r in bd["blocked_routes"]}
    # A 被单1（自身旧区 1,2）和单2（B 的旧区 2）封闭
    a_sources = {(s["order_id"], tuple(s["overlap_zones"])) for s in blocked["线路A"]["sealed_by"]}
    assert (o1["id"], (1, 2)) in a_sources
    assert (o2["id"], (2,)) in a_sources
    # B 被单1（经区域 2）和单2（自身旧区 2,3）封闭
    b_sources = {(s["order_id"], tuple(s["overlap_zones"])) for s in blocked["线路B"]["sealed_by"]}
    assert (o1["id"], (2,)) in b_sources
    assert (o2["id"], (2, 3)) in b_sources
    # D 的落地区 5 同时被两单的填区封闭
    d_sources = {s["order_id"]: s["overlap_zones"] for s in blocked["线路D"]["sealed_by"]}
    assert d_sources == {o1["id"]: [5], o2["id"]: [5]}

    # 单1 改填并按新版号验收通过（模拟完整流程，含一次旧版退回）
    client.patch(f"/work-orders/{o1['id']}", json={"zones": [4, 9]})
    assert client.post(f"/work-orders/{o1['id']}/accept", json={"version": 1}).status_code == 409
    assert client.post(f"/work-orders/{o1['id']}/accept", json={"version": 2}).status_code == 200

    bd = board(client)
    openable = {r["name"]: r["zones"] for r in bd["openable_routes"]}
    # A 已换用新落地区 {4,9} 且本单封闭解除 -> 可开放
    assert openable["线路A"] == [4, 9]
    assert "线路C" in openable

    blocked = {r["name"]: r for r in bd["blocked_routes"]}
    # B 仍被单2 封闭；单1 的封闭已全部解除
    assert {s["order_id"] for s in blocked["线路B"]["sealed_by"]} == {o2["id"]}
    # D 仍被单2 经共用区 5 封闭 —— 只解除本单的封闭
    assert [s["order_id"] for s in blocked["线路D"]["sealed_by"]] == [o2["id"]]

    # 单2 验收后，全部线路可开放
    assert client.post(f"/work-orders/{o2['id']}/accept", json={"version": 1}).status_code == 200
    names = {r["name"] for r in board(client)["openable_routes"]}
    assert names == {"线路A", "线路B", "线路C", "线路D"}
    # B 已换用单2 的新落地区 {5,6}
    assert client.get(f"/routes/{b['id']}").json()["zones"] == [5, 6]


def test_board_is_snapshot_consistent_shape(client):
    create_route(client, "线路A", [1])
    bd = board(client)
    assert set(bd.keys()) == {"generated_at", "openable_routes", "blocked_routes"}
    assert bd["openable_routes"][0]["zones"] == [1]
    assert bd["blocked_routes"] == []


def test_demo_reset_endpoint(client):
    create_route(client, "线路X", [1])
    open_order(client, 1, [2])
    r = client.post("/admin/reset")
    assert r.status_code == 200
    # 重置后演示种子在 SEED_DEMO=0 下不会自动补，但 reset 本身会写入演示线路
    routes = client.get("/routes").json()
    assert [x["name"] for x in routes] == ["线路A", "线路B", "线路C", "线路D"]
    assert client.get("/work-orders").json() == []
