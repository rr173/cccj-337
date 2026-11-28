"""多人协作草稿：基于字符身份的插入/删除/撤回，与制片采纳。

设计要点
--------
* 草稿从拆段**创建时**的直播文字快照而来，之后与直播稿各自演进。
* 每个字符有稳定身份 ``draft_items.id``；插入贡献新的身份，删除记录被遮去
  的身份集合。位置一律按 Unicode 码点计数，删除区间为半开 ``[start, end)``。
* 操作以 ``(draft_id, editor, op_no)`` 唯一；同操作号同载荷重试不再修改，
  换载荷冲突。全部落 SQLite，重启后依然有效。
* 每个被接受的操作生成一个 ``draft_versions`` 完整版本（文字 + 可见字符
  身份顺序），供任意历史版本继续修改或制片采纳。
* 插入位置解析为"所依据版本"里的左右字符身份：新字符放在右字符身份之前。
  因此两端字符之后被删也不丢字；同一旧间隙的并发插入按服务接受先后整体
  连接，绝不与别人的插入文本交错。
* 删除只遮去操作者所依据版本里选中的字符身份，之后别人插入的字符不受影响。
* 撤回只把自己的插入字符置为不可见，或恢复被自己删除遮去、且仍未被其他
  有效删除遮住的字符；不会以整段旧文本覆盖当前稿。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from fastapi import HTTPException

OP_INSERT = "INSERT"
OP_DELETE = "DELETE"
OP_REVOKE = "REVOKE"

ST_ACTIVE = "ACTIVE"
ST_REVOKED = "REVOKED"
ST_APPLIED = "APPLIED"

# 可见判定：插入来源操作被撤回，或被任一仍有效删除遮住，即不可见。
_VISIBLE_PREDICATE = """
    NOT (
        (i.op_id IS NOT NULL AND
         (SELECT o.status FROM draft_ops o WHERE o.id = i.op_id) <> 'ACTIVE')
        OR EXISTS (
            SELECT 1 FROM draft_delete_targets t
            JOIN draft_ops d ON d.id = t.op_id
            WHERE t.item_id = i.id AND d.status = 'ACTIVE'
        )
    )
