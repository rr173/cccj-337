"""字幕委外译制服务的端到端测试。

覆盖需求叙事：
* 预算非负、分项报价为正、截止时刻晚于派单；
* 派单锁定原文与直播稿版本、整单足额占用、跨节目/重复拆段/冲突/余额不足
  整单拒绝；
* 译者只看/只操作自己的译单；
* 送审、验收、退回、取消整单未验收部分；
* 截止未送审失效、按时送审可截止后验收；
* 直接改稿/采纳推进版本 → 旧版本未验收立即失效（已送审也不能验收），
  已验收转为应付且永不扣回；
* 操作号幂等（含失败结果）、同号换载荷 409；
* 并发派单/改稿/验收/超时以服务落定结果为准，不超支、不重复计应付；
* 重启后仍可核对与续办。
"""
from __future__ import annotations

import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.outsource_service import create_outsource_app

DAY = 86_400_000


class Clock:
    def __init__(self, start: int = 1_800_000_000_000):
        self.now = start

    def __call__(self) -> int:
        return self.now

    def advance(self, ms: int) -> None:
        self.now += ms


@pytest.fixture()
def env(tmp_path):
    """既有直播字幕服务 + 独立启动的委外服务，共用同一个 SQLite 工作区。"""
    db = str(tmp_path / "workspace.db")
    clock = Clock()
    main_app = create_app(db)
    main = TestClient(main_app)
    main.__enter__()
    out_app = create_outsource_app(db, now_fn=clock)
    out = TestClient(out_app)
    out.__enter__()

    pid = main.post("/programs", json={
        "code": "E01", "name": "直播一期", "grid_ms": 1000,
        "anchor_script": 0, "anchor_program": 0,
    }).json()["program_id"]
    main.post(f"/programs/{pid}/lines", json={
        "code": "L1", "s_start": 0, "s_end": 3000,
        "splits": [
            {"idx": 0, "s_start": 0, "s_end": 1000, "text": "开场甲"},
            {"idx": 1, "s_start": 1000, "s_end": 2000, "text": "中段乙"},
            {"idx": 2, "s_start": 2000, "s_end": 3000, "text": "收尾丙"},
        ],
    })
    splits = [s["split_id"] for s in
              main.get(f"/programs/{pid}/lines").json()["lines"][0]["splits"]]
    yield {
        "main": main, "out": out, "pid": pid, "splits": splits,
        "clock": clock, "db": db, "tmp": tmp_path,
        "main_app": main_app, "out_app": out_app,
    }
    out.__exit__(None, None, None)
    main.__exit__(None, None, None)


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #


def set_budget(env, cents, op="b1", producer="producer"):
    return env["out"].put(f"/programs/{env['pid']}/budget", json={
        "producer": producer, "op_no": op, "budget_cents": cents})


def deadline(env, days=1):
    return env["clock"].now + days * DAY


def dispatch(env, items, *, lang="es", translator="translator_es", op="d1",
             pid=None, producer="producer", deadline_value=None):
    return env["out"].post("/orders", json={
        "producer": producer, "op_no": op,
        "program_id": pid if pid is not None else env["pid"],
        "translator": translator, "target_lang": lang,
        "deadline": deadline_value if deadline_value is not None else deadline(env),
        "items": items,
    })


def one(env, split_index, quote, **kw):
    return dispatch(env, [{"split_id": env["splits"][split_index],
                           "quote_cents": quote}], **kw)


def submit(env, item_id, text="译稿", op=None, translator="translator_es"):
    return env["out"].post(f"/items/{item_id}/submit", json={
        "translator": translator, "op_no": op or f"s{item_id}", "text": text})


def accept(env, item_id, op=None, producer="producer"):
    return env["out"].post(f"/items/{item_id}/accept", json={
        "producer": producer, "op_no": op or f"a{item_id}"})


def ret(env, item_id, op=None, reason=""):
    return env["out"].post(f"/items/{item_id}/return", json={
        "producer": "producer", "op_no": op or f"r{item_id}", "reason": reason})


def cancel(env, order_id, op=None):
    return env["out"].post(f"/orders/{order_id}/cancel", json={
        "producer": "producer", "op_no": op or f"c{order_id}"})


def budget(env):
    return env["out"].get(f"/programs/{env['pid']}/budget").json()


def report(env):
    return env["out"].get(f"/programs/{env['pid']}/report").json()


def edit_live(env, split_index, text="新稿"):
    return env["main"].patch(f"/splits/{env['splits'][split_index]}",
                             json={"text": text})


