"""SQLite 持久层。

时间一律以整数毫秒存储。稿钟/节目钟区间均为**半开** [start, end)。

写操作在单进程内由一把全局排他锁串行化，锁内开启一个立即提交的
事务，配合 SQLite WAL，使"读-校验-写"对调整、窗口/回执/交回都原子。
"""
from __future__ import annotations

import os
import sqlite3
import threading

_SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS programs (
    id            INTEGER PRIMARY KEY,
    code          TEXT NOT NULL UNIQUE,
    name          TEXT NOT NULL,
    grid_ms       INTEGER NOT NULL,            -- 播出窗网格
    anchor_script INTEGER NOT NULL,            -- 初始锚点稿钟
    anchor_program INTEGER NOT NULL,           -- 初始锚点节目钟
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS lines (
    id         INTEGER PRIMARY KEY,
    program_id INTEGER NOT NULL REFERENCES programs(id),
    code       TEXT NOT NULL UNIQUE,           -- 台词唯一编号
    s_start    INTEGER NOT NULL,
    s_end      INTEGER NOT NULL,
    CHECK (s_start < s_end)
);

CREATE TABLE IF NOT EXISTS splits (
    id           INTEGER PRIMARY KEY,
    line_id      INTEGER NOT NULL REFERENCES lines(id),
    program_id   INTEGER NOT NULL REFERENCES programs(id),
    idx          INTEGER NOT NULL,
    s_start      INTEGER NOT NULL,
    s_end        INTEGER NOT NULL,
    text         TEXT NOT NULL,
    -- FREE=仍可更正；FROZEN=在已发出（未交回）的批中；CONFIRMED=已播入证据
    status       TEXT NOT NULL DEFAULT 'FREE',
    window_id    INTEGER REFERENCES windows(id),
    batch_id     INTEGER REFERENCES batches(id),
    UNIQUE(line_id, idx),
    CHECK (s_start < s_end)
);

CREATE TABLE IF NOT EXISTS skips (
    id         INTEGER PRIMARY KEY,
    program_id INTEGER NOT NULL REFERENCES programs(id),
    s_start    INTEGER NOT NULL,
    s_end      INTEGER NOT NULL,
    note       TEXT NOT NULL DEFAULT '',
    CHECK (s_start < s_end)
);

CREATE TABLE IF NOT EXISTS anchors (
    id         INTEGER PRIMARY KEY,
    program_id INTEGER NOT NULL REFERENCES programs(id),
    s_time     INTEGER NOT NULL,
    p_time     INTEGER NOT NULL,
    note       TEXT NOT NULL DEFAULT '',
    UNIQUE(program_id, s_time)
);

CREATE TABLE IF NOT EXISTS windows (
    id         INTEGER PRIMARY KEY,
    program_id INTEGER NOT NULL REFERENCES programs(id),
    p_start    INTEGER NOT NULL,
    p_end      INTEGER NOT NULL,
    status     TEXT NOT NULL DEFAULT 'ISSUED',  -- ISSUED/CONFIRMED/RETURNED
    note       TEXT NOT NULL DEFAULT '',
    UNIQUE(program_id, p_start, p_end),
    CHECK (p_start < p_end)
);

CREATE TABLE IF NOT EXISTS batches (
    id         INTEGER PRIMARY KEY,
    program_id INTEGER NOT NULL REFERENCES programs(id),
    window_id  INTEGER NOT NULL REFERENCES windows(id),
    seq        INTEGER NOT NULL,
    note       TEXT NOT NULL DEFAULT '',
    UNIQUE(window_id, seq)
);

CREATE TABLE IF NOT EXISTS batch_items (
    batch_id INTEGER NOT NULL REFERENCES batches(id),
    split_id INTEGER NOT NULL REFERENCES splits(id),
    PRIMARY KEY (batch_id, split_id)
);

CREATE TABLE IF NOT EXISTS receipts (
    id          INTEGER PRIMARY KEY,
    window_id   INTEGER NOT NULL REFERENCES windows(id),
    batch_id    INTEGER NOT NULL,               -- 无外键：要能留痕被拒的旧/未知批编号
    kind        TEXT NOT NULL,                  -- PLAYED / UNPLAYED_RETURN
    accepted    INTEGER NOT NULL,               -- 0=被拒（如旧批回执），1=接受
    detail      TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_splits_prog   ON splits(program_id);
CREATE INDEX IF NOT EXISTS idx_splits_stat   ON splits(program_id, status);
CREATE INDEX IF NOT EXISTS idx_lines_prog    ON lines(program_id);
CREATE INDEX IF NOT EXISTS idx_skips_prog    ON skips(program_id);
CREATE INDEX IF NOT EXISTS idx_anchors_prog  ON anchors(program_id);
CREATE INDEX IF NOT EXISTS idx_windows_prog  ON windows(program_id, p_start);
"""

_write_lock = threading.RLock()


class Database:
    def __init__(self, path: str | None = None):
        self.path = path or os.environ.get("SUBTITLE_DB", "subtitle.db")
        self._fresh = not os.path.exists(self.path)
        self._conn = sqlite3.connect(
            self.path, check_same_thread=False, isolation_level=None
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 5000")
        if self._fresh:
            self._conn.executescript(_SCHEMA)
        else:
            # 老库上幂等建表
            self._conn.executescript(_SCHEMA)

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    def lock(self):
        """返回写锁；配合 `with db.tx()` 在锁内做读-校验-写。"""
        return _write_lock

    def tx(self):
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        return _Transaction(conn)

    def close(self) -> None:
        self._conn.close()


class _Transaction:
    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    def __enter__(self) -> sqlite3.Connection:
        return self._conn

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            self._conn.execute("COMMIT")
        else:
            self._conn.execute("ROLLBACK")
