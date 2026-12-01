#!/usr/bin/env python3
"""召回剧情的端到端断言脚本（仅用标准库），对已运行的服务执行完整剧情并校验关键状态。

用法：
    python3 scripts/recall_e2e_check.py [BASE_URL]          # 确定性剧情 + 少量并发竞速
    python3 scripts/recall_e2e_check.py [BASE_URL] --race 20 # 额外跑 20 轮召回/验收并发竞速

退出码 0 表示全部断言通过。
"""
from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("--") else "http://127.0.0.1:8000"
RACE_ROUNDS = 12
if "--race" in sys.argv:
    i = sys.argv.index("--race")
    RACE_ROUNDS = int(sys.argv[i + 1])

RECALL_BATCH = "YD-REC-2024-07"
SAFE_BATCH = "YD-OK-2024-09"

checks = 0


def check(name: str, cond: bool, extra: object = None) -> None:
    global checks
    checks += 1
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {name}")
    if not cond:
        print(f"       extra: {json.dumps(extra, ensure_ascii=False)[:800]}")
        raise SystemExit(1)


def call(method: str, path: str, body: dict | None = None,
         base: str = BASE) -> tuple[int, dict | list | None]:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            return e.code, json.loads(raw)
        except json.JSONDecodeError:
            return e.code, {"raw": raw}


def main_story() -> None:
    print(f"== 确定性召回剧情 against {BASE} ==")
    st, body = call("POST", "/admin/reset")
    check("0. reset 200", st == 200, (st, body))

    st, routes = call("GET", "/routes")
    by_name = {r["name"]: r for r in routes}
    check("1. 种子线路带已装批号",
          st == 200 and by_name["线路B"]["hold_batches"] == [RECALL_BATCH]
          and by_name["线路A"]["hold_batches"] == ["YD-A-100"], routes)

    st, d = call("PUT", "/routes/4/hold-batches",
                 {"hold_batches": ["YD-D-300", RECALL_BATCH]})
    check("2. 补登线路D批号 200 且含召回批",
          st == 200 and d["hold_batches"] == ["YD-D-300", RECALL_BATCH], (st, d))

    st, board = call("GET", "/front-desk/board")
    check("3. 召回登记前四条线均可开放",
          st == 200 and len(board["openable_routes"]) == 4
          and board["blocked_routes"] == [], board)

    st, order = call("POST", "/routes/1/work-orders",
                     {"zones": [4, 5], "hold_batches": [RECALL_BATCH]})
    check("4. 线路A 开工单#1 带召回计划批 v1/201",
          st == 201 and order["id"] == 1 and order["version"] == 1
          and order["hold_batches"] == [RECALL_BATCH], (st, order))

    st, recall = call("POST", "/recalls",
                     {"batch": RECALL_BATCH, "notice": "脆裂召回"})
    check("5. 登记召回 201", st == 201 and recall["id"] == 1, (st, recall))
    aff_routes = {r["name"]: r for r in recall["affected_routes"]}
    aff_orders = recall["affected_orders"]
    check("5a. 影响面线路=B、D（仍装该批）",
          set(aff_routes) == {"线路B", "线路D"}, recall["affected_routes"])
    check("5b. 影响面在办单=#1（计划用该批，v1）",
          len(aff_orders) == 1 and aff_orders[0]["order_id"] == 1
          and aff_orders[0]["version"] == 1, aff_orders)

    st, board = call("GET", "/front-desk/board")
    open_names = {r["name"] for r in board["openable_routes"]}
    blocked = {r["name"]: r for r in board["blocked_routes"]}
    check("6. 看板仅 C 可开放", open_names == {"线路C"},
          {"open": open_names, "blocked": list(blocked)})
    check("6a. B 带已装召回标注",
          "线路B" in blocked and [h["batch"] for h in blocked["线路B"]["recall_hits"]] == [RECALL_BATCH],
          blocked.get("线路B"))
    check("6b. D 带已装召回标注且仍被工单1经共用区5封闭",
          "线路D" in blocked
          and [h["batch"] for h in blocked["线路D"]["recall_hits"]] == [RECALL_BATCH]
          and {s["order_id"] for s in blocked["线路D"]["sealed_by"]} == {1},
          blocked.get("线路D"))
    check("6c. A 被在办单封闭且计划用料命中召回",
          "线路A" in blocked and blocked["线路A"]["sealed_by"]
          and [h["batch"] for h in blocked["线路A"]["planned_recall_hits"]] == [RECALL_BATCH]
          and blocked["线路A"]["recall_hits"] == [], blocked.get("线路A"))

    st, resp = call("POST", "/work-orders/1/accept", {"version": 1})
    check("7. 召回下 v1 验收 409 退回",
          st == 409 and "验收退回" in resp["detail"] and RECALL_BATCH in resp["detail"],
          (st, resp))

    st, rt = call("GET", "/routes/1")
    check("8. 退回后 A 旧料/落地区不变",
          st == 200 and rt["zones"] == [1, 2] and rt["hold_batches"] == ["YD-A-100"], rt)
    st, wo = call("GET", "/work-orders/1")
    check("8a. 工单仍 OPEN 且版号仍为 1",
          wo["status"] == "OPEN" and wo["version"] == 1, wo)

    st, patched = call("PATCH", "/work-orders/1", {"hold_batches": [SAFE_BATCH]})
    check("9. 改填安全批次 200 且版号 1->2",
          st == 200 and patched["version"] == 2
          and patched["hold_batches"] == [SAFE_BATCH]
          and patched["ever_filled_hold_batches"] == [SAFE_BATCH, RECALL_BATCH]
          and patched["new_zones"] == [4, 5], (st, patched))

    st, resp = call("POST", "/work-orders/1/accept", {"version": 1})
    check("10. 旧版号 v1 验收被版号退回 409",
          st == 409 and "提交版号 1，当前版号 2" in resp["detail"], (st, resp))

    st, accepted = call("POST", "/work-orders/1/accept", {"version": 2})
    check("11. 新版号 v2 验收 200 通过",
          st == 200 and accepted["status"] == "ACCEPTED" and accepted["accepted_at"],
          (st, accepted))

    st, rt = call("GET", "/routes/1")
    check("12. 通过后 A 换用新落地区[4,5]与安全批号",
          rt["zones"] == [4, 5] and rt["hold_batches"] == [SAFE_BATCH]
          and rt["recalled_batches"] == [], rt)

    st, recall = call("GET", "/recalls/1")
    check("13. 召回影响面刷新：线路仍 B/D，在办单为空",
          st == 200 and {r["name"] for r in recall["affected_routes"]} == {"线路B", "线路D"}
          and recall["affected_orders"] == [], recall)

    st, board = call("GET", "/front-desk/board")
    open_names = {r["name"] for r in board["openable_routes"]}
    blocked = {r["name"]: r for r in board["blocked_routes"]}
    check("14. 最终看板 A、C 可开放；B、D 仅因召回 blocked",
          open_names == {"线路A", "线路C"}
          and set(blocked) == {"线路B", "线路D"}
          and all(r["sealed_by"] == [] for r in blocked.values())
          and all([h["batch"] for h in r["recall_hits"]] == [RECALL_BATCH]
                  for r in blocked.values()),
          board)
    print(f"-- 确定性剧情 {checks} 项断言全部通过 --")