# --------------------------------------------------------------------------- #
# 预算与派单基础
# --------------------------------------------------------------------------- #


def test_budget_non_negative_and_immutable(env):
    r = set_budget(env, -1)
    assert r.status_code == 422
    r = set_budget(env, 1000)
    assert r.status_code == 201, r.text
    assert r.json()["available_cents"] == 1000
    assert r.json()["held_cents"] == r.json()["payable_cents"] == 0
    # 预算一经设定不可改；同值重复设定幂等
    assert set_budget(env, 2000, op="b2").status_code == 409
    same = set_budget(env, 1000, op="b1")
    assert same.status_code == 201 and same.json()["idempotent"] is True

    # 非整数（浮点 / 字符串）预算被拒
    r = env["out"].put(f"/programs/{env['pid']}/budget", json={
        "producer": "producer", "op_no": "bx", "budget_cents": 10.5})
    assert r.status_code == 422


def test_quotes_must_be_positive_integers(env):
    set_budget(env, 1000)
    for bad in (0, -5):
        r = dispatch(env, [{"split_id": env["splits"][0],
                            "quote_cents": bad}], op=f"d{bad}")
        assert r.status_code == 422, r.text
    r = env["out"].post("/orders", json={
        "producer": "producer", "op_no": "dfloat", "program_id": env["pid"],
        "translator": "translator_es", "target_lang": "es",
        "deadline": deadline(env),
        "items": [{"split_id": env["splits"][0], "quote_cents": 10.5}]})
    assert r.status_code == 422


def test_deadline_must_be_after_dispatch(env):
    set_budget(env, 1000)
    for bad in (env["clock"].now, env["clock"].now - 1):
        r = one(env, 0, 100, op=f"d{bad}", deadline_value=bad)
        assert r.status_code == 422, r.text
    # ISO 字符串截止时刻也支持
    iso = "2030-01-01T00:00:00Z"
    r = one(env, 0, 100, op="diso", deadline_value=iso)
    assert r.status_code == 201, r.text


def test_dispatch_locks_source_text_and_version(env):
    set_budget(env, 1000)
    r = one(env, 0, 100)
    assert r.status_code == 201, r.text
    item = r.json()["items"][0]
    assert item["source_text"] == "开场甲"
    assert item["source_live_version"] == 1
    assert item["status"] == "OPEN"
    assert r.json()["status"] == "ACTIVE"
    assert r.json()["quote_total_cents"] == 100
    # 译者在送审前即能查到自己接单时的原文
    own = env["out"].get(f"/items/{item['item_id']}?actor=translator_es")
    assert own.status_code == 200
    assert own.json()["source_text"] == "开场甲"
    assert budget(env)["held_cents"] == 100
    assert budget(env)["available_cents"] == 900


def test_whole_order_must_be_affordable(env):
    set_budget(env, 250)
    r = dispatch(env, [
        {"split_id": env["splits"][0], "quote_cents": 100},
        {"split_id": env["splits"][1], "quote_cents": 200},
    ])
    assert r.status_code == 409
    assert "余额不足" in r.json()["detail"]
    # 整单拒绝：没有任何项落库、预算未占用
    assert budget(env)["held_cents"] == 0
    assert env["out"].get(f"/items?actor=producer").json()["items"] == []


def test_cross_program_and_duplicate_split_rejected(env):
    set_budget(env, 1000)
    pid2 = env["main"].post("/programs", json={
        "code": "E02", "name": "另一期", "grid_ms": 1000,
        "anchor_script": 0, "anchor_program": 0,
    }).json()["program_id"]
    env["main"].post(f"/programs/{pid2}/lines", json={
        "code": "X1", "s_start": 0, "s_end": 1000,
        "splits": [{"idx": 0, "s_start": 0, "s_end": 1000, "text": "别期"}],
    })
    foreign = env["main"].get(f"/programs/{pid2}/lines").json()["lines"][0][
        "splits"][0]["split_id"]
    r = dispatch(env, [{"split_id": foreign, "quote_cents": 10}], op="df")
    assert r.status_code == 403

    sid = env["splits"][0]
    r = dispatch(env, [{"split_id": sid, "quote_cents": 10},
                       {"split_id": sid, "quote_cents": 20}], op="dd")
    assert r.status_code == 422
    assert budget(env)["held_cents"] == 0