"""


# --------------------------------------------------------------------------- #
# 账号 / 草稿基础读取
# --------------------------------------------------------------------------- #


def load_account(conn: sqlite3.Connection, username: str,
                 role: str | None = None) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM accounts WHERE username=?", (username,)
    ).fetchone()
    if row is None:
        raise HTTPException(404, f"账号 {username} 不存在")
    if role is not None and row["role"] != role:
        raise HTTPException(403, f"账号 {username} 不是{role}，无权执行该操作")
    return dict(row)


def get_draft(conn: sqlite3.Connection, draft_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
    if row is None:
        raise HTTPException(404, f"草稿 {draft_id} 不存在")
    return dict(row)


def get_version(conn: sqlite3.Connection, draft_id: int,
                version: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM draft_versions WHERE draft_id=? AND version=?",
        (draft_id, version),
    ).fetchone()
    if row is None:
        raise HTTPException(404, f"草稿 {draft_id} 不存在版本 {version}")
    return dict(row)


def visible_ids(conn: sqlite3.Connection, draft_id: int) -> list[int]:
    rows = conn.execute(
        f"""SELECT i.id FROM draft_items i
            WHERE i.draft_id=? AND {_VISIBLE_PREDICATE}
            ORDER BY i.ord, i.id""",
        (draft_id,),
    ).fetchall()
    return [r["id"] for r in rows]


def _all_ids_in_order(conn: sqlite3.Connection, draft_id: int) -> list[int]:
    rows = conn.execute(
        "SELECT id FROM draft_items WHERE draft_id=? ORDER BY ord, id",
        (draft_id,),
    ).fetchall()
    return [r["id"] for r in rows]


def _chars(conn: sqlite3.Connection, draft_id: int) -> dict[int, str]:
    rows = conn.execute(
        "SELECT id, char FROM draft_items WHERE draft_id=?", (draft_id,)
    ).fetchall()
    return {r["id"]: r["char"] for r in rows}


def _snapshot(conn: sqlite3.Connection, draft_id: int, version: int,
              op_id: int | None) -> dict[str, Any]:
    ids = visible_ids(conn, draft_id)
    chars = _chars(conn, draft_id)
    text = "".join(chars[i] for i in ids)
    conn.execute(
        """INSERT INTO draft_versions(draft_id,version,text,visible_ids,op_id)
           VALUES(?,?,?,?,?)""",
        (draft_id, version, text, json.dumps(ids), op_id),
    )
    return {"version": version, "text": text, "visible_ids": ids}


# --------------------------------------------------------------------------- #
# 草稿创建
# --------------------------------------------------------------------------- #


def create_draft(conn: sqlite3.Connection, split_row: sqlite3.Row) -> tuple[dict, bool]:
    """为拆段创建草稿；已有则原样返回，不覆盖其演进。"""
    existing = conn.execute(
        "SELECT * FROM drafts WHERE split_id=?", (split_row["id"],)
    ).fetchone()
    if existing is not None:
        return dict(existing), False

    cur = conn.execute(
        "INSERT INTO drafts(split_id, program_id, line_id) VALUES(?,?,?)",
        (split_row["id"], split_row["program_id"], split_row["line_id"]),
    )
    draft_id = cur.lastrowid
    ids: list[int] = []
    for index, ch in enumerate(split_row["text"]):
        item = conn.execute(
            """INSERT INTO draft_items(draft_id, ord, char, op_id, origin_index)
               VALUES(?,?,?,NULL,?)""",
            (draft_id, index, ch, index),
        )
        ids.append(item.lastrowid)
    _snapshot(conn, draft_id, 1, None)
    row = conn.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
    return dict(row), True


# --------------------------------------------------------------------------- #
# 请求载荷 / 幂等
# --------------------------------------------------------------------------- #


def _canonical(payload: dict[str, Any]) -> tuple[str, str]:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))
    return text, hashlib.sha256(text.encode("utf-8")).hexdigest()


def _idempotent_lookup(conn: sqlite3.Connection, draft_id: int, editor: str,
                       op_no: str, payload_hash: str) -> sqlite3.Row | None:
    row = conn.execute(
        "SELECT * FROM draft_ops WHERE draft_id=? AND editor=? AND op_no=?",
        (draft_id, editor, op_no),
    ).fetchone()
    if row is None:
        return None
    if row["payload_hash"] != payload_hash:
        raise HTTPException(
            409,
            f"操作号 {op_no} 已用于不同载荷；同一操作号不能改载荷",
        )
    return row


def op_view(conn: sqlite3.Connection, row: sqlite3.Row,
             idempotent: bool) -> dict[str, Any]:
    revoked_by = conn.execute(
        "SELECT id FROM draft_ops WHERE revoke_target=? AND kind='REVOKE'",
        (row["id"],),
    ).fetchone()
    out = {
        "op_id": row["id"],
        "draft_id": row["draft_id"],
        "editor": row["editor"],
        "op_no": row["op_no"],
        "kind": row["kind"],
        "base_version": row["base_version"],
        "result_version": row["result_version"],
        "status": row["status"],
        "revoked_by": revoked_by["id"] if revoked_by else None,
        "idempotent": idempotent,
    }
    if row["kind"] == OP_INSERT:
        out.update(position=row["position"], text=row["insert_text"],
                   left_anchor=row["left_anchor"],
                   right_anchor=row["right_anchor"])
    elif row["kind"] == OP_DELETE:
        payload = json.loads(row["payload_json"])
        out.update(start=payload["start"], end=payload["end"],
                   length=row["del_length"])
    else:
        out["target_op_id"] = row["revoke_target"]
    return out


def version_view(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    out = {
        "version": row["version"],
        "text": row["text"],
        "op_id": row["op_id"],
        "created_at": row["created_at"],
    }
    if row["op_id"] is not None:
        op = conn.execute(
            "SELECT editor, op_no, kind FROM draft_ops WHERE id=?",
            (row["op_id"],),
        ).fetchone()
        if op is not None:
            out.update(editor=op["editor"], op_no=op["op_no"], kind=op["kind"])
    else:
        out.update(editor=None, op_no=None, kind="INITIAL")
    return out


def draft_view(conn: sqlite3.Connection, draft: dict[str, Any]) -> dict[str, Any]:
    version_row = get_version(conn, draft["id"], draft["current_version"])
    split = conn.execute(
        "SELECT * FROM splits WHERE id=?", (draft["split_id"],)
    ).fetchone()
    return {
        "draft_id": draft["id"],
        "split_id": draft["split_id"],
        "program_id": draft["program_id"],
        "line_id": draft["line_id"],
        "version": draft["current_version"],
        "text": version_row["text"],
        "created_at": draft["created_at"],
        "live_version": split["live_version"] if split else None,
        "live_text": split["text"] if split else None,
    }


# --------------------------------------------------------------------------- #
# 插入 / 删除 / 撤回
# --------------------------------------------------------------------------- #


def submit_insert(conn: sqlite3.Connection, draft_id: int, editor: str,
                  op_no: str, base_version: int, position: int,
                  text: str) -> dict[str, Any]:
    draft = get_draft(conn, draft_id)
    load_account(conn, editor, "editor")
    payload = {"kind": OP_INSERT, "base_version": base_version,
               "position": position, "text": text}
    payload_json, payload_hash = _canonical(payload)
    existing = _idempotent_lookup(conn, draft_id, editor, op_no, payload_hash)
    if existing is not None:
        return op_view(conn, existing, idempotent=True)

    if not text:
        raise HTTPException(422, "插入文本不能为空")
    base = get_version(conn, draft_id, base_version)
    base_ids = json.loads(base["visible_ids"])
    if len(base_ids) != len(base["text"]):
        raise HTTPException(500, "草稿版本字符身份与文字不一致")
    if position < 0 or position > len(base_ids):
        raise HTTPException(
            422, f"插入位置 {position} 越界；依据版本 {base_version} 长度为 "
                 f"{len(base_ids)}"
        )

    left_anchor = base_ids[position - 1] if position > 0 else 0
    right_anchor = base_ids[position] if position < len(base_ids) else -1

    result_version = draft["current_version"] + 1
    cur = conn.execute(
        """INSERT INTO draft_ops(
               draft_id, editor, op_no, kind, base_version, result_version,
               status, payload_hash, payload_json,
               insert_text, position, left_anchor, right_anchor)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (draft_id, editor, op_no, OP_INSERT, base_version, result_version,
         ST_ACTIVE, payload_hash, payload_json,
         text, position, left_anchor, right_anchor),
    )
    op_id = cur.lastrowid

    new_ids: list[int] = []
    for offset, ch in enumerate(text):
        item = conn.execute(
            """INSERT INTO draft_items(draft_id, ord, char, op_id, origin_index)
               VALUES(?,?,?,?,?)""",
            (draft_id, -1 - offset, ch, op_id, offset),
        )
        new_ids.append(item.lastrowid)

    all_ids = _all_ids_in_order(conn, draft_id)
    new_set = set(new_ids)
    # 新字符当前 ord 为负数，排序末尾；先剔除再按锚点插入
    all_ids = [i for i in all_ids if i not in new_set]
    if right_anchor == -1:
        at = len(all_ids)
    else:
        try:
            at = all_ids.index(right_anchor)
        except ValueError:  # pragma: no cover - 身份不灭，不应发生
            raise HTTPException(500, "右锚点字符身份丢失")
    final_ids = all_ids[:at] + new_ids + all_ids[at:]
    for ord_, item_id in enumerate(final_ids):
        conn.execute("UPDATE draft_items SET ord=? WHERE id=?", (ord_, item_id))

    conn.execute("UPDATE drafts SET current_version=? WHERE id=?",
                 (result_version, draft_id))
    _snapshot(conn, draft_id, result_version, op_id)
    row = conn.execute("SELECT * FROM draft_ops WHERE id=?", (op_id,)).fetchone()
    return op_view(conn, row, idempotent=False)


