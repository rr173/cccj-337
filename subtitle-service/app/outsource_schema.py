"""字幕委外译制：她在既有工作区上新增的表、索引、触发器与结算。

设计边界
--------
* **只新增** ``outsource_*`` 表；直播稿仍由既有改稿/采纳流程维护，本服务
  不改写 ``splits``（唯一例外是加一个“版本推进即失效”的触发器）。
* 预算、报价一律以**分**为整数；预算非负，单项报价为正。
* ``OPEN/SUBMITTED`` 占住预算；``ACCEPTED`` 计入应付且永不扣回；其余
  （``RETURNED/CANCELLED/EXPIRED/VOID``）释放占用。
* ``(split_id, source_live_version, target_lang)`` 在
  ``OPEN/SUBMITTED/ACCEPTED`` 上唯一：同一拆段同一版本同一语言最多一份
  有效委外或已验收译文。
* 触发器 ``trg_outsource_void_on_live_version`` 在任何推进 ``live_version``
  的写事务里立即把旧版本上未验收的项置为 ``VOID``；``settle`` 再做一次
  惰性核对，二者都以服务最终落定的数据为准。
"""
from __future__ import annotations

import sqlite3

from .db import Database

ROLE_PRODUCER = "producer"
ROLE_TRANSLATOR = "translator"

ITEM_OPEN = "OPEN"
ITEM_SUBMITTED = "SUBMITTED"
ITEM_ACCEPTED = "ACCEPTED"
ITEM_RETURNED = "RETURNED"
ITEM_CANCELLED = "CANCELLED"
ITEM_EXPIRED = "EXPIRED"
ITEM_VOID = "VOID"

ACTIVE_ITEM_STATES = (ITEM_OPEN, ITEM_SUBMITTED)
HOLDING_ITEM_STATES = (ITEM_OPEN, ITEM_SUBMITTED, ITEM_ACCEPTED)

ORDER_ACTIVE = "ACTIVE"
ORDER_CANCELLED = "CANCELLED"