def test_same_split_same_version_same_lang_unique(env):
    set_budget(env, 1000)
    assert one(env, 0, 100, lang="es", op="d1").status_code == 201
    # 同 lang 冲突
    r = one(env, 0, 100, lang="es", op="d2")
    assert r.status_code == 409
    # 不同 lang 允许
    assert one(env, 0, 100, lang="fr", op="d3").status_code == 201
    # 不同拆段同 lang 允许
    assert one(env, 1, 100, lang="es", op="d4").status_code == 201
    assert budget(env)["held_cents"] == 300


def test_dispatch_requires_budget(env):
    r = one(env, 0, 100)
    assert r.status_code == 409


# --------------------------------------------------------------------------- #
# 身份隔离
# --------------------------------------------------------------------------- #


def test_translator_sees_only_own_orders(env):
    set_budget(env, 1000)
    o1 = one(env, 0, 100, translator="translator_es", op="d1").json()
    o2 = one(env, 1, 100, translator="translator_fr", lang="fr",
             op="d2").json()

    seen = env["out"].get("/orders?actor=translator_es").json()["orders"]
    assert [o["order_id"] for o in seen] == [o1["order_id"]]
    # 不能读别人的单，也不能替别人送审
    assert env["out"].get(
        f"/orders/{o2['order_id']}?actor=translator_es").status_code == 403
    item = o2["items"][0]["item_id"]
    r = submit(env, item, translator="translator_es")
    assert r.status_code == 403
    # 制片能看到全部
    all_seen = env["out"].get("/orders?actor=producer").json()["orders"]
    assert {o["order_id"] for o in all_seen} == {
        o1["order_id"], o2["order_id"]}
    # 导演/未知身份被拒
    assert env["out"].get("/orders?actor=ghost").status_code == 404


def test_translator_cannot_use_producer_endpoints(env):
    set_budget(env, 1000)
    order = one(env, 0, 100).json()
    item = order["items"][0]["item_id"]
    submit(env, item)
    r = accept(env, item, producer="translator_es")
    assert r.status_code == 403
    r = cancel(env, order["order_id"])
    # 制片可取消（确认上一调用未改变状态）
    assert r.status_code == 200


# --------------------------------------------------------------------------- #
# 送审 / 验收 / 退回 / 取消
# --------------------------------------------------------------------------- #


def test_submit_accept_turns_quote_into_payable(env):
    set_budget(env, 1000)
    order = one(env, 0, 100).json()
    item = order["items"][0]["item_id"]
    assert submit(env, item, text="Hola").json()["status"] == "SUBMITTED"
    assert budget(env)["held_cents"] == 100
    r = accept(env, item)
    assert r.status_code == 200
    assert r.json()["status"] == "ACCEPTED"
    assert r.json()["translation"] == "Hola"
    b = budget(env)
    assert b["held_cents"] == 0 and b["payable_cents"] == 100
    assert b["available_cents"] == 900


def test_return_releases_quote_and_cannot_accept_again(env):
    set_budget(env, 100)
    order = one(env, 0, 100).json()
    item = order["items"][0]["item_id"]
    submit(env, item)
    r = ret(env, item, reason="术语不准")
    assert r.status_code == 200 and r.json()["status"] == "RETURNED"
    assert budget(env)["held_cents"] == 0
    assert accept(env, item).status_code == 409
    # 退回释放后，可以重新派单
    r = one(env, 0, 100, op="d2")
    assert r.status_code == 201, r.text


def test_cancel_order_cancels_only_unaccepted(env):
    set_budget(env, 1000)
    order = dispatch(env, [
        {"split_id": env["splits"][0], "quote_cents": 100},
        {"split_id": env["splits"][1], "quote_cents": 200},
    ]).json()
    a, b = (i["item_id"] for i in order["items"])
    submit(env, a)
    accept(env, a)
    submit(env, b)
    r = cancel(env, order["order_id"])
    assert r.status_code == 200
    assert r.json()["status"] == "CANCELLED"
    statuses = {i["item_id"]: i["status"] for i in r.json()["items"]}
    assert statuses[a] == "ACCEPTED"      # 已验收不因取消整单扣回
    assert statuses[b] == "CANCELLED"
    budget_after = budget(env)
    assert budget_after["payable_cents"] == 100
    assert budget_after["held_cents"] == 0
    # 已取消的整单不能再送审/验收
    assert submit(env, b, op="sx").status_code == 409
    assert ret(env, b, op="rx").status_code == 409


