"""SQLite 持久化层：连接、建表、行 <-> dict 映射。"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Any, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS films (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    title       TEXT    NOT NULL DEFAULT '未命名短片',
    duration    INTEGER NOT NULL CHECK (duration BETWEEN 1 AND 600),
    created_at  TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS dialogues (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    film_id   INTEGER NOT NULL REFERENCES films(id) ON DELETE CASCADE,
    ord       INTEGER NOT NULL DEFAULT 0,
    start_sec INTEGER NOT NULL,
    end_sec   INTEGER NOT NULL,
    speaker   TEXT,
    text      TEXT
);
CREATE INDEX IF NOT EXISTS idx_dialogues_film ON dialogues(film_id, ord, start_sec);

CREATE TABLE IF NOT EXISTS segments (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    film_id          INTEGER NOT NULL REFERENCES films(id) ON DELETE CASCADE,
    order_index      INTEGER NOT NULL,
    window_start     INTEGER NOT NULL,
    window_end       INTEGER NOT NULL,
    duration         INTEGER NOT NULL,
    scheduled_start  INTEGER,
    scheduled_end    INTEGER,
    original_start   INTEGER,
    original_end     INTEGER,
    recorded_start   INTEGER,
    recorded_end     INTEGER,
    record_status    TEXT    NOT NULL DEFAULT 'unrecorded',
    unschedule_reason TEXT,
    created_at       TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at       TEXT    NOT NULL DEFAULT (datetime('now')),
    UNIQUE (film_id, order_index)
);
CREATE INDEX IF NOT EXISTS idx_segments_film ON segments(film_id, order_index);

CREATE TABLE IF NOT EXISTS schedule_runs (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    film_id           INTEGER NOT NULL REFERENCES films(id) ON DELETE CASCADE,
    trigger_reason    TEXT    NOT NULL DEFAULT 'manual',
    candidate_count   INTEGER NOT NULL DEFAULT 0,
    scheduled_count   INTEGER NOT NULL DEFAULT 0,
    unscheduled_count INTEGER NOT NULL DEFAULT 0,
    preserved_count   INTEGER NOT NULL DEFAULT 0,
    detail_json       TEXT,
    created_at        TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_runs_film ON schedule_runs(film_id, id);
"""

VALID_RECORD_STATUSES = {"unrecorded", "locked", "pending_rerecord"}


def default_db_path() -> str:
    return os.environ.get("AD_DB_PATH", os.path.join("data", "ad_scheduler.db"))


def connect(db_path: str) -> sqlite3.Connection:
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


def init_db(db_path: str) -> None:
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


@contextmanager
def db_session(db_path: str):
    """成功退出时 commit，异常时 rollback —— 保证多表变更一起生效。"""
    conn = connect(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 映射
# ---------------------------------------------------------------------------

def dialogue_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "film_id": row["film_id"],
        "order_index": row["ord"],
        "start": row["start_sec"],
        "end": row["end_sec"],
        "speaker": row["speaker"],
        "text": row["text"],
    }


_STATUS_ZH = {
    "unscheduled": "未排期",
    "scheduled": "已排期·待录音",
    "locked": "已锁定",
    "rerecord": "待补录",
    "rerecord_unscheduled": "待补录·未排期",
}


def segment_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    record_status = row["record_status"]
    s_start: Optional[int] = row["scheduled_start"]
    s_end: Optional[int] = row["scheduled_end"]
    is_scheduled = s_start is not None
    needs_rerecord = record_status == "pending_rerecord"
    is_locked = record_status == "locked"

    # 单一组合状态，方便查询/筛选
    if needs_rerecord:
        status = "rerecord" if is_scheduled else "rerecord_unscheduled"
    elif is_locked:
        status = "locked"
    elif is_scheduled:
        status = "scheduled"
    else:
        status = "unscheduled"

    return {
        "id": row["id"],
        "film_id": row["film_id"],
        "order_index": row["order_index"],
        "window_start": row["window_start"],
        "window_end": row["window_end"],
        "duration": row["duration"],
        # 当前有效排期（未排时为 null）；start/end 作为同义便捷字段
        "scheduled_start": s_start,
        "scheduled_end": s_end,
        "start": s_start,
        "end": s_end,
        # 撞对白后保留的原时段
        "original_start": row["original_start"],
        "original_end": row["original_end"],
        # 实录时段
        "recorded_start": row["recorded_start"],
        "recorded_end": row["recorded_end"],
        # 正交状态
        "record_status": record_status,
        "schedule_status": "scheduled" if is_scheduled else "unscheduled",
        # 组合状态 + 中文
        "status": status,
        "status_zh": _STATUS_ZH[status],
        "is_scheduled": is_scheduled,
        "needs_rerecord": needs_rerecord,
        "locked": is_locked,
        "unschedule_reason": row["unschedule_reason"],
    }