def race_round(i: int) -> str:
    batch = f"RACE-LIVE-{i:03d}"
    st, route = call("POST", "/routes",
                     {"name": f"竞速线{i}-{threading.get_ident() % 100000}",
                      "zones": [900 + i], "hold_batches": [f"OLD-{i}"]})
    assert st == 201, (st, route)
    rid = route["id"]
    st, order = call("POST", f"/routes/{rid}/work-orders",
                     {"zones": [950 + i], "hold_batches": [batch]})
    assert st == 201, (st, order)
    oid = order["id"]

    results: dict[str, tuple] = {}

    def do_recall() -> None:
        results["recall"] = call("POST", "/recalls", {"batch": batch, "notice": "race"})

    def do_accept() -> None:
        results["accept"] = call("POST", f"/work-orders/{oid}/accept", {"version": 1})

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(do_recall)
        f2 = pool.submit(do_accept)
        f1.result(timeout=30)
        f2.result(timeout=30)

    rcode, _ = results["recall"]
    acode, abody = results["accept"]
    assert rcode == 201, results["recall"]

    _, wo = call("GET", f"/work-orders/{oid}")
    _, rt = call("GET", f"/routes/{rid}")
    _, rec = call("GET", "/recalls")
    rec_row = next(x for x in rec if x["batch"] == batch)

    if acode == 200:
        # 验收先入账：通过并换上召回批；召回后生效，线路应被看板标注
        assert wo["status"] == "ACCEPTED" and rt["hold_batches"] == [batch]
        assert [x["route_id"] for x in rec_row["affected_routes"]] == [rid]
        assert rec_row["affected_orders"] == []
        return "accept-first"
    assert acode == 409 and batch in abody["detail"], (acode, abody)
    # 召回先入账：验收退回，旧料不变，工单仍在办且在影响面
    assert wo["status"] == "OPEN" and wo["version"] == 1
    assert rt["zones"] == [900 + i] and rt["hold_batches"] == [f"OLD-{i}"]
    assert [o["order_id"] for o in rec_row["affected_orders"]] == [oid]
    assert rec_row["affected_routes"] == []
    return "recall-first"


def main_race(rounds: int) -> None:
    print(f"== 并发竞速：{rounds} 轮召回登记 vs 验收 (BASE={BASE}) ==")
    counts = {"accept-first": 0, "recall-first": 0}
    for i in range(rounds):
        outcome = race_round(i)
        counts[outcome] += 1
        print(f"[race {i+1:02d}/{rounds}] {outcome}")
    check(f"竞速 {rounds} 轮状态全部自洽", sum(counts.values()) == rounds, counts)
    print(f"-- 竞速完成：验收先入账 {counts['accept-first']} 轮，"
          f"召回先入账 {counts['recall-first']} 轮 --")


if __name__ == "__main__":
    # 先探活
    for _ in range(30):
        try:
            st, _ = call("GET", "/health")
            if st == 200:
                break
        except Exception:
            pass
        threading.Event().wait(0.5)
    else:
        print(f"服务不可达：{BASE}/health", file=sys.stderr)
        raise SystemExit(2)
    main_story()
    story_checks = checks
    main_race(RACE_ROUNDS)
    print(f"ALL CHECKS PASSED ({story_checks} story assertions + {RACE_ROUNDS} race rounds)")