def test_cannot_accept_unsubmitted(env):
    set_budget(env, 1000)
    item = one(env, 0, 100).json()["items"][0]["item_id"]
    assert accept(env, item).status_code == 409
    assert ret(env, item).status_code == 409


# --------------------------------------------------------------------------- #
# 超时失效
# --------------------------------------------------------------------------- #


def test_deadline_expires_unsent_items_but_not_submitted(env):
    set_budget(env, 1000)
    order = dispatch(env, [
        {"split_id": env["splits"][0], "quote_cents": 100},
        {"split_id": env["splits"][1], "quote_cents": 200},
    ], deadline_value=env["clock"].now + 10 * DAY).json()
    sent, unsent = (i["item_id"] for i in order["items"])
    submit(env, sent)

    env["clock"].advance(11 * DAY)
    rep = report(env)
    statuses = {i["item_id"]: i["status"] for i in rep["items"]}
    assert statuses[sent] == "SUBMITTED"     # 按时送审仍保留
    assert statuses[unsent] == "EXPIRED"     # 未送审失效
    assert rep["held_cents"] == 100          # 只占住已送审那项
    # 截止后仍可验收按时送审的项
    assert accept(env, sent).status_code == 200
    assert budget(env)["payable_cents"] == 100
    assert submit(env, unsent, op="late").status_code == 409


def test_expiry_releases_budget_for_new_dispatch(env):
    set_budget(env, 100)
    one(env, 0, 100, deadline_value=env["clock"].now + DAY)
    assert budget(env)["held_cents"] == 100
    env["clock"].advance(2 * DAY)
    assert budget(env)["held_cents"] == 0
    r = one(env, 0, 100, op="d-new")
    assert r.status_code == 201, r.text


# --------------------------------------------------------------------------- #
# 直播稿版本推进 → 旧版本委外失效
# --------------------------------------------------------------------------- #


def test_live_version_bump_voids_unaccepted_even_submitted(env):
    set_budget(env, 1000)
    order = dispatch(env, [
        {"split_id": env["splits"][0], "quote_cents": 100},
        {"split_id": env["splits"][1], "quote_cents": 200},
    ]).json()
    open_item = order["items"][0]["item_id"]
    sub_item = order["items"][1]["item_id"]
    submit(env, sub_item, text="viable?")

    # 既有改稿流程推进*同一拆段*直播稿版本 1 → 2；只失效该拆段的旧版本项
    r = edit_live(env, 0, "开场甲改")
    assert r.status_code == 200 and r.json()["live_version"] == 2
    rep = report(env)
    statuses = {i["item_id"]: i["status"] for i in rep["items"]}
    assert statuses[open_item] == "VOID"       # 未送审，失效
    assert statuses[sub_item] == "SUBMITTED"   # 另一拆段版本未变，仍在办
    assert rep["held_cents"] == 200
    # 旧版本已送审也不能再验收
    assert accept(env, open_item).status_code == 409
    # 旧版本也不能补送
    assert submit(env, open_item, op="late").status_code == 409
    # 但旧版已验收的仍可追账
    old = env["out"].get(
        f"/items/{open_item}?actor=translator_es").json()
    assert old["source_is_current"] is False

    # 推进第二个拆段的版本：其已送审项同样立即失效
    assert edit_live(env, 1, "中段乙改").status_code == 200
    st2 = {i["item_id"]: i["status"] for i in report(env)["items"]}
    assert st2[sub_item] == "VOID"
    assert accept(env, sub_item, op="a-sub").status_code == 409
    assert budget(env)["held_cents"] == 0


def test_adopt_also_voids_old_version(env):
    """从草稿采纳推进直播稿版本，同样使旧版本委外失效。"""
    set_budget(env, 1000)
    sid = env["splits"][0]
    did = env["main"].post(f"/splits/{sid}/draft",
                           json={"editor": "alice"}).json()["draft_id"]
    env["main"].post(f"/drafts/{did}/insert", json={
        "editor": "alice", "op_no": "i1", "base_version": 1,
        "position": 2, "text": "X"})
    order = one(env, 0, 100).json()
    item = order["items"][0]["item_id"]
    submit(env, item)
    live = env["main"].get(f"/splits/{sid}/live").json()
    r = env["main"].post(f"/splits/{sid}/adopt", json={
        "draft_id": did, "draft_version": 2,
        "expected_live_version": live["live_version"],
        "producer": "producer"})
    assert r.status_code == 200, r.text
    assert r.json()["live_version"] == 2
    assert report(env)["items"][0]["status"] == "VOID"
    assert accept(env, item).status_code == 409