OUTSOURCE_SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS outsource_accounts (
    username     TEXT PRIMARY KEY,
    role         TEXT NOT NULL CHECK (role IN ('producer', 'translator')),
    display_name TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS outsource_budgets (
    program_id    INTEGER PRIMARY KEY REFERENCES programs(id),
    budget_cents  INTEGER NOT NULL CHECK (budget_cents >= 0),
    set_by        TEXT NOT NULL,
    op_no         TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS outsource_orders (
    id               INTEGER PRIMARY KEY,
    program_id       INTEGER NOT NULL REFERENCES programs(id),
    producer         TEXT NOT NULL REFERENCES outsource_accounts(username),
    translator       TEXT NOT NULL REFERENCES outsource_accounts(username),
    target_lang      TEXT NOT NULL,
    deadline_ms      INTEGER NOT NULL,
    dispatched_at_ms INTEGER NOT NULL,
    status           TEXT NOT NULL DEFAULT 'ACTIVE'
                         CHECK (status IN ('ACTIVE', 'CANCELLED')),
    op_no            TEXT NOT NULL,
    cancelled_at_ms  INTEGER,
    CHECK (deadline_ms > dispatched_at_ms)
);

CREATE TABLE IF NOT EXISTS outsource_items (
    id                  INTEGER PRIMARY KEY,
    order_id            INTEGER NOT NULL REFERENCES outsource_orders(id),
    program_id          INTEGER NOT NULL REFERENCES programs(id),
    split_id            INTEGER NOT NULL REFERENCES splits(id),
    target_lang         TEXT NOT NULL,
    quote_cents         INTEGER NOT NULL CHECK (quote_cents > 0),
    source_text         TEXT NOT NULL,
    source_live_version INTEGER NOT NULL,
    status              TEXT NOT NULL DEFAULT 'OPEN'
                            CHECK (status IN ('OPEN', 'SUBMITTED', 'ACCEPTED',
                                              'RETURNED', 'CANCELLED',
                                              'EXPIRED', 'VOID')),
    translation_text    TEXT,
    submitted_at_ms     INTEGER,
    accepted_at_ms      INTEGER,
    accepted_by         TEXT,
    returned_at_ms      INTEGER,
    returned_by         TEXT,
    return_reason       TEXT,
    decided_at_ms       INTEGER,
    UNIQUE (order_id, split_id)
);

-- 同一拆段、同一直播稿版本、同一目标语言只允许一份有效委外或已验收译文。
CREATE UNIQUE INDEX IF NOT EXISTS ux_outsource_item_hold
    ON outsource_items(split_id, source_live_version, target_lang)
    WHERE status IN ('OPEN', 'SUBMITTED', 'ACCEPTED');

CREATE INDEX IF NOT EXISTS idx_outsource_items_order
    ON outsource_items(order_id);
CREATE INDEX IF NOT EXISTS idx_outsource_items_prog
    ON outsource_items(program_id, status);
CREATE INDEX IF NOT EXISTS idx_outsource_items_split
    ON outsource_items(split_id, source_live_version);
CREATE INDEX IF NOT EXISTS idx_outsource_orders_prog
    ON outsource_orders(program_id, id);
CREATE INDEX IF NOT EXISTS idx_outsource_orders_translator
    ON outsource_orders(translator, id);

-- 请求操作账本：同一身份同一操作号只落一次，结果随事务提交，重启仍生效。
CREATE TABLE IF NOT EXISTS outsource_ops (
    actor        TEXT NOT NULL,
    op_no        TEXT NOT NULL,
    action       TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status_code  INTEGER NOT NULL,
    body_json    TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    PRIMARY KEY (actor, op_no)
);

-- 直播稿版本一经推进，旧版本上尚未验收的委外立即失效；已验收的不受影响。
-- 失效时刻由服务在自己的时钟上补记（触发器只在事务内改状态）。
CREATE TRIGGER IF NOT EXISTS trg_outsource_void_on_live_version
AFTER UPDATE OF live_version ON splits
WHEN NEW.live_version > OLD.live_version
BEGIN
    UPDATE outsource_items
       SET status = 'VOID'
     WHERE split_id = NEW.id
       AND status IN ('OPEN', 'SUBMITTED')
       AND source_live_version < NEW.live_version;
END;

INSERT OR IGNORE INTO outsource_accounts(username, role, display_name) VALUES
    ('producer',      'producer',   '委外制片'),
    ('translator_es', 'translator', '西语译者'),
    ('translator_en', 'translator', '英语译者'),
    ('translator_fr', 'translator', '法语译者');
"""


def ensure_schema(db: Database) -> None:
    """幂等建表/建索引/建触发器，并补齐本地预设身份。

    ``executescript`` 自带提交语义，全部语句均为 ``IF NOT EXISTS`` /
    ``INSERT OR IGNORE``，可在既有工作区上反复安全执行。
    """
    with db.lock():
        db.conn.executescript(OUTSOURCE_SCHEMA)


def settle(conn: sqlite3.Connection, now_ms: int) -> dict[str, int]:
    """把“当前时间下必然成立”的状态落定，返回本次状态迁移数。

    * 旧版本上未验收的项 ``VOID``（触发器之外的第二道保险）；
    * 到截止时刻仍未送审的 ``OPEN`` 项 ``EXPIRED``；已按时送审的
      ``SUBMITTED`` 项保留，可在截止后继续验收/退回。
    """
    cur = conn.execute(
        """UPDATE outsource_items
              SET status='VOID', decided_at_ms=?
            WHERE status='VOID' AND decided_at_ms IS NULL""",
        (now_ms,),
    )
    voided = cur.rowcount
    cur = conn.execute(
        """UPDATE outsource_items
              SET status='VOID', decided_at_ms=?
            WHERE status IN ('OPEN', 'SUBMITTED')
              AND source_live_version < (
                  SELECT live_version FROM splits
                   WHERE splits.id = outsource_items.split_id)""",
        (now_ms,),
    )
    voided += cur.rowcount
    cur = conn.execute(
        """UPDATE outsource_items
              SET status='EXPIRED', decided_at_ms=?
            WHERE status='OPEN'
              AND (SELECT deadline_ms FROM outsource_orders o
                    WHERE o.id = outsource_items.order_id) <= ?""",
        (now_ms, now_ms),
    )
    expired = cur.rowcount
    return {"voided": voided, "expired": expired}
