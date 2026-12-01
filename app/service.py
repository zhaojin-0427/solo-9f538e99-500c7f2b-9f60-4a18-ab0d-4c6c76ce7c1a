"""业务逻辑：线路登记、岩点批号补登、召回登记、工单（开工/改填/验收）、前台看板。

两条“不可开放/不可验收”规则（全部派生自同一已提交状态，无需额外状态机）：

1. 落地区封闭：一张 OPEN 工单封闭的区域 = 本线路当前落地区（旧线）
   ∪ 本单填过的全部区域（改填只增不丢）。验收通过后工单不再 OPEN，本单封闭解除。
2. 岩点召回停用：
   - 线路【当前已装批号 route_hold_batches】命中任一已登记召回 -> 线路停用、看板不可开放；
   - 在办单【当前新线用料 order_current_hold_batches】命中召回 -> 验收事务内 409 退回，
     旧线岩点批号与落地区保持原样；改填其他批次（版号 +1）并按最新版号验收通过后，
     才在同一验收事务内把线路批号与落地区整体换为新线用料。

并发语义：所有写操作都在 BEGIN IMMEDIATE 事务内串行“入账”；召回登记与验收并发时，
以提交先后为准——验收事务在写锁内读到的召回集合就是其入账时刻的已提交状态。
所有查询都在单个 BEGIN 读事务（WAL 快照）内完成，一次查询只看一份已提交状态。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from fastapi import HTTPException

from . import db


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# ---------------------------------------------------------------- 查询辅助

def _route_zones(conn: sqlite3.Connection, route_id: int) -> list[int]:
    rows = conn.execute(
        "SELECT zone FROM route_zones WHERE route_id = ? ORDER BY zone", (route_id,)
    ).fetchall()
    return [r["zone"] for r in rows]


def _route_hold_batches(conn: sqlite3.Connection, route_id: int) -> list[str]:
    rows = conn.execute(
        "SELECT batch FROM route_hold_batches WHERE route_id = ? ORDER BY batch",
        (route_id,),
    ).fetchall()
    return [r["batch"] for r in rows]


def _order_current_batches(conn: sqlite3.Connection, order_id: int) -> list[str]:
    rows = conn.execute(
        "SELECT batch FROM order_current_hold_batches WHERE order_id = ? ORDER BY batch",
        (order_id,),
    ).fetchall()
    return [r["batch"] for r in rows]


def _order_ever_batches(conn: sqlite3.Connection, order_id: int) -> list[str]:
    rows = conn.execute(
        "SELECT batch FROM order_hold_batches WHERE order_id = ? ORDER BY batch",
        (order_id,),
    ).fetchall()
    return [r["batch"] for r in rows]


def _recall_by_batch(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    """当前全部召回登记，按批号索引（recalls.batch 有 UNIQUE 约束）。"""
    rows = conn.execute("SELECT * FROM recalls").fetchall()
    return {r["batch"]: r for r in rows}


def _recall_hit(row: sqlite3.Row) -> dict:
    return {
        "recall_id": row["id"],
        "batch": row["batch"],
        "registered_at": row["registered_at"],
    }


def _open_order_id(conn: sqlite3.Connection, route_id: int) -> int | None:
    row = conn.execute(
        "SELECT id FROM work_orders WHERE route_id = ? AND status = 'OPEN'", (route_id,)
    ).fetchone()
    return row["id"] if row else None


def _route_out(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    batches = _route_hold_batches(conn, row["id"])
    recalls = _recall_by_batch(conn)
    return {
        "id": row["id"],
        "name": row["name"],
        "zones": _route_zones(conn, row["id"]),
        "hold_batches": batches,
        "recalled_batches": [b for b in batches if b in recalls],
        "open_order_id": _open_order_id(conn, row["id"]),
        "created_at": row["created_at"],
    }


def _get_route_or_404(conn: sqlite3.Connection, route_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM routes WHERE id = ?", (route_id,)).fetchone()
    if row is None:
        raise HTTPException(404, f"线路 {route_id} 不存在")
    return row


def _get_order_or_404(conn: sqlite3.Connection, order_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM work_orders WHERE id = ?", (order_id,)).fetchone()
    if row is None:
        raise HTTPException(404, f"工单 {order_id} 不存在")
    return row


def _order_out(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    oid = row["id"]
    new_zones = [r["zone"] for r in conn.execute(
        "SELECT zone FROM order_current_zones WHERE order_id = ? ORDER BY zone", (oid,))]
    ever = [r["zone"] for r in conn.execute(
        "SELECT zone FROM order_zones WHERE order_id = ? ORDER BY zone", (oid,))]
    sealed: list[int] = []
    if row["status"] == "OPEN":
        sealed = sorted(set(_route_zones(conn, row["route_id"])) | set(ever))
    new_batches = _order_current_batches(conn, oid)
    ever_batches = _order_ever_batches(conn, oid)
    recalls = _recall_by_batch(conn)
    route_name = conn.execute(
        "SELECT name FROM routes WHERE id = ?", (row["route_id"],)).fetchone()["name"]
    return {
        "id": oid,
        "route_id": row["route_id"],
        "route_name": route_name,
        "status": row["status"],
        "version": row["version"],
        "new_zones": new_zones,
        "ever_filled_zones": ever,
        "sealed_zones": sealed,
        "hold_batches": new_batches,
        "ever_filled_hold_batches": ever_batches,
        "recalled_hold_batches": [b for b in new_batches if b in recalls],
        "created_at": row["created_at"],
        "accepted_at": row["accepted_at"],
    }


# ---------------------------------------------------------------- 线路

def create_route(conn: sqlite3.Connection, name: str, zones: list[int],
                 hold_batches: list[str] | None = None) -> dict:
    """登记线路及其落地区编号（可同时登记现用岩点批号）。"""
    hold_batches = hold_batches or []
    with db.transaction(conn):
        try:
            cur = conn.execute("INSERT INTO routes (name) VALUES (?)", (name.strip(),))
        except sqlite3.IntegrityError:
            raise HTTPException(409, f"线路名称已存在：{name}")
        rid = cur.lastrowid
        conn.executemany(
            "INSERT INTO route_zones (route_id, zone) VALUES (?, ?)",
            [(rid, z) for z in zones],
        )
        conn.executemany(
            "INSERT INTO route_hold_batches (route_id, batch) VALUES (?, ?)",
            [(rid, b) for b in hold_batches],
        )
        row = conn.execute("SELECT * FROM routes WHERE id = ?", (rid,)).fetchone()
        return _route_out(conn, row)


def list_routes(conn: sqlite3.Connection) -> list[dict]:
    with db.transaction(conn, immediate=False):
        rows = conn.execute("SELECT * FROM routes ORDER BY id").fetchall()
        return [_route_out(conn, r) for r in rows]


def get_route(conn: sqlite3.Connection, route_id: int) -> dict:
    with db.transaction(conn, immediate=False):
        return _route_out(conn, _get_route_or_404(conn, route_id))


def register_route_hold_batches(conn: sqlite3.Connection, route_id: int,
                                batches: list[str]) -> dict:
    """补登/更正线路当前已装的岩点批号：整体替换（只记录物理现状，不触发换线）。"""
    with db.transaction(conn):
        _get_route_or_404(conn, route_id)
        conn.execute("DELETE FROM route_hold_batches WHERE route_id = ?", (route_id,))
        conn.executemany(
            "INSERT INTO route_hold_batches (route_id, batch) VALUES (?, ?)",
            [(route_id, b) for b in batches],
        )
        row = conn.execute("SELECT * FROM routes WHERE id = ?", (route_id,)).fetchone()
        return _route_out(conn, row)


# ---------------------------------------------------------------- 召回登记与影响面

def _recall_out(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    batch = row["batch"]
    affected_routes: list[dict] = []
    route_rows = conn.execute(
        "SELECT r.* FROM routes r "
        "JOIN route_hold_batches rh ON rh.route_id = r.id "
        "WHERE rh.batch = ? ORDER BY r.id",
        (batch,),
    ).fetchall()
    for r in route_rows:
        batches = _route_hold_batches(conn, r["id"])
        affected_routes.append({
            "route_id": r["id"],
            "name": r["name"],
            "zones": _route_zones(conn, r["id"]),
            "hold_batches": batches,
            "matched_batches": [b for b in batches if b == batch],
        })

    affected_orders: list[dict] = []
    order_rows = conn.execute(
        "SELECT wo.*, r.name AS route_name FROM work_orders wo "
        "JOIN routes r ON r.id = wo.route_id "
        "JOIN order_current_hold_batches oc ON oc.order_id = wo.id "
        "WHERE wo.status = 'OPEN' AND oc.batch = ? ORDER BY wo.id",
        (batch,),
    ).fetchall()
    for o in order_rows:
        current_batches = _order_current_batches(conn, o["id"])
        affected_orders.append({
            "order_id": o["id"],
            "route_id": o["route_id"],
            "route_name": o["route_name"],
            "status": o["status"],
            "version": o["version"],
            "new_hold_batches": current_batches,
            "matched_batches": [b for b in current_batches if b == batch],
        })

    return {
        "id": row["id"],
        "batch": row["batch"],
        "notice": row["notice"],
        "registered_at": row["registered_at"],
        "affected_routes": affected_routes,
        "affected_orders": affected_orders,
    }


def register_recall(conn: sqlite3.Connection, batch: str, notice: str | None) -> dict:
    """登记召回批号（入账），同一事务内算出当前影响面：仍装该批的线路 + 计划用该批的在办单。"""
    batch = batch.strip()
    if isinstance(notice, str):
        notice = notice.strip() or None
    with db.transaction(conn):
        try:
            cur = conn.execute(
                "INSERT INTO recalls (batch, notice) VALUES (?, ?)", (batch, notice))
        except sqlite3.IntegrityError:
            raise HTTPException(409, f"召回批号 {batch} 已登记，不能重复登记")
        row = conn.execute("SELECT * FROM recalls WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _recall_out(conn, row)


def list_recalls(conn: sqlite3.Connection) -> list[dict]:
    with db.transaction(conn, immediate=False):
        rows = conn.execute("SELECT * FROM recalls ORDER BY id").fetchall()
        return [_recall_out(conn, r) for r in rows]


def get_recall(conn: sqlite3.Connection, recall_id: int) -> dict:
    with db.transaction(conn, immediate=False):
        row = conn.execute("SELECT * FROM recalls WHERE id = ?", (recall_id,)).fetchone()
        if row is None:
            raise HTTPException(404, f"召回登记 #{recall_id} 不存在")
        return _recall_out(conn, row)


# ---------------------------------------------------------------- 工单

def open_work_order(conn: sqlite3.Connection, route_id: int, zones: list[int],
                    hold_batches: list[str] | None = None) -> dict:
    """开工：每条线只开一张在办单，开工时填新线落地区与新线岩点批号。"""
    hold_batches = hold_batches or []
    with db.transaction(conn):
        _get_route_or_404(conn, route_id)
        try:
            cur = conn.execute("INSERT INTO work_orders (route_id) VALUES (?)", (route_id,))
        except sqlite3.IntegrityError:
            raise HTTPException(409, f"线路 {route_id} 已有在办单，每条线只开一张在办单")
        oid = cur.lastrowid
        conn.executemany(
            "INSERT INTO order_current_zones (order_id, zone) VALUES (?, ?)",
            [(oid, z) for z in zones],
        )
        conn.executemany(
            "INSERT OR IGNORE INTO order_zones (order_id, zone) VALUES (?, ?)",
            [(oid, z) for z in zones],
        )
        conn.executemany(
            "INSERT INTO order_current_hold_batches (order_id, batch) VALUES (?, ?)",
            [(oid, b) for b in hold_batches],
        )
        conn.executemany(
            "INSERT OR IGNORE INTO order_hold_batches (order_id, batch) VALUES (?, ?)",
            [(oid, b) for b in hold_batches],
        )
        row = conn.execute("SELECT * FROM work_orders WHERE id = ?", (oid,)).fetchone()
        return _order_out(conn, row)


def list_work_orders(conn: sqlite3.Connection) -> list[dict]:
    with db.transaction(conn, immediate=False):
        rows = conn.execute("SELECT * FROM work_orders ORDER BY id").fetchall()
        return [_order_out(conn, r) for r in rows]


def get_work_order(conn: sqlite3.Connection, order_id: int) -> dict:
    with db.transaction(conn, immediate=False):
        return _order_out(conn, _get_order_or_404(conn, order_id))


def update_work_order_zones(conn: sqlite3.Connection, order_id: int,
                             zones: list[int]) -> dict:
    """旧入口：仅改填落地区（版号 +1）。"""
    return update_work_order(conn, order_id, zones=zones)


def update_work_order(conn: sqlite3.Connection, order_id: int,
                      zones: list[int] | None = None,
                      hold_batches: list[str] | None = None) -> dict:
    """改填新线用料（落地区和/或岩点批号）：整体替换当前值，历史留痕，版号 +1。

    与落地区一样，改填岩点批号也计入单据版号——验收人必须按最新版号提交。
    """
    with db.transaction(conn):
        row = _get_order_or_404(conn, order_id)
        if row["status"] != "OPEN":
            raise HTTPException(409, f"工单 {order_id} 已验收，不能改填")
        if zones is not None:
            conn.execute("DELETE FROM order_current_zones WHERE order_id = ?", (order_id,))
            conn.executemany(
                "INSERT INTO order_current_zones (order_id, zone) VALUES (?, ?)",
                [(order_id, z) for z in zones],
            )
            conn.executemany(
                "INSERT OR IGNORE INTO order_zones (order_id, zone) VALUES (?, ?)",
                [(order_id, z) for z in zones],
            )
        if hold_batches is not None:
            conn.execute(
                "DELETE FROM order_current_hold_batches WHERE order_id = ?", (order_id,))
            conn.executemany(
                "INSERT INTO order_current_hold_batches (order_id, batch) VALUES (?, ?)",
                [(order_id, b) for b in hold_batches],
            )
            conn.executemany(
                "INSERT OR IGNORE INTO order_hold_batches (order_id, batch) VALUES (?, ?)",
                [(order_id, b) for b in hold_batches],
            )
        conn.execute(
            "UPDATE work_orders SET version = version + 1 WHERE id = ?", (order_id,))
        row = conn.execute("SELECT * FROM work_orders WHERE id = ?", (order_id,)).fetchone()
        return _order_out(conn, row)


def accept_work_order(conn: sqlite3.Connection, order_id: int, version: int) -> dict:
    """验收：版号校验 -> 召回批次校验 -> 事务内换用新线用料（落地区 + 岩点批号）。

    任一校验失败都抛 409 并回滚：旧线落地区与现用岩点批号保持原样，工单仍 OPEN。
    召回校验读的是本写事务拿到写锁后的已提交召回集合，因此与并发召回按入账先后生效。
    """
    with db.transaction(conn):
        row = _get_order_or_404(conn, order_id)
        if row["status"] != "OPEN":
            raise HTTPException(409, f"工单 {order_id} 已验收，不能重复验收")
        if row["version"] != version:
            raise HTTPException(
                409,
                f"单据已改，验收退回：提交版号 {version}，当前版号 {row['version']}，"
                "请按最新单据重新验收",
            )

        zones = [r["zone"] for r in conn.execute(
            "SELECT zone FROM order_current_zones WHERE order_id = ? ORDER BY zone",
            (order_id,))]
        batches = _order_current_batches(conn, order_id)

        recalls = _recall_by_batch(conn)
        hits = [(b, recalls[b]) for b in batches if b in recalls]
        if hits:
            labels = "、".join(f"{b}（召回登记 #{r['id']}）" for b, r in hits)
            raise HTTPException(
                409,
                f"验收退回：新线用料仍含召回批号 {labels}；请改填其他岩点批次"
                "（改填计入单据版号）后按最新版号重新验收。退回期间旧线岩点批号与"
                "落地区保持原样",
            )

        # 验收通过：换用新线的落地区
        conn.execute("DELETE FROM route_zones WHERE route_id = ?", (row["route_id"],))
        conn.executemany(
            "INSERT INTO route_zones (route_id, zone) VALUES (?, ?)",
            [(row["route_id"], z) for z in zones],
        )
        # 验收通过：换用新线的岩点用料（旧线批号此时才被替换）
        conn.execute(
            "DELETE FROM route_hold_batches WHERE route_id = ?", (row["route_id"],))
        conn.executemany(
            "INSERT INTO route_hold_batches (route_id, batch) VALUES (?, ?)",
            [(row["route_id"], b) for b in batches],
        )
        # 单据变为 ACCEPTED 后不再是 OPEN，本单的封闭随之解除（其他在办单不受影响）
        conn.execute(
            "UPDATE work_orders SET status = 'ACCEPTED', accepted_at = ? WHERE id = ?",
            (_now(), order_id),
        )
        row = conn.execute("SELECT * FROM work_orders WHERE id = ?", (order_id,)).fetchone()
        return _order_out(conn, row)


# ---------------------------------------------------------------- 前台开闭查询

def front_desk_board(conn: sqlite3.Connection) -> dict:
    """按同一已提交状态（单个读事务快照）列出可开放线路，注明封闭来源与召回批号。

    线路可开放 ⇔ 没有任何在办单经落地区封闭它，且其【已装岩点批号】不含已登记召回。
    """
    with db.transaction(conn, immediate=False):
        recalls = _recall_by_batch(conn)
        routes = conn.execute("SELECT * FROM routes ORDER BY id").fetchall()
        route_zones = {r["id"]: _route_zones(conn, r["id"]) for r in routes}
        route_batches = {r["id"]: _route_hold_batches(conn, r["id"]) for r in routes}
        orders = conn.execute(
            "SELECT wo.*, r.name AS route_name FROM work_orders wo "
            "JOIN routes r ON r.id = wo.route_id "
            "WHERE wo.status = 'OPEN' ORDER BY wo.id"
        ).fetchall()

        # 每张在办单封闭的区域 = 本线路当前落地区 ∪ 本单填过的全部区域
        sealed_by_order: dict[int, set[int]] = {}
        current_batches_by_order: dict[int, list[str]] = {}
        open_order_by_route: dict[int, sqlite3.Row] = {}
        for o in orders:
            oid = o["id"]
            ever = {r["zone"] for r in conn.execute(
                "SELECT zone FROM order_zones WHERE order_id = ?", (oid,))}
            sealed_by_order[oid] = set(route_zones[o["route_id"]]) | ever
            current_batches_by_order[oid] = _order_current_batches(conn, oid)
            open_order_by_route[o["route_id"]] = o

        openable: list[dict] = []
        blocked: list[dict] = []
        for r in routes:
            rid = r["id"]
            zones = set(route_zones[rid])
            batches = route_batches[rid]

            # 已装岩点命中的召回（线路停用依据，看板须注明召回批号）
            recall_hits = [_recall_hit(recalls[b]) for b in batches if b in recalls]

            # 落地区封闭来源：对【所有】在办单求重叠（含别的线路的单经共用区封到本线）
            sealers: list[dict] = []
            for o in orders:
                overlap = sorted(zones & sealed_by_order[o["id"]])
                if overlap:
                    sealers.append({
                        "order_id": o["id"],
                        "route_id": o["route_id"],
                        "route_name": o["route_name"],
                        "overlap_zones": overlap,
                    })

            # 本线路自己的在办单：其当前计划用料命中召回时，在看板上一并注明
            planned_recall_hits: list[dict] = []
            open_order = open_order_by_route.get(rid)
            if open_order is not None:
                planned = current_batches_by_order[open_order["id"]]
                planned_recall_hits = [
                    _recall_hit(recalls[b]) for b in planned if b in recalls]

            item = {
                "route_id": rid,
                "name": r["name"],
                "zones": sorted(zones),
                "hold_batches": batches,
                "recalled_batches": [h["batch"] for h in recall_hits],
            }
            if sealers or recall_hits:
                blocked.append({
                    **item,
                    "sealed_by": sealers,
                    "recall_hits": recall_hits,
                    "planned_recall_hits": planned_recall_hits,
                    "open_order_id": open_order["id"] if open_order else None,
                })
            else:
                openable.append(item)

        return {
            "generated_at": _now(),
            "openable_routes": openable,
            "blocked_routes": blocked,
        }


# ---------------------------------------------------------------- 演示数据

# (线路名, 当前落地区, 当前已装岩点批号)
DEMO_ROUTES: list[tuple[str, list[int], list[str]]] = [
    ("线路A", [1, 2], ["YD-A-100"]),
    ("线路B", [2, 3], ["YD-REC-2024-07"]),   # 种子即装有后来被召回的批次
    ("线路C", [7, 8], ["YD-C-200"]),
    ("线路D", [5], ["YD-D-300"]),
]

DEMO_RECALL_BATCH = "YD-REC-2024-07"
DEMO_SAFE_BATCH = "YD-OK-2024-09"


def seed_demo(conn: sqlite3.Connection | None = None) -> None:
    """库为空时写入演示线路（A/B 共用落地区 2，D 独占落地区 5；B 预装召回批号）。"""
    own = conn is None
    conn = conn or db.connect()
    try:
        with db.transaction(conn):
            count = conn.execute("SELECT COUNT(*) AS c FROM routes").fetchone()["c"]
            if count == 0:
                for name, zones, batches in DEMO_ROUTES:
                    cur = conn.execute("INSERT INTO routes (name) VALUES (?)", (name,))
                    rid = cur.lastrowid
                    conn.executemany(
                        "INSERT INTO route_zones (route_id, zone) VALUES (?, ?)",
                        [(rid, z) for z in zones],
                    )
                    conn.executemany(
                        "INSERT INTO route_hold_batches (route_id, batch) VALUES (?, ?)",
                        [(rid, b) for b in batches],
                    )
    finally:
        if own:
            conn.close()


def reset_all(conn: sqlite3.Connection) -> dict:
    """清空全部数据并重新写入演示线路（仅用于演示）。"""
    with db.transaction(conn):
        for table in ("order_current_hold_batches", "order_hold_batches",
                      "order_current_zones", "order_zones", "work_orders",
                      "route_hold_batches", "route_zones", "recalls", "routes"):
            conn.execute(f"DELETE FROM {table}")
        conn.execute("DELETE FROM sqlite_sequence")  # 单号/召回号从 1 开始
    seed_demo(conn)
    return {"detail": "已重置为演示初始数据", "routes": list_routes(conn)}