def test_accepted_is_never_clawed_back(env):
    set_budget(env, 1000)
    order = dispatch(env, [
        {"split_id": env["splits"][0], "quote_cents": 100},
        {"split_id": env["splits"][1], "quote_cents": 200},
    ]).json()
    done, other = (i["item_id"] for i in order["items"])
    submit(env, done)
    accept(env, done)
    # 改稿推进版本、取消整单、重新派单都不扣回已验收报价
    edit_live(env, 0)
    env["out"].post(f"/orders/{order['order_id']}/cancel",
                    json={"producer": "producer", "op_no": "cx"})
    r = one(env, 0, 300, op="d3")
    assert r.status_code == 201, r.text
    b = budget(env)
    assert b["payable_cents"] == 100
    assert b["held_cents"] == 300
    assert b["available_cents"] == 600


# --------------------------------------------------------------------------- #
# 操作号幂等
# --------------------------------------------------------------------------- #


def test_op_no_idempotent_same_payload(env):
    set_budget(env, 1000)
    r1 = one(env, 0, 100, op="same")
    assert r1.status_code == 201
    r2 = one(env, 0, 100, op="same")
    assert r2.status_code == 201
    assert r2.json()["order_id"] == r1.json()["order_id"]
    assert r2.json()["idempotent"] is True
    # 只生成了一张单
    assert len(env["out"].get("/orders?actor=producer").json()["orders"]) == 1
    assert budget(env)["held_cents"] == 100
    # 同号换载荷冲突
    r3 = one(env, 1, 100, op="same")
    assert r3.status_code == 409


def test_failed_result_is_replayed_for_same_op(env):
    """同号同载荷取回原结果——包括原失败结果。"""
    set_budget(env, 1000)
    first = one(env, 0, 100, op="d-ok").json()
    # 同拆段同版本同语言再次派单：冲突失败
    r1 = one(env, 0, 100, op="d-fail", lang="es")
    assert r1.status_code == 409
    # 取消首单释放后，条件已允许重新派单；但同号重试仍返回原失败结果
    assert cancel(env, first["order_id"], op="c-ok").status_code == 200
    r2 = one(env, 0, 100, op="d-fail", lang="es")
    assert r2.status_code == 409 and r2.json()["detail"] == r1.json()["detail"]
    assert budget(env)["held_cents"] == 0
    # 换新操作号才能真的重新派单
    assert one(env, 0, 100, op="d-again", lang="es").status_code == 201


def test_void_decided_at_is_stamped_by_service_clock(env):
    set_budget(env, 1000)
    order = one(env, 0, 100).json()
    item = order["items"][0]["item_id"]
    edit_live(env, 0)
    env["clock"].advance(5 * 60_000)
    row = env["out"].get(f"/items/{item}?actor=producer").json()
    assert row["status"] == "VOID"
    assert row["decided_at_ms"] == env["clock"].now


def test_op_scope_per_identity(env):
    """操作号按身份隔离：不同身份可用同一个号，互不干扰。"""
    set_budget(env, 1000)  # 制片用 "b1"
    order = dispatch(env, [
        {"split_id": env["splits"][0], "quote_cents": 100},
        {"split_id": env["splits"][1], "quote_cents": 100},
    ], op="n1").json()      # 制片用 "n1"
    a, b = (i["item_id"] for i in order["items"])
    # 译者在同一 "n1" 上为两个不同项各送审一次：不同项属不同载荷，
    # 同一 (译者, 操作号) 不能换载荷 → 第二项必须换新号
    assert submit(env, a, op="n1", translator="translator_es").status_code == 200
    assert submit(env, b, op="n1", translator="translator_es").status_code == 409
    assert submit(env, b, op="n2", translator="translator_es").status_code == 200
    # 另一译者也用 "n1" 不冲突；制片须换新操作号派这张新单
    other = dispatch(env, [{"split_id": env["splits"][2],
                            "quote_cents": 100}],
                     op="n3", translator="translator_fr", lang="fr").json()
    assert submit(env, other["items"][0]["item_id"], op="n1",
                  translator="translator_fr").status_code == 200


