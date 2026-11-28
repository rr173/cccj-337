"""直播字幕服务 HTTP 层。

不做语音识别、不渲染视频；只管理稿/拆段、稿钟→节目钟调整、半开放播出窗
与固定批的发出/回执/交回，并提供制片查询。另有与直播稿/协作草稿独立的
播前密稿托管（收存/按编号取原文/全局撤回/工作区备份与恢复）。
"""
from __future__ import annotations

import os
import sqlite3
import sys
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Response
from pydantic import BaseModel, Field, model_validator

from . import collab, secrets_store, timing
from .crypto import CryptoBox, MasterKeyUnavailable, load_or_create_key
from .db import Database
from .vault import VaultStore

# --------------------------------------------------------------------------- #
# 请求模型
# --------------------------------------------------------------------------- #


class ProgramCreate(BaseModel):
    code: str = Field(min_length=1)
    name: str = Field(min_length=1)
    grid_ms: int = Field(gt=0)
    anchor_script: int = Field(ge=0)
    anchor_program: int = Field(ge=0)


class SplitIn(BaseModel):
    idx: int = Field(ge=0)
    s_start: int
    s_end: int
    text: str = Field(min_length=1)


class LineIn(BaseModel):
    code: str = Field(min_length=1)
    s_start: int
    s_end: int
    splits: list[SplitIn]

    @model_validator(mode="after")
    def _check(self):
        if self.s_start >= self.s_end:
            raise ValueError("台词区间必须为正长度半开区间")
        if not self.splits:
            raise ValueError("台词至少要有一个独立字幕拆段")
        ordered = sorted(self.splits, key=lambda x: x.s_start)
        if ordered[0].s_start != self.s_start or ordered[-1].s_end != self.s_end:
            raise ValueError("字幕拆段必须恰好铺满台词区间")
        for sp in ordered:
            if sp.s_start >= sp.s_end:
                raise ValueError("拆段必须为正长度")
        for a, b in zip(ordered, ordered[1:]):
            if a.s_end != b.s_start:
                raise ValueError("字幕拆段必须首尾相接、无缝无叠地铺满台词")
        idxs = [sp.idx for sp in self.splits]
        if len(set(idxs)) != len(idxs):
            raise ValueError("拆段序号不能重复")
        return self


class SkipIn(BaseModel):
    s_start: int
    s_end: int
    note: str = ""

    @model_validator(mode="after")
    def _check(self):
        if self.s_start >= self.s_end:
            raise ValueError("跳过段必须为正长度半开区间")
        return self


class AnchorIn(BaseModel):
    s_time: int = Field(ge=0)
    p_time: int = Field(ge=0)
    note: str = ""


class SplitPatch(BaseModel):
    text: str = Field(min_length=1)


class WindowIn(BaseModel):
    p_start: int
    p_end: int
    note: str = ""

    @model_validator(mode="after")
    def _check(self):
        if self.p_start >= self.p_end:
            raise ValueError("播出窗必须为正长度半开区间")
        return self


class BatchRef(BaseModel):
    batch_id: int = Field(gt=0)
    detail: str = ""


# --------------------------------------------------------------------------- #
# 协作请求模型
# --------------------------------------------------------------------------- #


class DraftCreate(BaseModel):
    editor: str = Field(min_length=1)


class InsertIn(BaseModel):
    editor: str = Field(min_length=1)
    op_no: str = Field(min_length=1)
    base_version: int = Field(ge=1)
    position: int = Field(ge=0)
    text: str = Field(min_length=1)


class DeleteIn(BaseModel):
    editor: str = Field(min_length=1)
    op_no: str = Field(min_length=1)
    base_version: int = Field(ge=1)
    start: int = Field(ge=0)
    end: int = Field(ge=0)


class RevokeIn(BaseModel):
    editor: str = Field(min_length=1)
    op_no: str = Field(min_length=1)
    target_op: int = Field(gt=0)


class AdoptIn(BaseModel):
    draft_id: int = Field(gt=0)
    draft_version: int = Field(ge=1)
    expected_live_version: int = Field(ge=1)
    producer: str = Field(min_length=1)


# --------------------------------------------------------------------------- #
# 密稿托管请求模型
# --------------------------------------------------------------------------- #


class SecretDepositIn(BaseModel):
    text: str = Field(min_length=1)
    operator: str = Field(default="duty-producer", min_length=1)


