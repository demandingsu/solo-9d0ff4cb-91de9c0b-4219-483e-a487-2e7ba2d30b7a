"""SQLite 持久化层。

每个工单（work_order）保存原串珠色；珠段（segment）分两种生命周期：

* ``pending`` 未接：可更正珠色、可移除；
* ``connected`` 已接：按登记时的位置与朝向固定保留，成为后续分析的障碍位。

分析快照（analyses）是**有界缓存**而非无限累积的日志：

* 每行带 ``fingerprint``（生成该分析时工单状态的散列），只有与当前工单
  状态相符的缓存才会被复用，其余视为已过期；
* 全表分析正文的总字节数不超过 ``ANALYSIS_MAX_TOTAL_BYTES``（可用环境变量
  ``NECKLACE_ANALYSIS_MAX_TOTAL_BYTES`` 配置），旧库中已有的分析也计入；
  写入新分析前按"最旧先淘汰"腾空间，单份超过上限的分析不落库，只随请求返回。
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator, Optional

DB_PATH = os.environ.get("NECKLACE_DB", "/data/necklace.db")

# analyses 表分析正文（payload）允许占用的总字节上限，可用环境变量覆盖
ANALYSIS_MAX_TOTAL_BYTES = int(
    os.environ.get("NECKLACE_ANALYSIS_MAX_TOTAL_BYTES", str(1024 * 1024))
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS work_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    base_colors TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',          -- open | completed
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_order_id INTEGER NOT NULL REFERENCES work_orders(id),
    label TEXT NOT NULL,
    colors TEXT NOT NULL,                         -- JSON 数组，记号端起
    state TEXT NOT NULL DEFAULT 'pending',        -- pending | connected | removed
    connected_start INTEGER,
    connected_end INTEGER,
    connected_orientation TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(work_order_id, label)
);

CREATE TABLE IF NOT EXISTS analyses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_order_id INTEGER NOT NULL REFERENCES work_orders(id),
    fingerprint TEXT,                           -- 生成时工单状态散列；NULL 为旧库遗留
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS corrections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_order_id INTEGER NOT NULL REFERENCES work_orders(id),
    segment_label TEXT NOT NULL,
    action TEXT NOT NULL,                        -- correct | remove | rollback
    old_colors TEXT,
    new_colors TEXT,
    note TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    path = db_path or DB_PATH
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _migrate_analyses(conn: sqlite3.Connection) -> None:
    """旧库兼容：为 analyses 表补上 fingerprint 列（旧行保持 NULL，视为已过期）。"""
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(analyses)")
    }
    if "fingerprint" not in columns:
        conn.execute("ALTER TABLE analyses ADD COLUMN fingerprint TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_analyses_wo_fp "
        "ON analyses (work_order_id, fingerprint)"
    )


def init_db(db_path: Optional[str] = None) -> None:
    with connect(db_path) as conn:
        conn.executescript(SCHEMA)
        _migrate_analyses(conn)
        # 旧库中已有的分析同样计入总字节上限，超量时先淘汰最旧的
        enforce_analysis_budget(conn)


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 分析缓存：总字节上限与淘汰
# --------------------------------------------------------------------------- #
def payload_bytes(payload_text: str) -> int:
    """分析正文的 UTF-8 字节数（上限按字节计）。"""
    return len(payload_text.encode("utf-8"))


def analyses_total_bytes(conn: sqlite3.Connection) -> int:
    """analyses 表当前全部正文字节数（含旧库遗留行）。"""
    row = conn.execute(
        "SELECT COALESCE(SUM(LENGTH(CAST(payload AS BLOB))), 0) AS total "
        "FROM analyses"
    ).fetchone()
    return int(row["total"])


def enforce_analysis_budget(conn: sqlite3.Connection, reserve_bytes: int = 0) -> None:
    """淘汰最旧的分析，直到 现有总字节 + reserve_bytes 不超过上限。"""
    cap = max(0, ANALYSIS_MAX_TOTAL_BYTES)
    total = analyses_total_bytes(conn)
    if total + reserve_bytes <= cap:
        return
    rows = conn.execute(
        "SELECT id, LENGTH(CAST(payload AS BLOB)) AS size "
        "FROM analyses ORDER BY id ASC"
    ).fetchall()
    for row in rows:
        if total + reserve_bytes <= cap:
            break
        conn.execute("DELETE FROM analyses WHERE id = ?", (row["id"],))
        total -= row["size"]


def insert_analysis(
    conn: sqlite3.Connection,
    work_order_id: int,
    fingerprint: str,
    payload_text: str,
) -> bool:
    """保存一份分析；单份超过总上限时不落库（只随请求返回），返回是否已保存。"""
    size = payload_bytes(payload_text)
    if size > max(0, ANALYSIS_MAX_TOTAL_BYTES):
        return False
    enforce_analysis_budget(conn, reserve_bytes=size)
    conn.execute(
        "INSERT INTO analyses (work_order_id, fingerprint, payload) "
        "VALUES (?, ?, ?)",
        (work_order_id, fingerprint, payload_text),
    )
    return True


# --------------------------------------------------------------------------- #
# 序列化辅助
# --------------------------------------------------------------------------- #
def dump_colors(colors: list[str]) -> str:
    return json.dumps(colors, ensure_ascii=False)


def load_colors(raw: str) -> list[str]:
    return json.loads(raw)


def row_to_work_order(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "base_colors": load_colors(row["base_colors"]),
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def row_to_segment(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "work_order_id": row["work_order_id"],
        "label": row["label"],
        "colors": load_colors(row["colors"]),
        "state": row["state"],
        "connected_start": row["connected_start"],
        "connected_end": row["connected_end"],
        "connected_orientation": row["connected_orientation"],
        "updated_at": row["updated_at"],
    }