def test_submit_and_accept_idempotent(env):
    set_budget(env, 1000)
    item = one(env, 0, 100).json()["items"][0]["item_id"]
    r1 = submit(env, item, text=" Uno", op="s1")
    r2 = submit(env, item, text=" Uno", op="s1")
    assert r1.status_code == r2.status_code == 200
    assert r2.json()["idempotent"] is True
    # 换载荷冲突
    assert submit(env, item, text="Dos", op="s1").status_code == 409
    a1 = accept(env, item, op="a1")
    a2 = accept(env, item, op="a1")
    assert a2.json()["status"] == "ACCEPTED" and a2.json()["idempotent"] is True
    assert budget(env)["payable_cents"] == 100


# --------------------------------------------------------------------------- #
# 制片查询与交付
# --------------------------------------------------------------------------- #


def test_report_and_deliverables_current_only(env):
    set_budget(env, 1000)
    order = dispatch(env, [
        {"split_id": env["splits"][0], "quote_cents": 100},
        {"split_id": env["splits"][1], "quote_cents": 200},
    ]).json()
    a, b = (i["item_id"] for i in order["items"])
    submit(env, a, text="Uno")
    accept(env, a)
    submit(env, b, text="Dos")
    accept(env, b)

    d = env["out"].get(
        f"/programs/{env['pid']}/deliverables?lang=es").json()
    assert {x["split_id"]: x["translation"] for x in d["deliverables"]} == {
        env["splits"][0]: "Uno", env["splits"][1]: "Dos"}
    assert d["stale_accepted_count"] == 0
    per = env["out"].get(
        f"/splits/{env['splits'][0]}/translation?lang=es").json()
    assert per["translation"] == "Uno" and per["source_live_version"] == 1

    # 推进版本后：已验收仍可追账，但不作为当前交付
    edit_live(env, 0)
    d2 = env["out"].get(
        f"/programs/{env['pid']}/deliverables?lang=es").json()
    assert [x["split_id"] for x in d2["deliverables"]] == [env["splits"][1]]
    assert d2["stale_accepted_count"] == 1
    assert env["out"].get(
        f"/splits/{env['splits'][0]}/translation?lang=es").status_code == 404
    rep = report(env)
    assert len(rep["stale_accepted"]) == 1
    assert rep["payable_cents"] == 300  # 旧版已验收照样计入应付
    payables = {p["split_id"]: p for p in rep["payables"]}
    assert payables[env["splits"][0]]["is_current_version"] is False
    assert payables[env["splits"][1]]["is_current_version"] is True
    assert sum(p["quote_cents"] for p in rep["payables"]) == 300


def test_report_item_fields(env):
    set_budget(env, 1000)
    order = one(env, 0, 250).json()
    item = order["items"][0]["item_id"]
    submit(env, item, text="Final")
    accept(env, item)
    rep = report(env)
    row = rep["items"][0]
    assert row["source_text"] == "开场甲"
    assert row["source_live_version"] == 1
    assert row["status"] == "ACCEPTED"
    assert row["quote_cents"] == 250
    assert row["translation"] == "Final"
    assert rep["budget_cents"] == 1000
    assert rep["payable_cents"] == 250
    assert rep["available_cents"] == 750
    assert rep["counts"]["ACCEPTED"] == 1


# --------------------------------------------------------------------------- #
# 并发
# --------------------------------------------------------------------------- #


def _run_concurrently(fns):
    barrier = threading.Barrier(len(fns))
    results = [None] * len(fns)

    def wrapper(i, fn):
        barrier.wait()
        results[i] = fn()

    with ThreadPoolExecutor(max_workers=len(fns)) as pool:
        list(pool.submit(wrapper, i, fn) for i, fn in enumerate(fns))
    return results


def test_concurrent_dispatch_never_overspends(env):
    set_budget(env, 250)
    # 6 张单各报价 100，只有 2 张能被接受（250 预算 → 2 张 = 200，3 张 = 300 超）
    def mk(i):
        return lambda: one(env, i % 3, 100, op=f"c{i}", lang=f"l{i}")
    results = _run_concurrently([mk(i) for i in range(6)])
    accepted = [r for r in results if r.status_code == 201]
    assert len(accepted) == 2, [r.status_code for r in results]
    assert all(r.status_code in (201, 409) for r in results)
    b = budget(env)
    assert b["held_cents"] <= 250
    assert b["available_cents"] >= 0


def test_concurrent_accept_same_item_counts_once(env):
    set_budget(env, 1000)
    item = one(env, 0, 300).json()["items"][0]["item_id"]
    submit(env, item)
    results = _run_concurrently([
        lambda i=i: accept(env, item, op=f"acc{i}") for i in range(5)
    ])
    codes = sorted(r.status_code for r in results)
    assert codes.count(200) == 1        # 恰好一次验收
    assert codes.count(409) == 4
    assert budget(env)["payable_cents"] == 300