def submit_delete(conn: sqlite3.Connection, draft_id: int, editor: str,
                  op_no: str, base_version: int, start: int,
                  end: int) -> dict[str, Any]:
    draft = get_draft(conn, draft_id)
    load_account(conn, editor, "editor")
    payload = {"kind": OP_DELETE, "base_version": base_version,
               "start": start, "end": end}
    payload_json, payload_hash = _canonical(payload)
    existing = _idempotent_lookup(conn, draft_id, editor, op_no, payload_hash)
    if existing is not None:
        return op_view(conn, existing, idempotent=True)

    base = get_version(conn, draft_id, base_version)
    base_ids = json.loads(base["visible_ids"])
    if start < 0 or end > len(base_ids) or start >= end:
        raise HTTPException(
            422,
            f"删除区间 [{start},{end}) 非法；依据版本 {base_version} 长度为 "
            f"{len(base_ids)}，需 0<=start<end<=长度",
        )

    targets = base_ids[start:end]
    result_version = draft["current_version"] + 1
    cur = conn.execute(
        """INSERT INTO draft_ops(
               draft_id, editor, op_no, kind, base_version, result_version,
               status, payload_hash, payload_json, del_length)
           VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (draft_id, editor, op_no, OP_DELETE, base_version, result_version,
         ST_ACTIVE, payload_hash, payload_json, end - start),
    )
    op_id = cur.lastrowid
    for item_id in targets:
        conn.execute(
            "INSERT INTO draft_delete_targets(op_id, item_id) VALUES(?,?)",
            (op_id, item_id),
        )
    conn.execute("UPDATE drafts SET current_version=? WHERE id=?",
                 (result_version, draft_id))
    _snapshot(conn, draft_id, result_version, op_id)
    row = conn.execute("SELECT * FROM draft_ops WHERE id=?", (op_id,)).fetchone()
    return op_view(conn, row, idempotent=False)


def submit_revoke(conn: sqlite3.Connection, draft_id: int, editor: str,
                  op_no: str, target_op: int) -> dict[str, Any]:
    draft = get_draft(conn, draft_id)
    load_account(conn, editor, "editor")
    payload = {"kind": OP_REVOKE, "target_op": target_op}
    payload_json, payload_hash = _canonical(payload)
    existing = _idempotent_lookup(conn, draft_id, editor, op_no, payload_hash)
    if existing is not None:
        return op_view(conn, existing, idempotent=True)

    target = conn.execute(
        "SELECT * FROM draft_ops WHERE id=?", (target_op,)
    ).fetchone()
    if target is None or target["draft_id"] != draft_id:
        raise HTTPException(404, f"操作 {target_op} 不属于草稿 {draft_id}")
    if target["editor"] != editor:
        raise HTTPException(403, "不能撤回其他编辑的操作")
    if target["kind"] == OP_REVOKE:
        raise HTTPException(409, "不支持撤回的撤回")
    if target["status"] != ST_ACTIVE:
        raise HTTPException(409, f"操作 {target_op} 已被撤回，不能重复撤回")

    result_version = draft["current_version"] + 1
    cur = conn.execute(
        """INSERT INTO draft_ops(
               draft_id, editor, op_no, kind, base_version, result_version,
               status, payload_hash, payload_json, revoke_target)
           VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (draft_id, editor, op_no, OP_REVOKE, draft["current_version"],
         result_version, ST_APPLIED, payload_hash, payload_json, target_op),
    )
    revoke_id = cur.lastrowid
    conn.execute("UPDATE draft_ops SET status=? WHERE id=?",
                 (ST_REVOKED, target_op))
    conn.execute("UPDATE drafts SET current_version=? WHERE id=?",
                 (result_version, draft_id))
    _snapshot(conn, draft_id, result_version, revoke_id)
    row = conn.execute("SELECT * FROM draft_ops WHERE id=?", (revoke_id,)).fetchone()
    return op_view(conn, row, idempotent=False)


