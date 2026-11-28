"""字幕委外译制的领域逻辑（预算 / 译单 / 送审 / 验收 / 退回 / 取消 / 失效）。

所有入口都在调用方提供的 ``BEGIN IMMEDIATE`` 事务内执行：读-校验-写对
同一数据库的其它写者（既有改稿/采纳、另一个委外实例）是原子的。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable

from fastapi import HTTPException

from . import outsource_schema as S
from .db import Database


def now_ms_default() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


# --------------------------------------------------------------------------- #
# 身份
# --------------------------------------------------------------------------- #


def require_actor(conn, username: str, role: str | None = None) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM outsource_accounts WHERE username=?", (username,)
    ).fetchone()
    if row is None:
        raise HTTPException(404, f"委外身份 {username} 不存在")
    if role is not None and row["role"] != role:
        raise HTTPException(
            403, f"身份 {username} 是 {row['role']}，无权执行该操作（需要 {role}）"
        )
    return dict(row)


def list_accounts(conn) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM outsource_accounts ORDER BY role, username"
    ).fetchall()]


def create_account(conn, username: str, role: str, display_name: str) -> dict:
    if role not in (S.ROLE_PRODUCER, S.ROLE_TRANSLATOR):
        raise HTTPException(422, "角色必须为 producer 或 translator")
    existing = conn.execute(
        "SELECT * FROM outsource_accounts WHERE username=?", (username,)
    ).fetchone()
    if existing is not None:
        if existing["role"] != role:
            raise HTTPException(409, f"身份 {username} 已存在且角色不同")
        return dict(existing)
    conn.execute(
        "INSERT INTO outsource_accounts(username, role, display_name) VALUES(?,?,?)",
        (username, role, display_name),
    )
    return {"username": username, "role": role, "display_name": display_name}


# --------------------------------------------------------------------------- #
# 时间与节目
# --------------------------------------------------------------------------- #


def parse_deadline(value: Any, now: int) -> int:
    if isinstance(value, bool):
        raise HTTPException(422, "交稿截止时刻不能是布尔值")
    if isinstance(value, int):
        ms = value
    else:
        try:
            text = str(value).strip()
            if text.endswith("Z") or text.endswith("z"):
                text = text[:-1] + "+00:00"
            dt = datetime.fromisoformat(text)
        except ValueError:
            raise HTTPException(
                422, "交稿截止时刻须为整数毫秒或 ISO-8601 时间字符串"
            )
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ms = int(dt.timestamp() * 1000)
    if ms <= now:
        raise HTTPException(
            422, f"交稿截止时刻必须晚于派单时刻（当前 {now}，给出 {ms}）"
        )
    return ms


def load_program(conn, pid: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM programs WHERE id=?", (pid,)).fetchone()
    if row is None:
        raise HTTPException(404, f"节目 {pid} 不存在")
    return dict(row)


# --------------------------------------------------------------------------- #
# 预算
# --------------------------------------------------------------------------- #


def budget_summary(conn, pid: int) -> dict[str, Any]:
    b = conn.execute(
        "SELECT * FROM outsource_budgets WHERE program_id=?", (pid,)
    ).fetchone()
    held = conn.execute(
        """SELECT COALESCE(SUM(quote_cents),0) AS n FROM outsource_items
           WHERE program_id=? AND status IN ('OPEN','SUBMITTED')""",
        (pid,),
    ).fetchone()["n"]
    payable = conn.execute(
        """SELECT COALESCE(SUM(quote_cents),0) AS n FROM outsource_items
           WHERE program_id=? AND status='ACCEPTED'""",
        (pid,),
    ).fetchone()["n"]
    if b is None:
        return {
            "program_id": pid,
            "budget_cents": None,
            "held_cents": held,
            "payable_cents": payable,
            "available_cents": None,
            "budget_set": False,
        }
    return {
        "program_id": pid,
        "budget_cents": b["budget_cents"],
        "held_cents": held,
        "payable_cents": payable,
        "available_cents": b["budget_cents"] - held - payable,
        "budget_set": True,
        "set_by": b["set_by"],
        "set_at_ms": b["created_at_ms"],
    }


def set_budget(conn, pid: int, producer: str, budget_cents: int,
               now: int) -> tuple[int, dict[str, Any]]:
    require_actor(conn, producer, S.ROLE_PRODUCER)
    load_program(conn, pid)
    assert isinstance(budget_cents, int) and not isinstance(budget_cents, bool)
    if budget_cents < 0:
        raise HTTPException(422, "预算必须为非负整数分")
    existing = conn.execute(
        "SELECT * FROM outsource_budgets WHERE program_id=?", (pid,)
    ).fetchone()
    if existing is not None:
        if existing["budget_cents"] != budget_cents:
            raise HTTPException(
                409,
                f"节目 {pid} 的预算已设定为 {existing['budget_cents']} 分，"
                "预算一经设定不可修改",
            )
        return 200, budget_summary(conn, pid) | {"idempotent": True}
    conn.execute(
        """INSERT INTO outsource_budgets(
               program_id, budget_cents, set_by, op_no, created_at_ms)
           VALUES(?,?,?,?,?)""",
        (pid, budget_cents, producer, "", now),
    )
    return 201, budget_summary(conn, pid)


# --------------------------------------------------------------------------- #
# 视图
# --------------------------------------------------------------------------- #

_ITEM_SELECT = """
    SELECT i.*, s.live_version AS current_live_version, s.line_id, s.idx,
           s.s_start, s.s_end, s.status AS split_status, l.code AS line_code
      FROM outsource_items i
      JOIN splits s ON s.id = i.split_id
      JOIN lines l ON l.id = s.line_id