class SecretWithdrawIn(BaseModel):
    operator: str = Field(default="duty-producer", min_length=1)


# --------------------------------------------------------------------------- #
# 应用工厂
# --------------------------------------------------------------------------- #


def create_app(db_path: str | None = None,
               vault_dir: str | None = None,
               vault: VaultStore | None = None,
               reconcile_on_startup: bool = True) -> FastAPI:
    app = FastAPI(title="直播字幕服务", version="1.0.0")
    db = Database(db_path)
    app.state.db = db

    if vault_dir is None:
        vault_dir = os.environ.get(
            "VAULT_DIR",
            os.path.join(os.path.dirname(os.path.abspath(db.path)), "vault"),
        )
    app.state.vault = vault if vault is not None else VaultStore(vault_dir)
    key_path = os.path.join(vault_dir, "master.key")
    try:
        app.state.crypto = CryptoBox(load_or_create_key(key_path))
    except MasterKeyUnavailable as exc:
        raise RuntimeError(str(exc)) from exc
    app.state.secrets = secrets_store.SecretService(
        db, app.state.vault, app.state.crypto
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # 重启即对账：清理崩溃残留 staging，强制执行墓碑中的撤回决定
        if reconcile_on_startup:
            _app.state.secrets.reconcile()
        yield

    app.router.lifespan_context = lifespan

    def get_db() -> Database:
        return app.state.db

    def get_secrets() -> secrets_store.SecretService:
        return app.state.secrets

    # ------------------------------------------------------------------ #
    # 序列化辅助
    # ------------------------------------------------------------------ #

    def _batch_payload(conn, window_row, batch_row, reused: bool) -> dict[str, Any]:
        items = conn.execute(
            """SELECT s.id AS split_id, s.line_id, l.code AS line_code,
                      s.idx, s.s_start, s.s_end,
                      COALESCE(bi.snap_text, s.text) AS text
               FROM batch_items bi
               JOIN splits s ON s.id = bi.split_id
               JOIN lines l ON l.id = s.line_id
               WHERE bi.batch_id=?
               ORDER BY s.s_start, s.id""",
            (batch_row["id"],),
        ).fetchall()
        anchors = timing.load_anchors(db, window_row["program_id"])
        skips = timing.load_skips(db, window_row["program_id"])
        return {
            "window_id": window_row["id"],
            "batch_id": batch_row["id"],
            "seq": batch_row["seq"],
            "window_status": window_row["status"],
            "p_start": window_row["p_start"],
            "p_end": window_row["p_end"],
            "reused": reused,
            "items": [
                {
                    "split_id": r["split_id"],
                    "line_id": r["line_id"],
                    "line_code": r["line_code"],
                    "idx": r["idx"],
                    "s_start": r["s_start"],
                    "s_end": r["s_end"],
                    "p_start": timing.map_s_to_p(r["s_start"], anchors, skips),
                    "p_end": timing.map_s_to_p(r["s_end"], anchors, skips),
                    "text": r["text"],
                }
                for r in items
            ],
        }

    def _current_batch(conn, window_id: int):
        return conn.execute(
            "SELECT * FROM batches WHERE window_id=? ORDER BY seq DESC LIMIT 1",
            (window_id,),
        ).fetchone()

    def _log_receipt(conn, window_id, batch_id, kind, accepted, detail):
        conn.execute(
            """INSERT INTO receipts(window_id, batch_id, kind, accepted, detail)
               VALUES(?,?,?,?,?)""",
            (window_id, batch_id, kind, 1 if accepted else 0, detail),
        )

    # ------------------------------------------------------------------ #
    # 节目与稿
    # ------------------------------------------------------------------ #

    @app.post("/programs", status_code=201)
    def create_program(body: ProgramCreate, d: Database = Depends(get_db)):
        with d.lock(), d.tx() as conn:
            try:
                cur = conn.execute(
                    """INSERT INTO programs(code,name,grid_ms,anchor_script,anchor_program)
                       VALUES(?,?,?,?,?)""",
                    (body.code, body.name, body.grid_ms,
                     body.anchor_script, body.anchor_program),
                )
            except sqlite3.IntegrityError:
                raise HTTPException(409, f"节目编号 {body.code} 已存在")
            pid = cur.lastrowid
        return {"program_id": pid}

    @app.post("/programs/{pid}/lines", status_code=201)
    def add_line(pid: int, body: LineIn, d: Database = Depends(get_db)):
        with d.lock(), d.tx() as conn:
            timing.load_program(d, pid)  # 404 校验
            try:
                cur = conn.execute(
                    "INSERT INTO lines(program_id,code,s_start,s_end) VALUES(?,?,?,?)",
                    (pid, body.code, body.s_start, body.s_end),
                )
            except sqlite3.IntegrityError:
                raise HTTPException(409, f"台词编号 {body.code} 已存在")
            line_id = cur.lastrowid
            for sp in sorted(body.splits, key=lambda x: x.s_start):
                conn.execute(
                    """INSERT INTO splits(line_id,program_id,idx,s_start,s_end,text)
                       VALUES(?,?,?,?,?,?)""",
                    (line_id, pid, sp.idx, sp.s_start, sp.s_end, sp.text),
                )
        return {"line_id": line_id, "split_count": len(body.splits)}

    @app.get("/programs/{pid}/lines")
    def list_lines(pid: int, d: Database = Depends(get_db)):
        with d.lock():
            timing.load_program(d, pid)
            rows = d.conn.execute(
                """SELECT l.id AS line_id, l.code AS line_code, l.s_start, l.s_end,
                          s.id AS split_id, s.idx, s.s_start AS sp_start,
                          s.s_end AS sp_end, s.text, s.status, s.live_version
                   FROM lines l JOIN splits s ON s.line_id=l.id
                   WHERE l.program_id=?
                   ORDER BY l.s_start, s.idx""",
                (pid,),
            ).fetchall()
        lines: dict[int, dict] = {}
        for r in rows:
            line = lines.setdefault(r["line_id"], {
                "line_id": r["line_id"], "line_code": r["line_code"],
                "s_start": r["s_start"], "s_end": r["s_end"], "splits": [],
            })
            line["splits"].append({
                "split_id": r["split_id"], "idx": r["idx"],
                "s_start": r["sp_start"], "s_end": r["sp_end"],
                "text": r["text"], "status": r["status"],
                "live_version": r["live_version"],
            })
        return {"lines": list(lines.values())}

    # ------------------------------------------------------------------ #
    # 调整：跳过段 / 锚点
    # ------------------------------------------------------------------ #

    @app.post("/programs/{pid}/skips", status_code=201)
    def add_skip(pid: int, body: SkipIn, d: Database = Depends(get_db)):
        with d.lock(), d.tx() as conn:
            program = timing.load_program(d, pid)
            cur_anchors = timing.load_anchors(d, pid, program)
            cur_skips = timing.load_skips(d, pid)
            splits = timing.load_splits(d, pid)
            windows = timing.load_windows(d, pid)
            new_skip = timing.Skip(body.s_start, body.s_end, body.note)
            cand_skips = sorted(cur_skips + [new_skip], key=lambda k: k.s_start)
            timing.validate_adjustment(
                cur_anchors, cur_skips, cur_anchors, cand_skips, splits, windows
            )
            cur = conn.execute(
                "INSERT INTO skips(program_id,s_start,s_end,note) VALUES(?,?,?,?)",
                (pid, body.s_start, body.s_end, body.note),
            )
            skip_id = cur.lastrowid
        return {"skip_id": skip_id}

    @app.post("/programs/{pid}/anchors", status_code=201)
    def add_anchor(pid: int, body: AnchorIn, d: Database = Depends(get_db)):
        with d.lock(), d.tx() as conn:
            program = timing.load_program(d, pid)
            cur_anchors = timing.load_anchors(d, pid, program)
            cur_skips = timing.load_skips(d, pid)
            if any(a.s_time == body.s_time for a in cur_anchors):
                raise HTTPException(409, f"稿钟 {body.s_time} 上已存在锚点")
            splits = timing.load_splits(d, pid)
            windows = timing.load_windows(d, pid)
            new_anchor = timing.Anchor(body.s_time, body.p_time, body.note)
            cand_anchors = sorted(cur_anchors + [new_anchor], key=lambda a: a.s_time)
            timing.validate_adjustment(
                cur_anchors, cur_skips, cand_anchors, cur_skips, splits, windows
            )
            try:
                cur = conn.execute(
                    "INSERT INTO anchors(program_id,s_time,p_time,note) VALUES(?,?,?,?)",
                    (pid, body.s_time, body.p_time, body.note),
                )
            except sqlite3.IntegrityError:
                raise HTTPException(409, f"稿钟 {body.s_time} 上已存在锚点")
            anchor_id = cur.lastrowid
        return {"anchor_id": anchor_id}

    # ------------------------------------------------------------------ #
    # 迟到口播更正：只改仍可更正拆段的文字
    # ------------------------------------------------------------------ #

    @app.patch("/splits/{split_id}")
    def correct_split(split_id: int, body: SplitPatch, d: Database = Depends(get_db)):
        with d.lock(), d.tx() as conn:
            row = conn.execute(
                "SELECT * FROM splits WHERE id=?", (split_id,)
            ).fetchone()
            if row is None:
                raise HTTPException(404, f"拆段 {split_id} 不存在")
            if row["status"] != timing.ST_FREE:
                raise HTTPException(
                    409,
                    f"拆段 {split_id} 已{row['status']}，内容不可回写",
                )
            conn.execute(
                "UPDATE splits SET text=?, live_version=live_version+1 WHERE id=?",
                (body.text, split_id),
            )
            live_version = conn.execute(
                "SELECT live_version FROM splits WHERE id=?", (split_id,)
            ).fetchone()["live_version"]
        return {"split_id": split_id, "text": body.text,
                "live_version": live_version}
    # ------------------------------------------------------------------ #
    # 播出窗 / 固定批协议
    # ------------------------------------------------------------------ #

    @app.post("/programs/{pid}/windows")
    def request_window(pid: int, body: WindowIn, response: Response,
                       d: Database = Depends(get_db)):
        with d.lock(), d.tx() as conn:
            program = timing.load_program(d, pid)
            grid = program["grid_ms"]
            if body.p_start % grid != 0 or body.p_end % grid != 0:
                raise HTTPException(
                    422, f"播出窗边界必须按网格 {grid}ms 对齐"
                )

            existing = conn.execute(
                "SELECT * FROM windows WHERE program_id=? AND p_start=? AND p_end=?",
                (pid, body.p_start, body.p_end),
            ).fetchone()

            if existing is not None and existing["status"] in timing.LOCKED_WINDOW_STATES:
                # 同一播出窗有未交回的批：重试/重复请求返回同一个固定批
                batch_row = _current_batch(conn, existing["id"])
                response.status_code = 200
                return _batch_payload(conn, existing, batch_row, reused=True)

            anchors = timing.load_anchors(d, pid, program)
            skips = timing.load_skips(d, pid)

            # 与已锁定窗冲突检查（半开，相邻允许）
            for w in timing.load_windows(d, pid):
                if w.status not in timing.LOCKED_WINDOW_STATES:
                    continue
                if body.p_start < w.p_end and w.p_start < body.p_end:
                    raise HTTPException(409, f"与已锁定播出窗#{w.id} 重叠")

            if existing is not None:
                # 此前已交回（完全未播）的同界窗：获准替换，复用窗记录、发新批
                window_row = existing
                conn.execute(
                    "UPDATE windows SET status=?, note=? WHERE id=?",
                    (timing.W_ISSUED, body.note, window_row["id"]),
                )
                window_row = conn.execute(
                    "SELECT * FROM windows WHERE id=?", (window_row["id"],)
                ).fetchone()
                seq = (_current_batch(conn, window_row["id"])["seq"] or 0) + 1
                reused = False
                status_code_note = "replaced-after-return"
            else:
                cur = conn.execute(
                    "INSERT INTO windows(program_id,p_start,p_end,note) VALUES(?,?,?,?)",
                    (pid, body.p_start, body.p_end, body.note),
                )
                window_row = conn.execute(
                    "SELECT * FROM windows WHERE id=?", (cur.lastrowid,)
                ).fetchone()
                seq = 1
                reused = False
                status_code_note = ""

            batch_cur = conn.execute(
                "INSERT INTO batches(program_id,window_id,seq,note) VALUES(?,?,?,?)",
                (pid, window_row["id"], seq, status_code_note),
            )
            batch_id = batch_cur.lastrowid

            # 归属规则：拆段映射后的节目钟起点落在本半开窗 [p_start,p_end) 内
            picked = []
            for sp in timing.load_splits(d, pid):
                if sp.status != timing.ST_FREE:
                    continue
                if not timing.split_survives(sp, skips):
                    continue
                p0 = timing.map_s_to_p(sp.s_start, anchors, skips)
                if body.p_start <= p0 < body.p_end:
                    picked.append((sp, p0))
            for sp, _ in picked:
                conn.execute(
                    """UPDATE splits SET status=?, window_id=?, batch_id=?
                       WHERE id=?""",
                    (timing.ST_FROZEN, window_row["id"], batch_id, sp.id),
                )
                conn.execute(
                    "INSERT INTO batch_items(batch_id,split_id,snap_text) "
                    "VALUES(?,?,?)",
                    (batch_id, sp.id, sp.text),
                )
            batch_row = conn.execute(
                "SELECT * FROM batches WHERE id=?", (batch_id,)
            ).fetchone()
            payload = _batch_payload(conn, window_row, batch_row, reused=reused)
        response.status_code = 201
        return payload

    @app.get("/programs/{pid}/windows")
    def list_windows(pid: int, d: Database = Depends(get_db)):
        with d.lock():
            timing.load_program(d, pid)
            rows = d.conn.execute(
                """SELECT w.*, (SELECT MAX(seq) FROM batches b WHERE b.window_id=w.id) AS seq
                   FROM windows w WHERE w.program_id=? ORDER BY w.p_start""",
                (pid,),
            ).fetchall()
        return {"windows": [dict(r) for r in rows]}

    @app.get("/windows/{window_id}")
    def get_window(window_id: int, d: Database = Depends(get_db)):
        with d.lock(), d.tx() as conn:
            window_row = conn.execute(
                "SELECT * FROM windows WHERE id=?", (window_id,)
            ).fetchone()
            if window_row is None:
                raise HTTPException(404, f"播出窗 {window_id} 不存在")
            batch_row = _current_batch(conn, window_id)
            return _batch_payload(conn, window_row, batch_row, reused=True)

    @app.post("/windows/{window_id}/receipt")
    def played_receipt(window_id: int, body: BatchRef, d: Database = Depends(get_db)):
        """明确"已播"回执。只有与当前批编号相符、且窗未交回时才入播出证据。"""
        with d.lock(), d.tx() as conn:
            window_row = conn.execute(
                "SELECT * FROM windows WHERE id=?", (window_id,)
            ).fetchone()
            if window_row is None:
                raise HTTPException(404, f"播出窗 {window_id} 不存在")
            batch_row = _current_batch(conn, window_id)

            if window_row["status"] == timing.W_CONFIRMED:
                if batch_row and body.batch_id == batch_row["id"]:
                    _log_receipt(conn, window_id, body.batch_id,
                                 "PLAYED", True, "幂等重复回执：" + body.detail)
                    return {"window_id": window_id, "status": timing.W_CONFIRMED,
                            "accepted": True, "idempotent": True}
                _log_receipt(conn, window_id, body.batch_id,
                             "PLAYED", False, "旧批回执，窗已确认新批")
                raise HTTPException(409, "与批编号不符的旧回执不能确认当前内容")

            if window_row["status"] == timing.W_RETURNED:
                _log_receipt(conn, window_id, body.batch_id,
                             "PLAYED", False, "批已证明完全未播并交回")
                raise HTTPException(409, "该批已明确证明完全未播并交回，不能再确认已播")

            # ISSUED
            if not batch_row or body.batch_id != batch_row["id"]:
                _log_receipt(conn, window_id, body.batch_id,
                             "PLAYED", False, "批编号与当前固定批不符")
                raise HTTPException(409, "回执批编号与该窗当前固定批不符，拒绝确认")

            conn.execute(
                "UPDATE windows SET status=? WHERE id=?",
                (timing.W_CONFIRMED, window_id),
            )
            conn.execute(
                "UPDATE splits SET status=? WHERE window_id=? AND status=?",
                (timing.ST_CONFIRMED, window_id, timing.ST_FROZEN),
            )
            _log_receipt(conn, window_id, body.batch_id,
                         "PLAYED", True, body.detail)
        return {"window_id": window_id, "status": timing.W_CONFIRMED,
                "accepted": True}

    @app.post("/windows/{window_id}/return")
    def return_batch(window_id: int, body: BatchRef, d: Database = Depends(get_db)):
        """编码器明确证明某批**完全未播**并交回；交回后该窗才能被替换。"""
        with d.lock(), d.tx() as conn:
            window_row = conn.execute(
                "SELECT * FROM windows WHERE id=?", (window_id,)
            ).fetchone()
            if window_row is None:
                raise HTTPException(404, f"播出窗 {window_id} 不存在")
            batch_row = _current_batch(conn, window_id)

            if window_row["status"] == timing.W_RETURNED:
                if batch_row and body.batch_id == batch_row["id"]:
                    return {"window_id": window_id, "status": timing.W_RETURNED,
                            "accepted": True, "idempotent": True}
                raise HTTPException(409, "交回批编号与该窗批记录不符")

            if window_row["status"] == timing.W_CONFIRMED:
                _log_receipt(conn, window_id, body.batch_id,
                             "UNPLAYED_RETURN", False, "窗已入播出证据，拒绝交回")
                raise HTTPException(409, "窗已凭明确已播回执入播出证据，不能交回")

            if not batch_row or body.batch_id != batch_row["id"]:
                _log_receipt(conn, window_id, body.batch_id,
                             "UNPLAYED_RETURN", False, "批编号不符，拒绝交回")
                raise HTTPException(409, "交回批编号与该窗当前固定批不符")

            # 释放该批拆段，使其重新可更正/可被后续批收录
            conn.execute(
                """UPDATE splits SET status=?, window_id=NULL, batch_id=NULL
                   WHERE batch_id=?""",
                (timing.ST_FREE, body.batch_id),
            )
            conn.execute(
                "UPDATE windows SET status=? WHERE id=?",
                (timing.W_RETURNED, window_id),
            )
            _log_receipt(conn, window_id, body.batch_id,
                         "UNPLAYED_RETURN", True, body.detail)
        return {"window_id": window_id, "status": timing.W_RETURNED,
                "accepted": True}

    # ------------------------------------------------------------------ #
    # 多人协作草稿
    # ------------------------------------------------------------------ #

    @app.get("/accounts")
    def list_accounts(d: Database = Depends(get_db)):
        with d.lock():
            rows = d.conn.execute(
                "SELECT * FROM accounts ORDER BY role, username"
            ).fetchall()
        return {"accounts": [dict(r) for r in rows]}

    @app.post("/splits/{split_id}/draft")
    def open_draft(split_id: int, body: DraftCreate, response: Response,
                   d: Database = Depends(get_db)):
        """为拆段创建协作草稿：取其当前文字为初版；已存在则原样返回。"""
        with d.lock(), d.tx() as conn:
            collab.load_account(conn, body.editor, "editor")
            split = conn.execute(
                "SELECT * FROM splits WHERE id=?", (split_id,)
            ).fetchone()
            if split is None:
                raise HTTPException(404, f"拆段 {split_id} 不存在")
            draft, created = collab.create_draft(conn, split)
            view = collab.draft_view(conn, draft)
        response.status_code = 201 if created else 200
        return {**view, "created": created}

    @app.get("/programs/{pid}/drafts")
    def list_drafts(pid: int, d: Database = Depends(get_db)):
        with d.lock():
            timing.load_program(d, pid)
            rows = d.conn.execute(
                "SELECT * FROM drafts WHERE program_id=? ORDER BY id", (pid,)
            ).fetchall()
            drafts = [collab.draft_view(d.conn, dict(r)) for r in rows]
        return {"drafts": drafts}

    @app.get("/drafts/{draft_id}")
    def get_draft(draft_id: int, d: Database = Depends(get_db)):
        with d.lock():
            draft = collab.get_draft(d.conn, draft_id)
            return collab.draft_view(d.conn, draft)

    @app.get("/drafts/{draft_id}/versions")
    def draft_versions(draft_id: int, d: Database = Depends(get_db)):
        with d.lock():
            return {"draft_id": draft_id,
                    "versions": collab.list_versions(d.conn, draft_id)}

    @app.get("/drafts/{draft_id}/versions/{version}")
    def draft_version(draft_id: int, version: int,
                      d: Database = Depends(get_db)):
        with d.lock():
            collab.get_draft(d.conn, draft_id)
            row = collab.get_version(d.conn, draft_id, version)
            return collab.version_view(d.conn, row)

    @app.get("/drafts/{draft_id}/ops")
    def draft_ops(draft_id: int, d: Database = Depends(get_db)):
        with d.lock():
            return {"draft_id": draft_id, "ops": collab.list_ops(d.conn, draft_id)}

    @app.get("/splits/{split_id}/live")
    def split_live(split_id: int, d: Database = Depends(get_db)):
        """直播稿当前文字与版本（直接改稿/采纳都会推进 live_version）。"""
        with d.lock():
            row = d.conn.execute(
                "SELECT * FROM splits WHERE id=?", (split_id,)
            ).fetchone()
            if row is None:
                raise HTTPException(404, f"拆段 {split_id} 不存在")
            draft = d.conn.execute(
                "SELECT id FROM drafts WHERE split_id=?", (split_id,)
            ).fetchone()
        return {
            "split_id": split_id,
            "text": row["text"],
            "live_version": row["live_version"],
            "status": row["status"],
            "window_id": row["window_id"],
            "batch_id": row["batch_id"],
            "draft_id": draft["id"] if draft else None,
        }

    @app.post("/drafts/{draft_id}/insert")
    def draft_insert(draft_id: int, body: InsertIn, response: Response,
                     d: Database = Depends(get_db)):
        with d.lock(), d.tx() as conn:
            out = collab.submit_insert(
                conn, draft_id, body.editor, body.op_no,
                body.base_version, body.position, body.text,
            )
        response.status_code = 200 if out["idempotent"] else 201
        return out

    @app.post("/drafts/{draft_id}/delete")
    def draft_delete(draft_id: int, body: DeleteIn, response: Response,
                     d: Database = Depends(get_db)):
        with d.lock(), d.tx() as conn:
            out = collab.submit_delete(
                conn, draft_id, body.editor, body.op_no,
                body.base_version, body.start, body.end,
            )
        response.status_code = 200 if out["idempotent"] else 201
        return out

    @app.post("/drafts/{draft_id}/revoke")
    def draft_revoke(draft_id: int, body: RevokeIn, response: Response,
                     d: Database = Depends(get_db)):
        with d.lock(), d.tx() as conn:
            out = collab.submit_revoke(
                conn, draft_id, body.editor, body.op_no, body.target_op,
            )
        response.status_code = 200 if out["idempotent"] else 201
        return out

    @app.post("/splits/{split_id}/adopt")
    def adopt_draft(split_id: int, body: AdoptIn,
                    d: Database = Depends(get_db)):
        with d.lock(), d.tx() as conn:
            return collab.adopt(
                conn, split_id, body.draft_id, body.draft_version,
                body.expected_live_version, body.producer,
            )

    # ------------------------------------------------------------------ #
    # 制片查询
    # ------------------------------------------------------------------ #

    def _split_view(conn, r, anchors, skips) -> dict[str, Any]:
        return {
            "split_id": r["id"],
            "line_id": r["line_id"],
            "line_code": r["line_code"],
            "idx": r["idx"],
            "s_start": r["s_start"],
            "s_end": r["s_end"],
            "p_start": timing.map_s_to_p(r["s_start"], anchors, skips),
            "p_end": timing.map_s_to_p(r["s_end"], anchors, skips),
            "text": r["text"],
            "status": r["status"],
            "window_id": r["window_id"],
            "batch_id": r["batch_id"],
        }

    @app.get("/programs/{pid}/report")
    def producer_report(pid: int, d: Database = Depends(get_db)):
        """分四类呈现：画面已确认显示 / 已发未确认 / 仍可更正 / 被跳过切断。

        每个拆段在任一时刻只有一个状态，且确认只认当前批，跨窗迟到回执
        不可能把同一字幕内容重复算成两次播出。
        """
        with d.lock():
            program = timing.load_program(d, pid)
            anchors = timing.load_anchors(d, pid, program)
            skips = timing.load_skips(d, pid)
            rows = d.conn.execute(
                """SELECT s.*, l.code AS line_code FROM splits s
                   JOIN lines l ON l.id=s.line_id
                   WHERE s.program_id=? ORDER BY s.s_start, s.id""",
                (pid,),
            ).fetchall()

        confirmed, issued, correctable, cut = [], [], [], []
        for r in rows:
            view = _split_view(d.conn, r, anchors, skips)
            if r["status"] == timing.ST_CONFIRMED:
                confirmed.append(view)
            elif r["status"] == timing.ST_FROZEN:
                issued.append(view)
            elif timing.split_survives(timing.Split(**{
                    k: r[k] for k in
                    ("id", "line_id", "idx", "s_start", "s_end",
                     "text", "status", "window_id", "batch_id")}), skips):
                correctable.append(view)
            else:
                cut.append(view)

        all_ids = [v["split_id"] for bucket in (confirmed, issued, correctable, cut)
                   for v in bucket]
        assert len(all_ids) == len(set(all_ids)), "拆段被重复归类"
        return {
            "program_id": pid,
            "confirmed_on_air": confirmed,
            "issued_unconfirmed": issued,
            "correctable": correctable,
            "cut_by_skip": cut,
            "counts": {
                "confirmed": len(confirmed),
                "issued": len(issued),
                "correctable": len(correctable),
                "cut": len(cut),
            },
        }

    @app.get("/programs/{pid}/schedule")
    def schedule(pid: int, d: Database = Depends(get_db)):
        """仍可更正拆段按当前映射排出的节目钟时刻（供更正/排窗参考）。"""
        with d.lock():
            program = timing.load_program(d, pid)
            anchors = timing.load_anchors(d, pid, program)
            skips = timing.load_skips(d, pid)
            rows = d.conn.execute(
                """SELECT s.*, l.code AS line_code FROM splits s
                   JOIN lines l ON l.id=s.line_id
                   WHERE s.program_id=? ORDER BY s.s_start, s.id""",
                (pid,),
            ).fetchall()
        items = []
        for r in rows:
            if r["status"] != timing.ST_FREE:
                continue
            sp = timing.Split(**{k: r[k] for k in
                                 ("id", "line_id", "idx", "s_start", "s_end",
                                  "text", "status", "window_id", "batch_id")})
            items.append({
                **_split_view(d.conn, r, anchors, skips),
                "survives": timing.split_survives(sp, skips),
            })
        return {"program_id": pid, "items": items}

    # ------------------------------------------------------------------ #
    # 播前密稿托管（独立于直播稿与协作草稿）
    # ------------------------------------------------------------------ #

    @app.post("/programs/{pid}/secrets", status_code=201)
    def deposit_secret(pid: int, body: SecretDepositIn,
                       s: secrets_store.SecretService = Depends(get_secrets)):
        """按节目收存一份密稿原文，返回稳定的密稿编号。

        每次收存都生成独立 DEK；同文字的两份密稿编号不同、可分别撤回。
        """
        return s.deposit(pid, body.text, body.operator)

    @app.get("/programs/{pid}/secrets")
    def list_secrets(pid: int,
                     s: secrets_store.SecretService = Depends(get_secrets)):
        return s.list_docs(pid)

    @app.get("/secrets/{doc_id}")
    def get_secret(doc_id: int,
                   s: secrets_store.SecretService = Depends(get_secrets)):
        """按编号取原文；已全局撤回返回 410，只给编号/节目/收存与撤回时间。"""
        return s.get_doc(doc_id)

    @app.post("/secrets/{doc_id}/withdraw")
    def withdraw_secret(doc_id: int, body: SecretWithdrawIn,
                        s: secrets_store.SecretService = Depends(get_secrets)):
        """全局撤回：主库与所有备份资料中的原文材料同步销毁，可安全重试。"""
        return s.withdraw(doc_id, body.operator)

    @app.post("/secret-backups", status_code=201)
    def create_secret_backup(
            s: secrets_store.SecretService = Depends(get_secrets)):
        """创建一份工作区备份（仅密文），返回稳定备份编号。"""
        return s.create_backup()

    @app.get("/secret-backups/{backup_id}")
    def get_secret_backup(backup_id: str,
                          s: secrets_store.SecretService = Depends(get_secrets)):
        return s.get_backup(backup_id)

    @app.post("/secret-backups/{backup_id}/restore")
    def restore_secret_backup(
            backup_id: str,
            s: secrets_store.SecretService = Depends(get_secrets)):
        """在空工作区恢复备份；已撤回编号只恢复元数据，不交付原文。"""
        return s.restore(backup_id)

    return app


# uvicorn app.main:app 直接启动时装配默认应用；测试/库内 import 不落盘建库。
if "uvicorn" in sys.modules or os.environ.get("SUBTITLE_AUTO_APP") == "1":
    app = create_app()
