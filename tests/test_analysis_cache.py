"""分析缓存与总字节上限测试：

- 查建议复用与当前工单相符的缓存，不重复落库；
- 工单变更后重查按生效工单重算，状态复原时命中旧缓存；
- 全库分析正文总字节有上限，写入新分析可淘汰最旧的腾空间；
- 单份分析超限时不落库、只随请求返回，登记/更正/回退照常；
- 旧库（无 fingerprint 列）迁移后旧分析计入上限并被裁剪。
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]

BASE = ["R", "G", "B", "R", "G", "Y"]
SEGMENTS = [
    {"label": "S1", "colors": ["G", "B"]},  # 唯一位置 1-2，强制推荐
    {"label": "S2", "colors": ["R"]},       # 多解
]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """隔离数据库 + TestClient，返回 (client, db 模块, db_path)。"""
    db_path = tmp_path / "test.db"
    monkeypatch.setenv("NECKLACE_DB", str(db_path))

    from app import db as db_module
    from app.main import app

    monkeypatch.setattr(db_module, "DB_PATH", str(db_path))
    db_module.init_db(str(db_path))
    with TestClient(app) as client:
        yield client, db_module, str(db_path)


def _create(client, base=BASE, segments=SEGMENTS):
    resp = client.post(
        "/api/work-orders", json={"base_colors": base, "segments": segments}
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _fetchall(db_path, sql, params=()):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _analyses_rows(db_path):
    return _fetchall(
        db_path,
        "SELECT id, work_order_id, fingerprint, "
        "LENGTH(CAST(payload AS BLOB)) AS size FROM analyses ORDER BY id",
    )


def _total_bytes(db_path):
    return sum(row[3] for row in _analyses_rows(db_path))


# --------------------------------------------------------------------------- #
# 缓存复用：相符不重复落库；工单变更后重查按生效工单重算
# --------------------------------------------------------------------------- #
def test_matching_cache_reused_without_duplicates(env):
    client, _, db_path = env
    data = _create(client)
    wid = data["work_order"]["id"]
    assert len(_analyses_rows(db_path)) == 1

    # 反复查建议：结果一致且不再新增分析行
    first = client.get(f"/api/work-orders/{wid}/analysis").json()
    second = client.get(f"/api/work-orders/{wid}/analysis").json()
    assert first == second == data["analysis"]
    detail = client.get(f"/api/work-orders/{wid}").json()
    assert detail["latest_analysis"] == first
    assert len(_analyses_rows(db_path)) == 1


def test_requery_after_work_order_change_recomputes(env):
    client, _, db_path = env
    data = _create(client)
    wid = data["work_order"]["id"]
    original = client.get(f"/api/work-orders/{wid}/analysis").json()

    # 工单变更（更正 S2 -> Y）后重查：按生效工单重算，推荐位置 5
    resp = client.post(
        f"/api/work-orders/{wid}/segments/S2/correct", json={"colors": ["Y"]}
    )
    assert resp.status_code == 200, resp.text
    s2 = next(s for s in resp.json()["segments"] if s["label"] == "S2")
    assert s2["status"] == "recommended" and s2["recommended"]["start"] == 5
    assert len(_analyses_rows(db_path)) == 2  # 新状态的分析已保存

    requery = client.get(f"/api/work-orders/{wid}/analysis").json()
    s2 = next(s for s in requery["segments"] if s["label"] == "S2")
    assert s2["status"] == "recommended" and s2["recommended"]["start"] == 5
    assert len(_analyses_rows(db_path)) == 2  # 重查命中缓存，不再新增

    # 更正回原珠色：工单状态复原，命中最初缓存，不新增分析行
    resp = client.post(
        f"/api/work-orders/{wid}/segments/S2/correct", json={"colors": ["R"]}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == original
    assert len(_analyses_rows(db_path)) == 2
    assert client.get(f"/api/work-orders/{wid}/analysis").json() == original


def test_register_and_remove_refresh_cache(env):
    client, _, db_path = env
    data = _create(client)
    wid = data["work_order"]["id"]

    resp = client.post(f"/api/work-orders/{wid}/register", json={})
    assert resp.status_code == 200, resp.text
    assert any(c["label"] == "S1" for c in resp.json()["connected"])
    # 登记后状态变化 -> 重算并保存新状态分析
    assert len(_analyses_rows(db_path)) == 2

    resp = client.delete(f"/api/work-orders/{wid}/segments/S2")
    assert resp.status_code == 200, resp.text
    assert resp.json()["work_order_status"] == "completed"
    assert len(_analyses_rows(db_path)) == 3
    # 完成态重查命中缓存
    assert client.get(f"/api/work-orders/{wid}/analysis").json() == resp.json()
    assert len(_analyses_rows(db_path)) == 3


# --------------------------------------------------------------------------- #
# 总字节上限：淘汰最旧腾空间；旧分析被淘汰后重查会重算
# --------------------------------------------------------------------------- #
def test_total_byte_cap_evicts_oldest(env, monkeypatch):
    client, db_module, db_path = env
    w1 = _create(client)["work_order"]["id"]
    size_one = _total_bytes(db_path)
    assert size_one > 0

    # 上限设为约 2.5 份：存第三份时必须淘汰最旧的
    cap = size_one * 2 + size_one // 2
    monkeypatch.setattr(db_module, "ANALYSIS_MAX_TOTAL_BYTES", cap)

    w2 = _create(client)["work_order"]["id"]
    assert _total_bytes(db_path) <= cap
    assert {r[1] for r in _analyses_rows(db_path)} == {w1, w2}

    w3 = _create(client)["work_order"]["id"]
    rows = _analyses_rows(db_path)
    assert _total_bytes(db_path) <= cap
    assert {r[1] for r in rows} == {w2, w3}  # w1 的分析被淘汰

    # w1 的缓存已被淘汰：重查按生效工单重算并保存（再淘汰最旧的 w2）
    again = client.get(f"/api/work-orders/{w1}/analysis")
    assert again.status_code == 200
    assert again.json()["work_order_id"] == w1
    rows = _analyses_rows(db_path)
    assert _total_bytes(db_path) <= cap
    assert {r[1] for r in rows} == {w3, w1}


# --------------------------------------------------------------------------- #
# 单份超限：只随请求返回；登记、更正、无解回退仍按原规则办理
# --------------------------------------------------------------------------- #
def test_oversized_analysis_not_stored_but_flows_work(env, monkeypatch):
    client, db_module, db_path = env
    monkeypatch.setattr(db_module, "ANALYSIS_MAX_TOTAL_BYTES", 1)  # 什么都装不下

    data = _create(client)
    wid = data["work_order"]["id"]
    assert data["analysis"]["solvable"]  # 超限分析仍随请求返回
    assert _analyses_rows(db_path) == []  # 但不落库

    # 反复查建议：每次都按生效工单重算，仍不落库
    resp = client.get(f"/api/work-orders/{wid}/analysis")
    assert resp.status_code == 200 and resp.json()["solvable"]
    detail = client.get(f"/api/work-orders/{wid}").json()
    assert detail["latest_analysis"]["solvable"]
    assert _analyses_rows(db_path) == []

    # 登记接回照常
    resp = client.post(f"/api/work-orders/{wid}/register", json={})
    assert resp.status_code == 200, resp.text
    assert any(c["label"] == "S1" for c in resp.json()["connected"])

    # 无解更正照常退回并留下更正记录
    resp = client.post(
        f"/api/work-orders/{wid}/segments/S2/correct",
        json={"colors": ["Y", "Y"]},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["rollback"]["kept_colors"] == ["R"]
    audits = client.get(f"/api/work-orders/{wid}/corrections").json()[
        "corrections"
    ]
    assert "rollback" in [a["action"] for a in audits]

    # 查建议仍按原工单（S2 保持原珠色、工单可解）
    after = client.get(f"/api/work-orders/{wid}/analysis").json()
    assert after["solvable"]
    seg = client.get(f"/api/work-orders/{wid}").json()["segments"]
    assert next(s for s in seg if s["label"] == "S2")["colors"] == ["R"]

    # 有效更正照常生效，登记到工单完成
    resp = client.post(
        f"/api/work-orders/{wid}/segments/S2/correct", json={"colors": ["Y"]}
    )
    assert resp.status_code == 200, resp.text
    resp = client.post(f"/api/work-orders/{wid}/register", json={})
    assert resp.status_code == 200, resp.text
    assert resp.json()["work_order_status"] == "completed"
    assert _analyses_rows(db_path) == []  # 全程无任何分析落库


def test_rollback_leaves_correction_record_and_original_suggestion(env):
    client, _, _ = env
    data = _create(client)
    wid = data["work_order"]["id"]
    original = client.get(f"/api/work-orders/{wid}/analysis").json()

    resp = client.post(
        f"/api/work-orders/{wid}/segments/S2/correct",
        json={"colors": ["Y", "Y"]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["rollback"]["rejected_colors"] == ["Y", "Y"]
    assert body["solvable"]

    audits = client.get(f"/api/work-orders/{wid}/corrections").json()[
        "corrections"
    ]
    assert any(a["action"] == "rollback" for a in audits)
    # 查建议仍按原工单：与更正前的分析一致
    assert client.get(f"/api/work-orders/{wid}/analysis").json() == original


# --------------------------------------------------------------------------- #
# 旧库兼容：补 fingerprint 列；旧分析计入总字节上限并被裁剪
# --------------------------------------------------------------------------- #
OLD_SCHEMA = """
CREATE TABLE work_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    base_colors TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_order_id INTEGER NOT NULL REFERENCES work_orders(id),
    label TEXT NOT NULL,
    colors TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    connected_start INTEGER,
    connected_end INTEGER,
    connected_orientation TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(work_order_id, label)
);
CREATE TABLE analyses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_order_id INTEGER NOT NULL REFERENCES work_orders(id),
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE corrections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_order_id INTEGER NOT NULL REFERENCES work_orders(id),
    segment_label TEXT NOT NULL,
    action TEXT NOT NULL,
    old_colors TEXT,
    new_colors TEXT,
    note TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def test_old_database_migrated_and_counted_toward_cap(tmp_path, monkeypatch):
    db_path = str(tmp_path / "old.db")
    conn = sqlite3.connect(db_path)
    conn.executescript(OLD_SCHEMA)
    conn.execute("INSERT INTO work_orders (base_colors) VALUES ('[\"R\",\"G\",\"B\",\"R\",\"G\",\"Y\"]')")
    conn.execute("INSERT INTO segments (work_order_id, label, colors) VALUES (1, 'S1', '[\"G\",\"B\"]')")
    # 旧库遗留 3 份大分析（各 5000 字节，共 15000，超过将要生效的上限）
    for _ in range(3):
        conn.execute(
            "INSERT INTO analyses (work_order_id, payload) VALUES (1, ?)",
            ("x" * 5000,),
        )
    conn.commit()
    conn.close()

    monkeypatch.setenv("NECKLACE_DB", db_path)
    from app import db as db_module
    from app.main import app

    monkeypatch.setattr(db_module, "DB_PATH", db_path)
    monkeypatch.setattr(db_module, "ANALYSIS_MAX_TOTAL_BYTES", 8000)
    db_module.init_db(db_path)

    # fingerprint 列已补；旧分析计入上限，最旧的被淘汰到总量 <= 8000
    columns = {r[1] for r in _fetchall(db_path, "PRAGMA table_info(analyses)")}
    assert "fingerprint" in columns
    rows = _analyses_rows(db_path)
    assert _total_bytes(db_path) <= 8000
    assert [r[0] for r in rows] == [3]  # 只留下最新的一份旧分析
    assert rows[0][2] is None  # 旧行 fingerprint 为 NULL（视为过期）

    # 旧分析不会被当作相符缓存复用；重算后按新格式保存
    with TestClient(app) as client:
        resp = client.get("/api/work-orders/1/analysis")
        assert resp.status_code == 200, resp.text
        s1 = next(s for s in resp.json()["segments"] if s["label"] == "S1")
        assert s1["status"] == "recommended"
    rows = _analyses_rows(db_path)
    assert _total_bytes(db_path) <= 8000
    assert any(r[1] == 1 and r[2] for r in rows)  # 新分析带 fingerprint


# --------------------------------------------------------------------------- #
# 配置项：环境变量可配置总字节上限
# --------------------------------------------------------------------------- #
def test_cap_configurable_via_environment():
    env = dict(os.environ, NECKLACE_ANALYSIS_MAX_TOTAL_BYTES="4096")
    out = subprocess.run(
        [
            sys.executable,
            "-c",
            "from app.db import ANALYSIS_MAX_TOTAL_BYTES as cap; print(cap)",
        ],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env=env,
        check=True,
    )
    assert out.stdout.strip() == "4096"