def test_concurrent_edit_and_accept_yields_consistent_result(env):
    """改稿与验收并发：以服务落定结果为准——要么验收成功且版本仍是旧版，
    要么版本推进后验收被拒；绝不出现“旧版本译文成为当前交付”。"""
    set_budget(env, 1000)
    item = one(env, 0, 100).json()["items"][0]["item_id"]
    submit(env, item)

    def do_accept():
        return accept(env, item, op="race-a")

    def do_edit():
        return edit_live(env, 0)

    a, e = _run_concurrently([do_accept, do_edit])
    assert e.status_code == 200
    rep = report(env)
    row = rep["items"][0]
    if a.status_code == 200:
        # 验收先落定：随后改稿把已验收变为“旧版已验收”，不进当前交付
        assert row["status"] == "ACCEPTED"
        d = env["out"].get(
            f"/programs/{env['pid']}/deliverables?lang=es").json()
        assert d["deliverables"] == []
        assert rep["payable_cents"] == 100
    else:
        assert a.status_code == 409
        assert row["status"] == "VOID"
        assert rep["payable_cents"] == 0
        assert rep["held_cents"] == 0


def test_concurrent_expiry_and_dispatch_consistent(env):
    set_budget(env, 100)
    one(env, 0, 100, op="old",
        deadline_value=env["clock"].now + 1)
    env["clock"].advance(2)

    def expire_read():
        return env["out"].get(f"/programs/{env['pid']}/budget")

    def new_dispatch():
        return one(env, 0, 100, op="new")

    r_budget, r_new = _run_concurrently([expire_read, new_dispatch])
    assert r_new.status_code == 201, r_new.text
    assert budget(env)["held_cents"] == 100
    assert budget(env)["available_cents"] == 0


# --------------------------------------------------------------------------- #
# 重启与持久化
# --------------------------------------------------------------------------- #


def test_state_survives_service_restart(env):
    set_budget(env, 1000)
    order = dispatch(env, [
        {"split_id": env["splits"][0], "quote_cents": 100},
        {"split_id": env["splits"][1], "quote_cents": 200},
    ], op="persist").json()
    a, b = (i["item_id"] for i in order["items"])
    submit(env, a, text="Kept", op="s-a")
    accept(env, a, op="a-a")
    submit(env, b, op="s-b")

    # 关闭并重建委外服务（同一工作区），操作号账本与状态都在
    env["out"].__exit__(None, None, None)
    out2 = TestClient(create_outsource_app(env["db"], now_fn=env["clock"]))
    out2.__enter__()
    env["out"] = out2

    rep = report(env)
    st = {i["item_id"]: i["status"] for i in rep["items"]}
    assert st == {a: "ACCEPTED", b: "SUBMITTED"}
    assert rep["payable_cents"] == 100
    assert rep["held_cents"] == 200
    # 重启后同操作号重放仍取回原结果
    replay = submit(env, a, text="Kept", op="s-a")
    assert replay.status_code == 200 and replay.json()["idempotent"] is True
    # 重启后继续办理：验收剩余项
    assert accept(env, b, op="a-b").status_code == 200
    assert budget(env)["payable_cents"] == 300


def test_outsource_tables_do_not_disturb_existing_workspace(env):
    """接入既有库：原有节目/台词/窗口协议仍可用，委外表只是新增。"""
    set_budget(env, 1000)
    one(env, 0, 100)
    # 既有窗口/批协议不受影响
    env["clock"]  # noqa: B018
    main = env["main"]
    batch = main.post(f"/programs/{env['pid']}/windows",
                      json={"p_start": 0, "p_end": 1000}).json()
    assert batch["items"][0]["text"] == "开场甲"
    assert main.post(f"/windows/{batch['window_id']}/receipt",
                     json={"batch_id": batch["batch_id"]}).status_code == 200


# --------------------------------------------------------------------------- #
# 跨进程：两个独立委外实例共用同一工作区
# --------------------------------------------------------------------------- #


