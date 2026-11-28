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
    -- 直播稿版本：直接改稿、制片采纳各推进一次；用于采纳时的乐观并发校验
    live_version INTEGER NOT NULL DEFAULT 1,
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
    -- 批发出时的文字快照：批一旦发出，文字不再随草稿/直播稿变化
    snap_text TEXT,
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

-- ------------------------------------------------------------------ --
-- 多人协作草稿
-- ------------------------------------------------------------------ --

CREATE TABLE IF NOT EXISTS accounts (
    username     TEXT PRIMARY KEY,
    role         TEXT NOT NULL CHECK (role IN ('editor', 'producer')),
    display_name TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS drafts (
    id              INTEGER PRIMARY KEY,
    split_id        INTEGER NOT NULL UNIQUE REFERENCES splits(id),
    program_id      INTEGER NOT NULL REFERENCES programs(id),
    line_id         INTEGER NOT NULL REFERENCES lines(id),
    current_version INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS draft_ops (
    id            INTEGER PRIMARY KEY,
    draft_id      INTEGER NOT NULL REFERENCES drafts(id),
    editor        TEXT NOT NULL REFERENCES accounts(username),
    op_no         TEXT NOT NULL,                 -- 编辑自己的操作号
    kind          TEXT NOT NULL CHECK (kind IN ('INSERT', 'DELETE', 'REVOKE')),
    base_version  INTEGER NOT NULL,
    result_version INTEGER NOT NULL,
    -- INSERT/DELETE 可被其作者撤回；REVOKE 本身为 APPLIED，不可再撤回
    status        TEXT NOT NULL DEFAULT 'ACTIVE',
    payload_hash  TEXT NOT NULL,
    payload_json  TEXT NOT NULL,
    -- INSERT 专用
    insert_text   TEXT,
    position      INTEGER,
    left_anchor   INTEGER,                       -- 0=稿首，>0=draft_items.id
    right_anchor  INTEGER,                       -- -1=稿尾，>0=draft_items.id
    -- DELETE 专用
    del_length    INTEGER,
    -- REVOKE 专用
    revoke_target INTEGER REFERENCES draft_ops(id),
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(draft_id, editor, op_no)
);

-- 草稿中的字符身份。原始字符 op_id 为 NULL；插入字符记录贡献它的操作。
CREATE TABLE IF NOT EXISTS draft_items (
    id           INTEGER PRIMARY KEY,
    draft_id     INTEGER NOT NULL REFERENCES drafts(id),
    ord          INTEGER NOT NULL,               -- 全序（含已隐藏字符）
    char         TEXT NOT NULL,
    op_id        INTEGER REFERENCES draft_ops(id),
    origin_index INTEGER
);

-- 一次删除遮住的字符身份（可在撤回时按集合恢复）
CREATE TABLE IF NOT EXISTS draft_delete_targets (
    op_id   INTEGER NOT NULL REFERENCES draft_ops(id),
    item_id INTEGER NOT NULL REFERENCES draft_items(id),
    PRIMARY KEY (op_id, item_id)
);

-- 每个被接受的操作留下一个完整版本（文字 + 当时可见字符身份顺序）
CREATE TABLE IF NOT EXISTS draft_versions (
    id          INTEGER PRIMARY KEY,
    draft_id    INTEGER NOT NULL REFERENCES drafts(id),
    version     INTEGER NOT NULL,
    text        TEXT NOT NULL,
    visible_ids TEXT NOT NULL,                   -- JSON 数组，码点顺序
    op_id       INTEGER REFERENCES draft_ops(id),-- 初版为 NULL
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(draft_id, version)
);

-- ------------------------------------------------------------------ --
-- 播前密稿托管：独立于直播稿与协作草稿，表内**只有密文**，从不存原文
-- ------------------------------------------------------------------ --

CREATE TABLE IF NOT EXISTS secret_docs (
    id             INTEGER PRIMARY KEY,          -- 稳定密稿编号（恢复后保持不变）
    program_id     INTEGER NOT NULL REFERENCES programs(id),
    content_sha256 TEXT NOT NULL,                -- 原文 sha256（审计/完整性，不去重）
    ciphertext     TEXT,                         -- 撤回后为 NULL（加密粉碎）
    nonce          TEXT,
    wrapped_dek    TEXT,                         -- 被 KEK 包装的逐稿 DEK
    -- ACTIVE=可凭编号取原文；WITHDRAWN=全局撤回，原文不可由任何保留资料还原
    status         TEXT NOT NULL DEFAULT 'ACTIVE'
                       CHECK (status IN ('ACTIVE', 'WITHDRAWN')),
    deposited_at   TEXT NOT NULL,
    withdrawn_at   TEXT,
    withdrawn_by   TEXT NOT NULL DEFAULT ''
);

INSERT OR IGNORE INTO accounts(username, role, display_name) VALUES
    ('alice',    'editor',   '编辑甲'),
    ('bob',      'editor',   '编辑乙'),
    ('carol',    'editor',   '编辑丙'),
    ('dana',     'editor',   '编辑丁'),
    ('producer', 'producer', '制片');

CREATE INDEX IF NOT EXISTS idx_splits_prog   ON splits(program_id);
CREATE INDEX IF NOT EXISTS idx_splits_stat   ON splits(program_id, status);
CREATE INDEX IF NOT EXISTS idx_lines_prog    ON lines(program_id);
CREATE INDEX IF NOT EXISTS idx_skips_prog    ON skips(program_id);
CREATE INDEX IF NOT EXISTS idx_anchors_prog  ON anchors(program_id);
CREATE INDEX IF NOT EXISTS idx_windows_prog  ON windows(program_id, p_start);
CREATE INDEX IF NOT EXISTS idx_draft_ops_doc ON draft_ops(draft_id, result_version);
CREATE INDEX IF NOT EXISTS idx_draft_items_doc ON draft_items(draft_id, ord);
CREATE INDEX IF NOT EXISTS idx_draft_items_op ON draft_items(op_id);
CREATE INDEX IF NOT EXISTS idx_draft_del_item ON draft_delete_targets(item_id);
CREATE INDEX IF NOT EXISTS idx_draft_versions_doc ON draft_versions(draft_id, version);
CREATE INDEX IF NOT EXISTS idx_secret_docs_prog ON secret_docs(program_id);
CREATE INDEX IF NOT EXISTS idx_secret_docs_stat ON secret_docs(status);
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
            # 老库上幂等建表 + 增量补列，保留既有内容
            self._conn.executescript(_SCHEMA)
            self._migrate()

    def _migrate(self) -> None:
        """对既有数据库做只增不改的迁移。"""
        cols = {r["name"] for r in self._conn.execute(
            "PRAGMA table_info(splits)").fetchall()}
        if "live_version" not in cols:
            self._conn.execute(
                "ALTER TABLE splits ADD COLUMN live_version INTEGER NOT NULL DEFAULT 1"
            )
        batch_item_cols = {r["name"] for r in self._conn.execute(
            "PRAGMA table_info(batch_items)").fetchall()}
        if "snap_text" not in batch_item_cols:
            self._conn.execute("ALTER TABLE batch_items ADD COLUMN snap_text TEXT")
        # 老批没有文字快照：以迁移时的拆段文字补一次，此后批文字不再漂移
        self._conn.execute(
            """UPDATE batch_items SET snap_text=(
                   SELECT text FROM splits WHERE splits.id=batch_items.split_id)
               WHERE snap_text IS NULL"""
        )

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
