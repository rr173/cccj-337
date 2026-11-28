"""字幕委外译制 HTTP 服务。

可**单独启动**，与既有直播字幕服务共用同一个 SQLite 工作区：

```bash
SUBTITLE_DB=/var/lib/subtitle/sub.db \\
  uvicorn app.outsource_service:app --host 0.0.0.0 --port 8002
```

职责：制片设定节目预算、向外部译者派单（锁定每项原文与直播稿版本）、
译者逐项送审、制片逐项验收/退回、取消整单未验收部分、到截止时刻未送审自动
失效、直播稿版本推进导致的旧版本委外失效，以及制片核对与交付查询。

所有变更请求都带 ``op_no``（操作号），以 ``(身份, 操作号)`` 幂等：同号同载荷
重试返回原结果（含原失败结果），同号换载荷 409。结果与操作记录同事务落盘，
重启后仍可继续办理。

本服务只记录应付，不对接实际支付。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field

from . import outsource as core
from . import outsource_schema as S
from .db import Database

# --------------------------------------------------------------------------- #
# 请求模型
# --------------------------------------------------------------------------- #

StrictNonNeg = Annotated[int, Field(strict=True, ge=0)]
StrictPos = Annotated[int, Field(strict=True, ge=1)]


class _FailedOp(Exception):
    """业务失败：用于回滚当前事务，再单独记录失败结果。"""

    def __init__(self, exc: HTTPException):
        super().__init__(str(exc.detail))
        self.exc = exc


class _PayloadMismatch(Exception):
    """同一操作号换了载荷。"""


class BudgetSetIn(BaseModel):
    producer: str = Field(min_length=1)
    op_no: str = Field(min_length=1)
    budget_cents: StrictNonNeg


class AccountCreateIn(BaseModel):
    op_no: str = Field(min_length=1)
    username: str = Field(min_length=1)
    role: str = Field(pattern="^(producer|translator)$")
    display_name: str = ""


class DispatchItemIn(BaseModel):
    split_id: StrictPos
    quote_cents: StrictPos


class DispatchIn(BaseModel):
    producer: str = Field(min_length=1)
    op_no: str = Field(min_length=1)
    program_id: StrictPos
    translator: str = Field(min_length=1)
    target_lang: str = Field(min_length=1, max_length=32)
    deadline: Any
    items: list[DispatchItemIn] = Field(min_length=1)


class SubmitIn(BaseModel):
    translator: str = Field(min_length=1)
    op_no: str = Field(min_length=1)
    text: str


class ProducerOpIn(BaseModel):
    producer: str = Field(min_length=1)
    op_no: str = Field(min_length=1)


class ReturnIn(ProducerOpIn):
    reason: str = ""


class ActorOpIn(BaseModel):
    actor: str = Field(min_length=1)
    op_no: str = Field(min_length=1)


# --------------------------------------------------------------------------- #
# 应用工厂
# --------------------------------------------------------------------------- #


def create_outsource_app(db_path: str | None = None,
                         now_fn=None) -> FastAPI:
    app = FastAPI(title="字幕委外译制服务", version="1.0.0")
    db = Database(db_path)
    app.state.db = db
    if now_fn is None:
        now_fn = core.now_ms_default
    app.state.now_ms = now_fn
    S.ensure_schema(db)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        S.ensure_schema(db)
        core.prepare_writes(db, now_fn)
        yield

    app.router.lifespan_context = lifespan

    def get_db() -> Database:
        return app.state.db

    def now() -> int:
        return app.state.now_ms()

    # ------------------------------------------------------------------ #
    # 幂等账本
    # ------------------------------------------------------------------ #

    def _hash(payload: Any) -> tuple[str, str]:
        text = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))
        return text, hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _run_write(actor: str, op_no: str, action: str, payload: Any,
                   handler) -> Response:
        """同一 (身份, 操作号) 只执行一次；结果（含业务失败）持久记账。

        检查账本、执行业务写、记录结果在同一个 ``BEGIN IMMEDIATE`` 事务里
        完成：跨进程/多实例并发下同一操作号也只会落定一次。业务 4xx 也记账
        （业务写入整体回滚，只落失败结果），重试返回**原结果**；5xx 不记账，
        客户端可换号重试。
        """
        payload_json, payload_hash = _hash(payload)
        ts = now()
        # 进程内一把写锁串行化共享连接；跨进程/多实例由 BEGIN IMMEDIATE
        # 的数据库写锁兜底，同一操作号在两条路径上都只落定一次。
        failure = None
        try:
            with db.lock(), db.tx() as conn:
                row = conn.execute(
                    "SELECT * FROM outsource_ops WHERE actor=? AND op_no=?",
                    (actor, op_no),
                ).fetchone()
                if row is not None:
                    if row["payload_hash"] != payload_hash:
                        raise _PayloadMismatch(op_no)
                    return _replay(row)
                try:
                    status_code, body = handler(conn, ts)
                except HTTPException as exc:
                    if exc.status_code >= 500:
                        raise
                    failure = exc
                except sqlite3.IntegrityError as exc:
                    failure = HTTPException(409, f"数据冲突，整单拒绝：{exc}")
                if failure is not None:
                    # 让本事务整体回滚（业务侧任何部分修改都不落盘），
                    # 再在独立事务里只记下失败结果。
                    raise _FailedOp(failure)
                conn.execute(
                    """INSERT INTO outsource_ops(
                           actor, op_no, action, payload_hash, payload_json,
                           status_code, body_json, created_at_ms)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (actor, op_no, action, payload_hash, payload_json,
                     status_code, _dump(body), ts),
                )
        except _PayloadMismatch:
            raise HTTPException(
                409, f"操作号 {op_no} 已用于不同载荷；同一操作号不能改载荷"
            )
        except _FailedOp as exc:
            # 业务事务已回滚；单独记账失败结果，保证同号重试取回原结果
            exc_detail = exc.exc.detail
            with db.lock(), db.tx() as conn:
                conn.execute(
                    """INSERT OR IGNORE INTO outsource_ops(
                           actor, op_no, action, payload_hash, payload_json,
                           status_code, body_json, created_at_ms)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (actor, op_no, action, payload_hash, payload_json,
                     exc.exc.status_code, _dump({"detail": exc_detail}), ts),
                )
            return _response(exc.exc.status_code, {"detail": exc_detail})
        return _response(status_code, body)

    def _dump(body: Any) -> str:
        return json.dumps(body, ensure_ascii=False, sort_keys=True)

    def _replay(row) -> Response:
        body = json.loads(row["body_json"])
        if row["status_code"] < 400:
            if isinstance(body, dict):
                body = {**body, "idempotent": True}
        return _response(int(row["status_code"]), body)

    def _response(status_code: int, body: Any) -> Response:
        return Response(
            content=_dump(body), status_code=status_code,
            media_type="application/json",
        )

    def _read(fn):
        """只读入口：先落定时间/版本导致的失效，再在一致快照上查询。"""
        with db.lock(), db.tx() as conn:
            S.settle(conn, now())
            return fn(conn)

    # ------------------------------------------------------------------ #
    # 身份
    # ------------------------------------------------------------------ #

    @app.get("/health")
    def health():
        with db.lock():
            n = db.conn.execute(
                "SELECT COUNT(*) AS n FROM programs").fetchone()["n"]
        return {"status": "ok", "service": "outsource", "program_count": n}

    @app.get("/accounts")
    def accounts():
        return _read(lambda conn: {"accounts": core.list_accounts(conn)})

    @app.post("/accounts")
    def create_account(body: AccountCreateIn):
        def handler(conn, ts):
            return 200, core.create_account(
                conn, body.username, body.role, body.display_name)
        # 操作号只在制片身份下唯一；创建制片账号需引导期，故用系统保留身份
        return _run_write("_admin", body.op_no, "CREATE_ACCOUNT",
                          body.model_dump(), handler)

    # ------------------------------------------------------------------ #
    # 预算
    # ------------------------------------------------------------------ #

    @app.put("/programs/{pid}/budget")
    def set_budget(pid: int, body: BudgetSetIn):
        def handler(conn, ts):
            return core.set_budget(
                conn, pid, body.producer, body.budget_cents, ts)
        return _run_write(body.producer, body.op_no, f"SET_BUDGET:{pid}",
                          {"program_id": pid, **body.model_dump()}, handler)

    @app.get("/programs/{pid}/budget")
    def get_budget(pid: int):
        return _read(lambda conn: (
            core.load_program(conn, pid), core.budget_summary(conn, pid))[1])

    # ------------------------------------------------------------------ #
    # 派单 / 译单
    # ------------------------------------------------------------------ #

    @app.post("/orders")
    def dispatch(body: DispatchIn):
        payload = body.model_dump()
        # deadline 既可以是整数毫秒，也可以是 ISO 文本；按原值入哈希
        def handler(conn, ts):
            return core.dispatch(conn, payload | {"op_no": body.op_no}, ts)
        return _run_write(body.producer, body.op_no, "DISPATCH", payload,
                          handler)

    @app.get("/orders")
    def list_orders(actor: str, program_id: int | None = None,
                    status: str | None = None,
                    translator: str | None = None):
        return _read(lambda conn: core.list_orders(
            conn, actor, program_id, status, translator))

    @app.get("/orders/{order_id}")
    def get_order(order_id: int, actor: str):
        return _read(lambda conn: core.get_order(conn, order_id, actor))

    @app.post("/orders/{order_id}/cancel")
    def cancel_order(order_id: int, body: ProducerOpIn):
        def handler(conn, ts):
            return core.cancel_order(conn, order_id, body.producer, ts)
        return _run_write(body.producer, body.op_no, f"CANCEL:{order_id}",
                          {"order_id": order_id, **body.model_dump()}, handler)

    @app.get("/items")
    def list_items(actor: str, program_id: int | None = None,
                   status: str | None = None, target_lang: str | None = None,
                   order_id: int | None = None):
        return _read(lambda conn: core.list_items(
            conn, actor, program_id, status, target_lang, order_id))

    @app.get("/items/{item_id}")
    def get_item(item_id: int, actor: str):
        def read(conn):
            acct = core.require_actor(conn, actor)
            row = core.load_item(conn, item_id)
            if acct["role"] == S.ROLE_TRANSLATOR:
                order = conn.execute(
                    "SELECT translator FROM outsource_orders WHERE id=?",
                    (row["order_id"],),
                ).fetchone()
                if order["translator"] != actor:
                    raise HTTPException(403, "译者只能查看派给自己的委外项")
            return core.item_view(row)
        return _read(read)

    # ------------------------------------------------------------------ #
    # 译者送审 / 制片验收、退回
    # ------------------------------------------------------------------ #

    @app.post("/items/{item_id}/submit")
    def submit_item(item_id: int, body: SubmitIn):
        def handler(conn, ts):
            return core.submit_item(conn, item_id, body.translator,
                                    body.text, ts)
        return _run_write(body.translator, body.op_no, f"SUBMIT:{item_id}",
                          {"item_id": item_id, **body.model_dump()}, handler)

    @app.post("/items/{item_id}/accept")
    def accept_item(item_id: int, body: ProducerOpIn):
        def handler(conn, ts):
            return core.accept_item(conn, item_id, body.producer, ts)
        return _run_write(body.producer, body.op_no, f"ACCEPT:{item_id}",
                          {"item_id": item_id, **body.model_dump()}, handler)

    @app.post("/items/{item_id}/return")
    def return_item(item_id: int, body: ReturnIn):
        def handler(conn, ts):
            return core.return_item(conn, item_id, body.producer,
                                    body.reason, ts)
        return _run_write(body.producer, body.op_no, f"RETURN:{item_id}",
                          {"item_id": item_id, **body.model_dump()}, handler)

    # ------------------------------------------------------------------ #
    # 制片查询 / 交付
    # ------------------------------------------------------------------ #

    @app.get("/programs/{pid}/report")
    def report(pid: int):
        return _read(lambda conn: core.program_report(conn, pid, now()))

    @app.get("/programs/{pid}/deliverables")
    def deliverables(pid: int, lang: str):
        return _read(lambda conn: core.deliverables(conn, pid, lang, now()))

    @app.get("/splits/{split_id}/translation")
    def split_translation(split_id: int, lang: str):
        return _read(lambda conn: core.split_translation(
            conn, split_id, lang, now()))

    return app


# uvicorn app.outsource_service:app 直接启动时装配默认应用；测试/库内 import
# 不落盘建库。
if "uvicorn" in sys.modules or os.environ.get("SUBTITLE_AUTO_APP") == "1":
    app = create_outsource_app()