def test_two_service_instances_share_workspace_safely(env):
    """两个独立启动的委外实例（各自 SQLite 连接）并发派单：绝不超支。"""
    set_budget(env, 200)
    other = TestClient(create_outsource_app(env["db"], now_fn=env["clock"]))
    other.__enter__()
    try:
        def via_a(i):
            return lambda: one(env, i % 3, 100, op=f"a{i}", lang=f"a{i}")

        def via_b(i):
            return lambda: env["out"] if False else other.post("/orders", json={
                "producer": "producer", "op_no": f"b{i}",
                "program_id": env["pid"], "translator": "translator_es",
                "target_lang": f"b{i}", "deadline": deadline(env),
                "items": [{"split_id": env["splits"][i % 3],
                           "quote_cents": 100}]})

        results = _run_concurrently(
            [via_a(i) for i in range(4)] + [via_b(i) for i in range(4)])
        oks = [r for r in results if r.status_code == 201]
        assert len(oks) == 2, [r.status_code for r in results]
        assert all(r.status_code in (201, 409) for r in results)
        # 两个实例对同一工作区看到一致的预算
        for client in (env["out"], other):
            b = client.get(f"/programs/{env['pid']}/budget").json()
            assert b["held_cents"] == 200
            assert b["available_cents"] == 0
    finally:
        other.__exit__(None, None, None)


def test_restart_after_abandoned_in_process_state(tmp_path):
    """重启前后核对与续办：账本与业务数据同事务落盘，不依赖内存。"""
    db = str(tmp_path / "ws.db")
    clock = Clock()
    main = TestClient(create_app(db))
    main.__enter__()
    pid = main.post("/programs", json={
        "code": "E9", "name": "重启演练", "grid_ms": 1000,
        "anchor_script": 0, "anchor_program": 0}).json()["program_id"]
    main.post(f"/programs/{pid}/lines", json={
        "code": "L9", "s_start": 0, "s_end": 1000,
        "splits": [{"idx": 0, "s_start": 0, "s_end": 1000, "text": "原文"}]})
    sid = main.get(f"/programs/{pid}/lines").json()["lines"][0]["splits"][0][
        "split_id"]

    out = TestClient(create_outsource_app(db, now_fn=clock))
    out.__enter__()
    out.put(f"/programs/{pid}/budget",
            json={"producer": "producer", "op_no": "b", "budget_cents": 500})
    order = out.post("/orders", json={
        "producer": "producer", "op_no": "dispatch-1", "program_id": pid,
        "translator": "translator_en", "target_lang": "en",
        "deadline": clock.now + DAY,
        "items": [{"split_id": sid, "quote_cents": 250}]}).json()
    item = order["items"][0]["item_id"]
    out.post(f"/items/{item}/submit", json={
        "translator": "translator_en", "op_no": "sub-1", "text": "Source"})
    out.__exit__(None, None, None)

    # 全新实例（模拟重启）：账本、状态、预算全部还在
    out2 = TestClient(create_outsource_app(db, now_fn=clock))
    out2.__enter__()
    try:
        # 同号同载荷取回原结果，且不会重复送审
        replay = out2.post(f"/items/{item}/submit", json={
            "translator": "translator_en", "op_no": "sub-1",
            "text": "Source"})
        assert replay.status_code == 200 and replay.json()["idempotent"] is True
        b = out2.get(f"/programs/{pid}/budget").json()
        assert b["held_cents"] == 250 and b["payable_cents"] == 0
        acc = out2.post(f"/items/{item}/accept", json={
            "producer": "producer", "op_no": "acc-1"})
        assert acc.status_code == 200
        assert acc.json()["status"] == "ACCEPTED"
        d = out2.get(f"/programs/{pid}/deliverables?lang=en").json()
        assert d["deliverables"][0]["translation"] == "Source"
        rep = out2.get(f"/programs/{pid}/report").json()
        assert rep["payable_cents"] == 250 and rep["held_cents"] == 0
    finally:
        out2.__exit__(None, None, None)
        main.__exit__(None, None, None)


def test_partial_writes_rolled_back_on_whole_order_rejection(env):
    """整单拒绝时业务侧任何部分修改都不落盘（工单、项、占用都为 0）。"""
    set_budget(env, 100)
    sid = env["splits"][0]
    # 单内两项：一项便宜一项超余额 → 整单拒绝
    r = dispatch(env, [
        {"split_id": sid, "quote_cents": 10},
        {"split_id": env["splits"][1], "quote_cents": 500},
    ], op="big")
    assert r.status_code == 409
    assert env["out"].get("/orders?actor=producer").json()["orders"] == []
    assert env["out"].get("/items?actor=producer").json()["items"] == []
    assert budget(env)["held_cents"] == 0
    assert budget(env)["available_cents"] == 100