# --------------------------------------------------------------------------- #
# 查询
# --------------------------------------------------------------------------- #


def list_versions(conn: sqlite3.Connection, draft_id: int) -> list[dict[str, Any]]:
    get_draft(conn, draft_id)
    rows = conn.execute(
        "SELECT * FROM draft_versions WHERE draft_id=? ORDER BY version",
        (draft_id,),
    ).fetchall()
    return [version_view(conn, r) for r in rows]


def list_ops(conn: sqlite3.Connection, draft_id: int) -> list[dict[str, Any]]:
    get_draft(conn, draft_id)
    rows = conn.execute(
        "SELECT * FROM draft_ops WHERE draft_id=? ORDER BY id", (draft_id,)
    ).fetchall()
    return [op_view(conn, r, idempotent=False) for r in rows]


# --------------------------------------------------------------------------- #
# 制片采纳：草稿版本 → 直播稿
# --------------------------------------------------------------------------- #


def adopt(conn: sqlite3.Connection, split_id: int, draft_id: int,
          draft_version: int, expected_live_version: int,
          actor: str) -> dict[str, Any]:
    load_account(conn, actor, "producer")
    split = conn.execute("SELECT * FROM splits WHERE id=?", (split_id,)).fetchone()
    if split is None:
        raise HTTPException(404, f"拆段 {split_id} 不存在")
    draft = conn.execute(
        "SELECT * FROM drafts WHERE id=? AND split_id=?", (draft_id, split_id)
    ).fetchone()
    if draft is None:
        raise HTTPException(404, f"草稿 {draft_id} 不属于拆段 {split_id}")
    version = conn.execute(
        "SELECT * FROM draft_versions WHERE draft_id=? AND version=?",
        (draft_id, draft_version),
    ).fetchone()
    if version is None:
        raise HTTPException(404, f"草稿 {draft_id} 不存在版本 {draft_version}")

    if split["status"] != "FREE":
        raise HTTPException(
            409,
            f"拆段 {split_id} 已处于 {split['status']}（已发到编码器），拒绝采纳",
        )
    if split["live_version"] != expected_live_version:
        raise HTTPException(
            409,
            f"直播稿版本已从预期 {expected_live_version} 变为 "
            f"{split['live_version']}，拒绝采纳",
        )

    new_live_version = split["live_version"] + 1
    conn.execute(
        "UPDATE splits SET text=?, live_version=? WHERE id=?",
        (version["text"], new_live_version, split_id),
    )
    return {
        "split_id": split_id,
        "draft_id": draft_id,
        "draft_version": draft_version,
        "text": version["text"],
        "live_version": new_live_version,
        "previous_live_version": split["live_version"],
    }
