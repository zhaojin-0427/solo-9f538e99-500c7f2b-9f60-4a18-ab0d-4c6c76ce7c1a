"""SQLite 连接与事务工具。

- 每个请求一条连接（FastAPI 依赖注入），WAL 模式 + busy_timeout 支持并发读写。
- 写操作用 BEGIN IMMEDIATE 串行化；前台查询用普通读事务，
  在 WAL 下读到的是同一已提交状态的快照。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS routes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

-- 线路当前使用的落地区（验收通过后被换成本单新填的区域）
CREATE TABLE IF NOT EXISTS route_zones (
    route_id INTEGER NOT NULL REFERENCES routes(id) ON DELETE CASCADE,
    zone     INTEGER NOT NULL,
    PRIMARY KEY (route_id, zone)
);

CREATE TABLE IF NOT EXISTS work_orders (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    route_id    INTEGER NOT NULL REFERENCES routes(id),
    status      TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'ACCEPTED')),
    version     INTEGER NOT NULL DEFAULT 1,   -- 单据版号：每次改填 +1，验收按所见版号提交
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    accepted_at TEXT
);

-- 每条线只开一张在办单（部分唯一索引，并发下也由数据库兜底）
CREATE UNIQUE INDEX IF NOT EXISTS uq_open_order_per_route
    ON work_orders(route_id) WHERE status = 'OPEN';

-- 本单“填过的全部区域”（含改填历史），在办期间一直封闭
CREATE TABLE IF NOT EXISTS order_zones (
    order_id INTEGER NOT NULL REFERENCES work_orders(id) ON DELETE CASCADE,
    zone     INTEGER NOT NULL,
    PRIMARY KEY (order_id, zone)
);

-- 本单当前有效的新线落地区（验收通过后换给线路）
CREATE TABLE IF NOT EXISTS order_current_zones (
    order_id INTEGER NOT NULL REFERENCES work_orders(id) ON DELETE CASCADE,
    zone     INTEGER NOT NULL,
    PRIMARY KEY (order_id, zone)
);

-- 岩点批次召回登记：一个召回批号一条通知；登记时间即“入账”时间。
-- 召回本身不直接改线路/工单状态，停用与验收拦截均由查询/验收事务派生。
CREATE TABLE IF NOT EXISTS recalls (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    batch         TEXT NOT NULL UNIQUE,          -- 被召回的岩点批号
    notice        TEXT,                           -- 召回通知内容/原因（可选）
    registered_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

-- 线路当前【已装】岩点批号（允许补登；验收通过后随新线用料整体替换）
CREATE TABLE IF NOT EXISTS route_hold_batches (
    route_id INTEGER NOT NULL REFERENCES routes(id) ON DELETE CASCADE,
    batch    TEXT NOT NULL,
    PRIMARY KEY (route_id, batch)
);
CREATE INDEX IF NOT EXISTS idx_route_hold_batch ON route_hold_batches(batch);

-- 工单当前有效的【新线用料】岩点批号（换线单另填；验收通过后换给线路）
CREATE TABLE IF NOT EXISTS order_current_hold_batches (
    order_id INTEGER NOT NULL REFERENCES work_orders(id) ON DELETE CASCADE,
    batch    TEXT NOT NULL,
    PRIMARY KEY (order_id, batch)
);
CREATE INDEX IF NOT EXISTS idx_order_current_hold_batch
    ON order_current_hold_batches(batch);

-- 工单历次填过的岩点批号（改填留痕，与单据版号一起演进）
CREATE TABLE IF NOT EXISTS order_hold_batches (
    order_id INTEGER NOT NULL REFERENCES work_orders(id) ON DELETE CASCADE,
    batch    TEXT NOT NULL,
    PRIMARY KEY (order_id, batch)
);
"""


def db_path() -> str:
    return os.environ.get("APP_DB", "/data/app.db")


def connect() -> sqlite3.Connection:
    # check_same_thread=False：连接由单个请求独占，但 FastAPI 线程池里
    # 依赖注入与端点可能不在同一线程。
    conn = sqlite3.connect(db_path(), timeout=10, isolation_level=None,
                           check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection, immediate: bool = True) -> Iterator[sqlite3.Connection]:
    """显式事务：immediate=True 用于写（BEGIN IMMEDIATE），False 用于一致性读快照。"""
    conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def init_db() -> None:
    path = db_path()
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    conn = connect()
    try:
        conn.execute("PRAGMA journal_mode = WAL")  # 持久设置，读写不互堵
        conn.executescript(SCHEMA)
    finally:
        conn.close()