"""


def item_view(row) -> dict[str, Any]:
    current = row["current_live_version"]
    return {
        "item_id": row["id"],
        "order_id": row["order_id"],
        "program_id": row["program_id"],
        "split_id": row["split_id"],
        "line_id": row["line_id"],
        "line_code": row["line_code"],
        "split_idx": row["idx"],
        "s_start": row["s_start"],
        "s_end": row["s_end"],
        "target_lang": row["target_lang"],
        "quote_cents": row["quote_cents"],
        "status": row["status"],
        "source_text": row["source_text"],
        "source_live_version": row["source_live_version"],
        "current_live_version": current,
        "source_is_current": row["source_live_version"] == current,
        "translation": row["translation_text"],
        "submitted_at_ms": row["submitted_at_ms"],
        "accepted_at_ms": row["accepted_at_ms"],
        "accepted_by": row["accepted_by"],
        "returned_at_ms": row["returned_at_ms"],
        "returned_by": row["returned_by"],
        "return_reason": row["return_reason"],
        "decided_at_ms": row["decided_at_ms"],
    }


def load_item(conn, item_id: int):
    row = conn.execute(
        _ITEM_SELECT + " WHERE i.id=?", (item_id,)
    ).fetchone()
    if row is None:
        raise HTTPException(404, f"委外项 {item_id} 不存在")
    return row


def order_view(conn, order_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM outsource_orders WHERE id=?", (order_id,)
    ).fetchone()
    if row is None:
        raise HTTPException(404, f"译单 {order_id} 不存在")
    items = conn.execute(
        _ITEM_SELECT + " WHERE i.order_id=? ORDER BY i.id", (order_id,)
    ).fetchall()
    return {
        "order_id": row["id"],
        "program_id": row["program_id"],
        "producer": row["producer"],
        "translator": row["translator"],
        "target_lang": row["target_lang"],
        "deadline_ms": row["deadline_ms"],
        "dispatched_at_ms": row["dispatched_at_ms"],
        "status": row["status"],
        "cancelled_at_ms": row["cancelled_at_ms"],
        "quote_total_cents": sum(r["quote_cents"] for r in items),
        "items": [item_view(r) for r in items],
    }


def list_orders(conn, actor: str, program_id: int | None = None,
                status: str | None = None,
                translator: str | None = None) -> dict[str, Any]:
    acct = require_actor(conn, actor)
    sql = "SELECT id FROM outsource_orders WHERE 1=1"
    params: list[Any] = []
    if acct["role"] == S.ROLE_TRANSLATOR:
        # 译者只可看派给自己的译单
        sql += " AND translator=?"
        params.append(actor)
    elif translator is not None:
        sql += " AND translator=?"
        params.append(translator)
    if program_id is not None:
        sql += " AND program_id=?"
        params.append(program_id)
    if status is not None:
        sql += " AND status=?"
        params.append(status)
    sql += " ORDER BY id"
    ids = [r["id"] for r in conn.execute(sql, params).fetchall()]
    return {"orders": [order_view(conn, i) for i in ids]}


def get_order(conn, order_id: int, actor: str) -> dict[str, Any]:
    acct = require_actor(conn, actor)
    order = conn.execute(
        "SELECT * FROM outsource_orders WHERE id=?", (order_id,)
    ).fetchone()
    if order is None:
        raise HTTPException(404, f"译单 {order_id} 不存在")
    if acct["role"] == S.ROLE_TRANSLATOR and order["translator"] != actor:
        raise HTTPException(403, "译者只能查看派给自己的译单")
    return order_view(conn, order_id)


def list_items(conn, actor: str, program_id: int | None = None,
               status: str | None = None,
               target_lang: str | None = None,
               order_id: int | None = None) -> dict[str, Any]:
    acct = require_actor(conn, actor)
    sql = _ITEM_SELECT + " WHERE 1=1"
    params: list[Any] = []
    if acct["role"] == S.ROLE_TRANSLATOR:
        sql += " AND i.order_id IN (SELECT id FROM outsource_orders WHERE translator=?)"
        params.append(actor)
    if program_id is not None:
        sql += " AND i.program_id=?"
        params.append(program_id)
    if order_id is not None:
        sql += " AND i.order_id=?"
        params.append(order_id)
    if status is not None:
        sql += " AND i.status=?"
        params.append(status)
    if target_lang is not None:
        sql += " AND i.target_lang=?"
        params.append(target_lang)
    sql += " ORDER BY i.id"
    rows = conn.execute(sql, params).fetchall()
    return {"items": [item_view(r) for r in rows]}


# --------------------------------------------------------------------------- #
# 派单
# --------------------------------------------------------------------------- #


def dispatch(conn, body: dict[str, Any], now: int) -> tuple[int, dict[str, Any]]:
    producer = body["producer"]
    require_actor(conn, producer, S.ROLE_PRODUCER)
    pid = body["program_id"]
    load_program(conn, pid)
    translator = body["translator"]
    acct = require_actor(conn, translator)
    if acct["role"] != S.ROLE_TRANSLATOR:
        raise HTTPException(422, f"身份 {translator} 不是译者，不能接单")

    S.settle(conn, now)

    budget = conn.execute(
        "SELECT * FROM outsource_budgets WHERE program_id=?", (pid,)
    ).fetchone()
    if budget is None:
        raise HTTPException(409, f"节目 {pid} 尚未设定委外预算，不能派单")

    lang = body["target_lang"]
    deadline_ms = parse_deadline(body["deadline"], now)
    items = body["items"]
    if not items:
        raise HTTPException(422, "译单至少要包含一个拆段")
    split_ids = [it["split_id"] for it in items]
    if len(set(split_ids)) != len(split_ids):
        raise HTTPException(422, "同一译单内不能重复列出同一拆段")

    rows = {}
    for sid in split_ids:
        r = conn.execute(
            """SELECT id, program_id, text, live_version, status
               FROM splits WHERE id=?""",
            (sid,),
        ).fetchone()
        if r is None:
            raise HTTPException(422, f"拆段 {sid} 不存在")
        if r["program_id"] != pid:
            raise HTTPException(
                403, f"拆段 {sid} 不属于节目 {pid}，整单拒绝"
            )
        rows[sid] = r

    # 冲突：同一拆段、同一版本、同一语言已有有效委外或已验收译文
    for sid in split_ids:
        r = rows[sid]
        clash = conn.execute(
            """SELECT id, status, order_id FROM outsource_items
               WHERE split_id=? AND source_live_version=? AND target_lang=?
                 AND status IN ('OPEN','SUBMITTED','ACCEPTED')""",
            (sid, r["live_version"], lang),
        ).fetchone()
        if clash is not None:
            raise HTTPException(
                409,
                f"拆段 {sid} 在直播稿版本 {r['live_version']} 的 {lang} "
                f"已存在有效委外/已验收译文（项 {clash['id']}，"
                f"状态 {clash['status']}），整单拒绝",
            )

    total = sum(int(it["quote_cents"]) for it in items)
    summary = budget_summary(conn, pid)
    if total > summary["available_cents"]:
        raise HTTPException(
            409,
            f"余额不足：整单报价 {total} 分，当前可用 "
            f"{summary['available_cents']} 分（预算 {summary['budget_cents']}，"
            f"占用 {summary['held_cents']}，应付 {summary['payable_cents']}），"
            "整单拒绝",
        )

    cur = conn.execute(
        """INSERT INTO outsource_orders(
               program_id, producer, translator, target_lang, deadline_ms,
               dispatched_at_ms, status, op_no)
           VALUES(?,?,?,?,?,?,'ACTIVE',?)""",
        (pid, producer, translator, lang, deadline_ms, now,
         body.get("op_no", "")),
    )
    order_id = cur.lastrowid
    for it in items:
        sid = it["split_id"]
        r = rows[sid]
        conn.execute(
            """INSERT INTO outsource_items(
                   order_id, program_id, split_id, target_lang, quote_cents,
                   source_text, source_live_version, status)
               VALUES(?,?,?,?,?,?,?,'OPEN')""",
            (order_id, pid, sid, lang, int(it["quote_cents"]),
             r["text"], r["live_version"]),
        )
    return 201, order_view(conn, order_id)


# --------------------------------------------------------------------------- #
# 送审 / 验收 / 退回 / 取消
# --------------------------------------------------------------------------- #


def submit_item(conn, item_id: int, translator: str, text: str,
                now: int) -> tuple[int, dict[str, Any]]:
    require_actor(conn, translator, S.ROLE_TRANSLATOR)
    row = load_item(conn, item_id)
    order = conn.execute(
        "SELECT * FROM outsource_orders WHERE id=?", (row["order_id"],)
    ).fetchone()
    if order["translator"] != translator:
        raise HTTPException(403, "译者只能操作派给自己的委外项")
    S.settle(conn, now)
    row = load_item(conn, item_id)
    if order["status"] != S.ORDER_ACTIVE:
        raise HTTPException(409, "整单已取消，不能再送审")
    if row["status"] == S.ITEM_SUBMITTED:
        raise HTTPException(409, f"委外项 {item_id} 已送审，不能重复送审")
    if row["status"] != S.ITEM_OPEN:
        raise HTTPException(
            409, f"委外项 {item_id} 当前为 {row['status']}，不能送审"
        )
    if not text:
        raise HTTPException(422, "译文不能为空")
    # 口袋检查：原文与派单时锁定的直播稿版本必须仍是当前版本（兜底触发器）
    current = conn.execute(
        "SELECT text, live_version FROM splits WHERE id=?", (row["split_id"],)
    ).fetchone()
    if (current is None
            or current["live_version"] != row["source_live_version"]
            or current["text"] != row["source_text"]):
        conn.execute(
            """UPDATE outsource_items SET status='VOID', decided_at_ms=?
               WHERE id=? AND status IN ('OPEN','SUBMITTED')""",
            (now, item_id),
        )
        raise HTTPException(409, "直播稿版本已推进，旧版本委外已失效，不能送审")
    conn.execute(
        """UPDATE outsource_items
              SET status='SUBMITTED', translation_text=?, submitted_at_ms=?
            WHERE id=?""",
        (text, now, item_id),
    )
    return 200, item_view(load_item(conn, item_id))


def accept_item(conn, item_id: int, producer: str,
                now: int) -> tuple[int, dict[str, Any]]:
    require_actor(conn, producer, S.ROLE_PRODUCER)
    S.settle(conn, now)
    row = load_item(conn, item_id)
    if row["status"] != S.ITEM_SUBMITTED:
        raise HTTPException(
            409,
            f"委外项 {item_id} 当前为 {row['status']}，只有已送审的译文可以验收"
            + ("（直播稿版本已推进，旧版本委外已失效）"
               if row["status"] == S.ITEM_VOID else ""),
        )
    if row["source_live_version"] != row["current_live_version"]:
        raise HTTPException(409, "直播稿版本已推进，旧版本译文不能再验收")
    conn.execute(
        """UPDATE outsource_items
              SET status='ACCEPTED', accepted_at_ms=?, accepted_by=?,
                  decided_at_ms=?
            WHERE id=?""",
        (now, producer, now, item_id),
    )
    return 200, item_view(load_item(conn, item_id))


def return_item(conn, item_id: int, producer: str, reason: str,
                now: int) -> tuple[int, dict[str, Any]]:
    require_actor(conn, producer, S.ROLE_PRODUCER)
    S.settle(conn, now)
    row = load_item(conn, item_id)
    if row["status"] != S.ITEM_SUBMITTED:
        raise HTTPException(
            409,
            f"委外项 {item_id} 当前为 {row['status']}，只有已送审的译文可以退回",
        )
    conn.execute(
        """UPDATE outsource_items
              SET status='RETURNED', returned_at_ms=?, returned_by=?,
                  return_reason=?, decided_at_ms=?
            WHERE id=?""",
        (now, producer, reason or "", now, item_id),
    )
    return 200, item_view(load_item(conn, item_id))


def cancel_order(conn, order_id: int, producer: str,
                 now: int) -> tuple[int, dict[str, Any]]:
    require_actor(conn, producer, S.ROLE_PRODUCER)
    S.settle(conn, now)
    order = conn.execute(
        "SELECT * FROM outsource_orders WHERE id=?", (order_id,)
    ).fetchone()
    if order is None:
        raise HTTPException(404, f"译单 {order_id} 不存在")
    if order["status"] == S.ORDER_CANCELLED:
        raise HTTPException(409, f"译单 {order_id} 已取消")
    conn.execute(
        """UPDATE outsource_items
              SET status='CANCELLED', decided_at_ms=?
            WHERE order_id=? AND status IN ('OPEN','SUBMITTED')""",
        (now, order_id),
    )
    conn.execute(
        """UPDATE outsource_orders
              SET status='CANCELLED', cancelled_at_ms=? WHERE id=?""",
        (now, order_id),
    )
    return 200, order_view(conn, order_id)


# --------------------------------------------------------------------------- #
# 制片查询
# --------------------------------------------------------------------------- #


def program_report(conn, pid: int, now: int) -> dict[str, Any]:
    load_program(conn, pid)
    S.settle(conn, now)
    summary = budget_summary(conn, pid)
    rows = conn.execute(
        _ITEM_SELECT + " WHERE i.program_id=? ORDER BY i.id", (pid,)
    ).fetchall()
    items = [item_view(r) for r in rows]
    counts: dict[str, int] = {k: 0 for k in (
        S.ITEM_OPEN, S.ITEM_SUBMITTED, S.ITEM_ACCEPTED, S.ITEM_RETURNED,
        S.ITEM_CANCELLED, S.ITEM_EXPIRED, S.ITEM_VOID,
    )}
    for it in items:
        counts[it["status"]] = counts.get(it["status"], 0) + 1
    order_ids = [r["id"] for r in conn.execute(
        "SELECT id FROM outsource_orders WHERE program_id=? ORDER BY id", (pid,)
    ).fetchall()]
    return {
        **summary,
        "counts": counts,
        "items": items,
        "orders": [order_view(conn, oid) for oid in order_ids],
        "current_accepted": [it for it in items
                             if it["status"] == S.ITEM_ACCEPTED
                             and it["source_is_current"]],
        "stale_accepted": [it for it in items
                           if it["status"] == S.ITEM_ACCEPTED
                           and not it["source_is_current"]],
        # 应付台账：所有已验收项（含旧版本），验收后永不扣回
        "payables": [{
            "item_id": it["item_id"],
            "order_id": it["order_id"],
            "split_id": it["split_id"],
            "target_lang": it["target_lang"],
            "quote_cents": it["quote_cents"],
            "source_live_version": it["source_live_version"],
            "is_current_version": it["source_is_current"],
            "accepted_at_ms": it["accepted_at_ms"],
            "accepted_by": it["accepted_by"],
        } for it in items if it["status"] == S.ITEM_ACCEPTED],
    }


def deliverables(conn, pid: int, lang: str, now: int) -> dict[str, Any]:
    load_program(conn, pid)
    S.settle(conn, now)
    rows = conn.execute(
        _ITEM_SELECT + """
         WHERE i.program_id=? AND i.target_lang=? AND i.status='ACCEPTED'
           AND i.source_live_version = s.live_version
         ORDER BY s.s_start, s.id""",
        (pid, lang),
    ).fetchall()
    return {
        "program_id": pid,
        "target_lang": lang,
        "deliverables": [{
            "split_id": r["split_id"],
            "line_id": r["line_id"],
            "line_code": r["line_code"],
            "split_idx": r["idx"],
            "s_start": r["s_start"],
            "s_end": r["s_end"],
            "live_version": r["source_live_version"],
            "source_text": r["source_text"],
            "translation": r["translation_text"],
            "quote_cents": r["quote_cents"],
            "item_id": r["id"],
            "order_id": r["order_id"],
            "accepted_at_ms": r["accepted_at_ms"],
        } for r in rows],
        "stale_accepted_count": conn.execute(
            """SELECT COUNT(*) AS n FROM outsource_items i
               JOIN splits s ON s.id=i.split_id
               WHERE i.program_id=? AND i.target_lang=? AND i.status='ACCEPTED'
                 AND i.source_live_version <> s.live_version""",
            (pid, lang),
        ).fetchone()["n"],
    }


def split_translation(conn, split_id: int, lang: str,
                      now: int) -> dict[str, Any]:
    split = conn.execute(
        "SELECT * FROM splits WHERE id=?", (split_id,)
    ).fetchone()
    if split is None:
        raise HTTPException(404, f"拆段 {split_id} 不存在")
    S.settle(conn, now)
    row = conn.execute(
        _ITEM_SELECT + """
         WHERE i.split_id=? AND i.target_lang=? AND i.status='ACCEPTED'
           AND i.source_live_version = s.live_version
         ORDER BY i.accepted_at_ms DESC, i.id DESC LIMIT 1""",
        (split_id, lang),
    ).fetchone()
    if row is None:
        raise HTTPException(
            404, f"拆段 {split_id} 当前直播稿版本没有 {lang} 的已验收译文"
        )
    return item_view(row)


# --------------------------------------------------------------------------- #
# 请求账本辅助
# --------------------------------------------------------------------------- #


def prepare_writes(db: Database, now_fn: Callable[[], int]) -> None:
    """所有写/读入口先落定时间与版本导致的失效。"""
    with db.lock(), db.tx() as conn:
        S.settle(conn, now_fn())
