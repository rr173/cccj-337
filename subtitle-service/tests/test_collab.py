"""多人协作草稿：并发旧版本编辑、选择性撤回、采纳竞争、幂等与持久化。

场景种子统一为原稿 "abcd"（甲=alice，乙=bob，制片=producer）。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #


@pytest.fixture()
def collab(tmp_path):
    """返回 (client, pid, split_id, draft_id)，草稿初版为 "abcd"。"""
    app = create_app(str(tmp_path / "collab.db"))
    with TestClient(app) as c:
        pid = c.post("/programs", json={
            "code": "P1", "name": "协作一期", "grid_ms": 1000,
            "anchor_script": 0, "anchor_program": 0,
        }).json()["program_id"]
        r = c.post(f"/programs/{pid}/lines", json={
            "code": "L1", "s_start": 0, "s_end": 1000,
            "splits": [{"idx": 0, "s_start": 0, "s_end": 1000,
                        "text": "abcd"}],
        })
        assert r.status_code == 201, r.text
        split = c.get(f"/programs/{pid}/lines").json()["lines"][0]["splits"][0]
        split_id = split["split_id"]
        d = c.post(f"/splits/{split_id}/draft", json={"editor": "alice"})
        assert d.status_code == 201, d.text
        yield c, pid, split_id, d.json()["draft_id"]


def _ok(r, expect):
    if isinstance(expect, int):
        expect = (expect,)
    assert r.status_code in expect, r.text
    return r.json()


def _insert(c, did, editor, op_no, base, pos, text, expect=201):
    r = c.post(f"/drafts/{did}/insert", json={
        "editor": editor, "op_no": op_no, "base_version": base,
        "position": pos, "text": text,
    })
    return _ok(r, expect)


def _delete(c, did, editor, op_no, base, start, end, expect=201):
    r = c.post(f"/drafts/{did}/delete", json={
        "editor": editor, "op_no": op_no, "base_version": base,
        "start": start, "end": end,
    })
    return _ok(r, expect)


def _revoke(c, did, editor, op_no, target, expect=201):
    r = c.post(f"/drafts/{did}/revoke", json={
        "editor": editor, "op_no": op_no, "target_op": target,
    })
    return _ok(r, expect)


def _text(c, did):
    return c.get(f"/drafts/{did}").json()["text"]


def _version_text(c, did, version):
    return c.get(f"/drafts/{did}/versions/{version}").json()["text"]


# --------------------------------------------------------------------------- #
# 基本：草稿从创建时的文字起步，两个稿各自演进
# --------------------------------------------------------------------------- #


def test_draft_starts_from_current_live_text_and_diverges(collab):
    c, pid, sid, did = collab
    assert _text(c, did) == "abcd"

    # 直接改直播稿，草稿不受影响
    r = c.patch(f"/splits/{sid}", json={"text": "直播新稿"})
    assert r.status_code == 200 and r.json()["live_version"] == 2
    assert _text(c, did) == "abcd"
    live = c.get(f"/splits/{sid}/live").json()
    assert live["text"] == "直播新稿" and live["live_version"] == 2

    # 草稿继续演进，直播稿也不受草稿插入影响
    _insert(c, did, "alice", "a1", 1, 0, "起")
    assert _text(c, did) == "起abcd"
    assert c.get(f"/splits/{sid}/live").json()["text"] == "直播新稿"


def test_initial_text_snapshot_kept_after_later_direct_edit(collab):
    c, pid, sid, did = collab
    c.patch(f"/splits/{sid}", json={"text": "后来改的"})
    # 初版仍是创建草稿时的文字
    assert _version_text(c, did, 1) == "abcd"


# --------------------------------------------------------------------------- #
# 需求示例：选择性撤回
# --------------------------------------------------------------------------- #


def test_revoke_example_abxd_then_abxcd(collab):
    c, pid, sid, did = collab
    # 甲在初版删 "bc"
    dl = _delete(c, did, "alice", "a-del", 1, 1, 3)
    assert dl["result_version"] == 2
    # 乙也在初版、在 "b" 与 "c" 之间（码点位置 2）插 "X"
    _insert(c, did, "bob", "b-ins", 1, 2, "X")
    assert _text(c, did) == "aXd"

    # 甲撤回自己的删除
    rv = _revoke(c, did, "alice", "a-rev", dl["op_id"])
    assert rv["result_version"] == 4
    assert _text(c, did) == "abXcd"
    # 撤回产生完整版本且可查询
    assert _version_text(c, did, 4) == "abXcd"


def test_revoke_delete_respects_others_active_delete(collab):
    c, pid, sid, did = collab
    dl = _delete(c, did, "alice", "a-del", 1, 1, 3)   # 甲删 bc
    _insert(c, did, "bob", "b-ins", 1, 2, "X")        # 乙插 X → aXd
    # 乙另外也删除初版的 "c"（位置 2..3）
    _delete(c, did, "bob", "b-delc", 1, 2, 3)
    assert _text(c, did) == "aXd"
    # 甲撤回：c 仍被乙的有效删除遮住 → abXd
    _revoke(c, did, "alice", "a-rev", dl["op_id"])
    assert _text(c, did) == "abXd"


def test_delete_only_affects_chars_in_base_version(collab):
    c, pid, sid, did = collab
    # 甲在初版删 "bc"
    _delete(c, did, "alice", "a-del", 1, 1, 3)
    # 乙基于初版在 b/c 间插 "X"
    _insert(c, did, "bob", "b-ins", 1, 2, "X")
    assert _text(c, did) == "aXd"
    # 再来一次删除：乙在最新版删 "X"（其身份是乙插入的），不得顺带删别人字
    _delete(c, did, "bob", "b-delx", 3, 1, 2)
    assert _text(c, did) == "ad"


# --------------------------------------------------------------------------- #
# 插入锚定：两端后来被删不丢字；并发旧间隙顺序与不交错
# --------------------------------------------------------------------------- #


def test_insert_survives_when_both_neighbours_deleted(collab):
    c, pid, sid, did = collab
    # 乙在初版 b|c 间插 X
    _insert(c, did, "bob", "b-ins", 1, 2, "X")
    # 甲在初版删 "abcd" 的前缀 "ab" 和后缀 "cd" 的一部分
    _delete(c, did, "alice", "a-del-a", 1, 0, 2)  # 删 ab
    assert _text(c, did) == "Xcd"
    _delete(c, did, "alice", "a-del-d", 1, 3, 4)  # 删 d（初版位置3）
    assert _text(c, did) == "Xc"
    # 丙删掉 c，X 仍在
    _delete(c, did, "carol", "c-del", 1, 2, 3)
    assert _text(c, did) == "X"


def test_concurrent_inserts_same_old_gap_kept_in_accept_order(collab):
    c, pid, sid, did = collab
    # 甲乙丙都基于初版，在同一间隙（a|b，位置1）并发插入
    _insert(c, did, "alice", "a1", 1, 1, "11")
    _insert(c, did, "bob", "b1", 1, 1, "22")
    _insert(c, did, "carol", "c1", 1, 1, "33")
    # 按服务接受先后连接，且各插入文本内部不交错
    assert _text(c, did) == "a112233bcd"


def test_insert_text_never_interleaved_with_later_inserts(collab):
    c, pid, sid, did = collab
    ins = _insert(c, did, "alice", "a-multi", 1, 2, "XY")  # b|XY|c
    # 乙基于当前版本，插到 X 与 Y 之间
    _insert(c, did, "bob", "b-mid", ins["result_version"], 3, "Z")
    assert _text(c, did) == "abXZYcd"
    # 撤回甲的多字插入，只去掉它贡献的字符；乙的 Z 仍在其相对位置
    _revoke(c, did, "alice", "a-rev", ins["op_id"])
    assert _text(c, did) == "abZcd"


def test_inserts_at_each_old_gap_preserve_relative_order(collab):
    c, pid, sid, did = collab
    # 基于初版：a后、b后、d后各有插入
    _insert(c, did, "alice", "i-a", 1, 1, "1")
    _insert(c, did, "bob", "i-b", 1, 2, "2")
    _insert(c, did, "carol", "i-d", 1, 4, "4")
    assert _text(c, did) == "a1b2cd4"


# --------------------------------------------------------------------------- #
# 版本与越界拒绝：不得部分应用
# --------------------------------------------------------------------------- #


def test_insert_out_of_bounds_rejected_without_side_effects(collab):
    c, pid, sid, did = collab
    before = c.get(f"/drafts/{did}").json()
    _insert(c, did, "alice", "oob", 1, 99, "X", expect=422)
    after = c.get(f"/drafts/{did}").json()
    assert after["version"] == before["version"] == 1
    assert after["text"] == "abcd"
    assert c.get(f"/drafts/{did}/ops").json()["ops"] == []


def test_delete_bounds_and_empty_rejected(collab):
    c, pid, sid, did = collab
    _delete(c, did, "alice", "empty", 1, 2, 2, expect=422)
    _delete(c, did, "alice", "neg", 1, -1, 2, expect=422)  # pydantic 422
    _delete(c, did, "alice", "over", 1, 0, 5, expect=422)
    assert _text(c, did) == "abcd"
    assert c.get(f"/drafts/{did}").json()["version"] == 1


def test_unknown_base_version_rejected(collab):
    c, pid, sid, did = collab
    _insert(c, did, "alice", "nov", 99, 0, "X", expect=404)
    assert _text(c, did) == "abcd"


def test_newer_base_version_rejected(collab):
    c, pid, sid, did = collab
    _insert(c, did, "alice", "a1", 1, 0, "X")  # 版本 2
    _delete(c, did, "bob", "b-future", 3, 0, 1, expect=404)


# --------------------------------------------------------------------------- #
# 撤回规则
# --------------------------------------------------------------------------- #


def test_cannot_revoke_other_editors_op(collab):
    c, pid, sid, did = collab
    ins = _insert(c, did, "alice", "a1", 1, 0, "X")
    _revoke(c, did, "bob", "b-rv", ins["op_id"], expect=403)
    assert _text(c, did) == "Xabcd"


def test_cannot_revoke_twice(collab):
    c, pid, sid, did = collab
    ins = _insert(c, did, "alice", "a1", 1, 0, "X")
    _revoke(c, did, "alice", "a-rv", ins["op_id"])
    _revoke(c, did, "alice", "a-rv2", ins["op_id"], expect=409)
    # 同操作号同载荷重试仍是幂等
    again = _revoke(c, did, "alice", "a-rv", ins["op_id"], expect=200)
    assert again["idempotent"] is True


def test_cannot_revoke_revoke(collab):
    c, pid, sid, did = collab
    ins = _insert(c, did, "alice", "a1", 1, 0, "X")
    rv = _revoke(c, did, "alice", "a-rv", ins["op_id"])
    _revoke(c, did, "alice", "a-rv-rv", rv["op_id"], expect=409)


def test_revoke_insert_only_removes_its_own_chars(collab):
    c, pid, sid, did = collab
    ins = _insert(c, did, "alice", "a1", 1, 2, "XYZ")  # abXYZcd
    # 乙把插入文本中间挖空（删除 Y，初版无关）
    # 找到 Y 的位置：当前 "abXYZcd" 的码点 3
    _delete(c, did, "bob", "b-y", ins["result_version"], 3, 4)
    assert _text(c, did) == "abXZcd"
    _revoke(c, did, "alice", "a-rv", ins["op_id"])
    # 甲的 XYZ 全部撤掉，但乙删除的是甲的字；丙在中间插的字保留
    assert _text(c, did) == "abcd"


def test_revoke_delete_uses_sets_not_old_text(collab):
    c, pid, sid, did = collab
    dl = _delete(c, did, "alice", "a-del", 1, 1, 3)  # 删 bc
    # 乙基于初版在同一区间附近插新字，并删 a
    _insert(c, did, "bob", "b-ins", 1, 1, "Q")       # aQd
    _delete(c, did, "bob", "b-del-a", 1, 0, 1)       # Qd
    assert _text(c, did) == "Qd"
    # 甲撤回删除：只恢复 b、c，不覆盖乙的编辑
    _revoke(c, did, "alice", "a-rv", dl["op_id"])
    assert _text(c, did) == "Qbcd"


# --------------------------------------------------------------------------- #
# 幂等 / 载荷冲突 / 重启持久化
# --------------------------------------------------------------------------- #


def test_retry_same_op_same_payload_is_idempotent(collab):
    c, pid, sid, did = collab
    first = _insert(c, did, "alice", "a1", 1, 1, "X")
    again = _insert(c, did, "alice", "a1", 1, 1, "X", expect=200)
    assert again["idempotent"] is True
    assert again["op_id"] == first["op_id"]
    assert again["result_version"] == first["result_version"]
    # 只生成一个版本（初版+1）
    assert c.get(f"/drafts/{did}").json()["version"] == 2


def test_same_op_no_different_payload_conflicts(collab):
    c, pid, sid, did = collab
    _insert(c, did, "alice", "a1", 1, 1, "X")
    r = c.post(f"/drafts/{did}/insert", json={
        "editor": "alice", "op_no": "a1", "base_version": 1,
        "position": 1, "text": "DIFFERENT",
    })
    assert r.status_code == 409
    assert _text(c, did) == "aXbcd"


def test_op_no_namespaced_per_editor(collab):
    c, pid, sid, did = collab
    a = _insert(c, did, "alice", "same", 1, 1, "A")
    b = _insert(c, did, "bob", "same", 1, 1, "B")
    assert a["op_id"] != b["op_id"]
    assert _text(c, did) == "aABbcd"


def test_idempotency_and_draft_survive_restart(tmp_path):
    db = str(tmp_path / "restart.db")
    app1 = create_app(db)
    with TestClient(app1) as c:
        pid = c.post("/programs", json={
            "code": "P1", "name": "n", "grid_ms": 1000,
            "anchor_script": 0, "anchor_program": 0,
        }).json()["program_id"]
        c.post(f"/programs/{pid}/lines", json={
            "code": "L1", "s_start": 0, "s_end": 1000,
            "splits": [{"idx": 0, "s_start": 0, "s_end": 1000,
                        "text": "abcd"}],
        })
        sid = c.get(f"/programs/{pid}/lines").json()["lines"][0] \
            ["splits"][0]["split_id"]
        did = c.post(f"/splits/{sid}/draft", json={"editor": "alice"}).json()[
            "draft_id"]
        first = _insert(c, did, "alice", "a1", 1, 1, "X")

    # 重启：新 app 指向同一库
    app2 = create_app(db)
    with TestClient(app2) as c2:
        assert _text(c2, did) == "aXbcd"
        again = _insert(c2, did, "alice", "a1", 1, 1, "X", expect=200)
        assert again["idempotent"] is True
        assert again["op_id"] == first["op_id"]
        # 换载荷仍冲突
        r = c2.post(f"/drafts/{did}/insert", json={
            "editor": "alice", "op_no": "a1", "base_version": 1,
            "position": 1, "text": "Y",
        })
        assert r.status_code == 409
        assert _text(c2, did) == "aXbcd"


# --------------------------------------------------------------------------- #
# 采纳
# --------------------------------------------------------------------------- #


def _adopt(c, sid, did, draft_version, expected, producer="producer",
           expect=200):
    r = c.post(f"/splits/{sid}/adopt", json={
        "draft_id": did, "draft_version": draft_version,
        "expected_live_version": expected, "producer": producer,
    })
    assert r.status_code == expect, r.text
    return r.json()


def test_adopt_sets_live_text_exactly_to_draft_version(collab):
    c, pid, sid, did = collab
    _insert(c, did, "alice", "a1", 1, 2, "X")   # abXcd, version 2
    _insert(c, did, "bob", "b1", 1, 0, "Z")     # ZabXcd, version 3
    # 采纳版本 2：直播稿恰好等于 abXcd，不混入后续修改
    r = _adopt(c, sid, did, 2, expected=1)
    assert r["text"] == "abXcd" and r["live_version"] == 2
    live = c.get(f"/splits/{sid}/live").json()
    assert live["text"] == "abXcd"
    # 草稿当前仍是后续版本
    assert _text(c, did) == "ZabXcd"


def test_adopt_requires_producer_role(collab):
    c, pid, sid, did = collab
    _adopt(c, sid, did, 1, 1, producer="alice", expect=403)


def test_adopt_expected_version_mismatch_rejected(collab):
    c, pid, sid, did = collab
    c.patch(f"/splits/{sid}", json={"text": "别人改过"})  # live_version=2
    _adopt(c, sid, did, 1, expected=1, expect=409)
    live = c.get(f"/splits/{sid}/live").json()
    assert live["text"] == "别人改过" and live["live_version"] == 2


def test_two_producers_race_only_one_adopts(collab):
    c, pid, sid, did = collab
    _insert(c, did, "alice", "a1", 1, 2, "X")   # version 2
    _insert(c, did, "bob", "b1", 1, 0, "Z")     # version 3
    # 两个制片都以预期直播稿版本 1 提交不同草稿版本
    first = _adopt(c, sid, did, 2, expected=1)
    assert first["live_version"] == 2
    _adopt(c, sid, did, 3, expected=1, expect=409)
    # 直播稿仍是第一次采纳的结果
    assert c.get(f"/splits/{sid}/live").json()["text"] == "abXcd"


def test_adopt_rejected_after_split_sent_to_encoder(collab):
    c, pid, sid, did = collab
    _insert(c, did, "alice", "a1", 1, 2, "X")
    batch = c.post(f"/programs/{pid}/windows",
                   json={"p_start": 0, "p_end": 1000}).json()
    # 拆段已 FROZEN：采纳拒绝，直播稿不变
    _adopt(c, sid, did, 2, expected=1, expect=409)
    live = c.get(f"/splits/{sid}/live").json()
    assert live["text"] == "abcd" and live["status"] == "FROZEN"
    # 已发批文字不因草稿继续编辑/撤回而变
    _revoke(c, did, "alice", "a-rv", 1)  # 撤回插入（在草稿里）
    win = c.get(f"/windows/{batch['window_id']}").json()
    assert win["items"][0]["text"] == "abcd"


def test_batch_text_frozen_against_draft_edits(collab):
    c, pid, sid, did = collab
    _insert(c, did, "alice", "a1", 1, 2, "X")   # 草稿 abXcd
    batch = c.post(f"/programs/{pid}/windows",
                   json={"p_start": 0, "p_end": 1000}).json()
    assert batch["items"][0]["text"] == "abcd"  # 采纳前只发直播稿文字
    # 发出后草稿继续编辑/撤回，批文字不变
    _insert(c, did, "bob", "b1", 1, 0, "Z")
    _revoke(c, did, "alice", "a-rv", 1)
    win = c.get(f"/windows/{batch['window_id']}").json()
    assert win["items"][0]["text"] == "abcd"


def test_adopt_then_return_then_readopt_on_new_live_version(collab):
    c, pid, sid, did = collab
    _insert(c, did, "alice", "a1", 1, 2, "X")   # version 2, abXcd
    _adopt(c, sid, did, 2, expected=1)          # live_version=2
    batch = c.post(f"/programs/{pid}/windows",
                   json={"p_start": 0, "p_end": 1000}).json()
    # 交回后拆段回 FREE，可在新直播稿版本上重新采纳
    c.post(f"/windows/{batch['window_id']}/return",
           json={"batch_id": batch["batch_id"]})
    _insert(c, did, "bob", "b1", 1, 0, "Z")      # version 3, ZabXcd
    r = _adopt(c, sid, did, 3, expected=2)
    assert r["text"] == "ZabXcd" and r["live_version"] == 3
    batch2 = c.post(f"/programs/{pid}/windows",
                    json={"p_start": 0, "p_end": 1000}).json()
    assert batch2["items"][0]["text"] == "ZabXcd"


def test_adopt_unknown_version_or_draft_rejected(collab):
    c, pid, sid, did = collab
    _adopt(c, sid, did, 99, 1, expect=404)
    _adopt(c, sid, 9999, 1, 1, expect=404)


def test_adopt_does_not_change_draft(collab):
    c, pid, sid, did = collab
    _insert(c, did, "alice", "a1", 1, 2, "X")
    _adopt(c, sid, did, 2, expected=1)
    # 直播稿被采纳，草稿版本链保持独立
    assert c.get(f"/drafts/{did}").json()["version"] == 2
    assert _text(c, did) == "abXcd"


# --------------------------------------------------------------------------- #
# Unicode 码点计数
# --------------------------------------------------------------------------- #


def test_positions_count_unicode_code_points(tmp_path):
    c = TestClient(create_app(str(tmp_path / "u.db")))
    pid = c.post("/programs", json={
        "code": "U", "name": "n", "grid_ms": 1000,
        "anchor_script": 0, "anchor_program": 0,
    }).json()["program_id"]
    c.post(f"/programs/{pid}/lines", json={
        "code": "L", "s_start": 0, "s_end": 1000,
        "splits": [{"idx": 0, "s_start": 0, "s_end": 1000,
                    "text": "𝄞a中b"}],
    })
    sid = c.get(f"/programs/{pid}/lines").json()["lines"][0]["splits"][0][
        "split_id"]
    did = c.post(f"/splits/{sid}/draft", json={"editor": "alice"}).json()[
        "draft_id"]
    # "𝄞a中b" 共 4 个码点；在第 3 个码点后插 X → 𝄞a中Xb
    _insert(c, did, "alice", "a1", 1, 3, "X")
    assert _text(c, did) == "𝄞a中Xb"
    # 删除 [1,3) → 去掉 a、中
    _delete(c, did, "bob", "b1", 1, 1, 3)
    assert _text(c, did) == "𝄞Xb"


# --------------------------------------------------------------------------- #
# 既有接口在协作存在时继续可用
# --------------------------------------------------------------------------- #


def test_existing_direct_edit_still_advances_live_version(collab):
    c, pid, sid, did = collab
    r1 = c.patch(f"/splits/{sid}", json={"text": "第一改"})
    assert r1.json()["live_version"] == 2
    r2 = c.patch(f"/splits/{sid}", json={"text": "第二改"})
    assert r2.json()["live_version"] == 3
    assert c.get(f"/splits/{sid}/live").json()["text"] == "第二改"


def test_direct_edit_still_blocked_after_issue(collab):
    c, pid, sid, did = collab
    c.post(f"/programs/{pid}/windows", json={"p_start": 0, "p_end": 1000})
    r = c.patch(f"/splits/{sid}", json={"text": "想改"})
    assert r.status_code == 409


def test_version_and_op_queries_expose_authorship(collab):
    c, pid, sid, did = collab
    _insert(c, did, "alice", "a1", 1, 2, "X")
    dl = _delete(c, did, "bob", "b1", 1, 0, 1)
    _revoke(c, did, "bob", "b2", dl["op_id"])
    versions = c.get(f"/drafts/{did}/versions").json()["versions"]
    assert [v["version"] for v in versions] == [1, 2, 3, 4]
    assert versions[1]["editor"] == "alice" and versions[1]["kind"] == "INSERT"
    assert versions[2]["editor"] == "bob" and versions[2]["kind"] == "DELETE"
    assert versions[3]["kind"] == "REVOKE"
    ops = {o["op_no"]: o for o in c.get(f"/drafts/{did}/ops").json()["ops"]}
    assert ops["b1"]["status"] == "REVOKED"
    assert ops["b1"]["revoked_by"] == ops["b2"]["op_id"]
    assert ops["b2"]["status"] == "APPLIED"
    assert ops["a1"]["status"] == "ACTIVE"


# --------------------------------------------------------------------------- #
# 真正的多线程并发：同一旧间隙、同一旧版本，服务端串行化
# --------------------------------------------------------------------------- #


def test_threaded_concurrent_inserts_same_gap_are_serialized(collab):
    import threading

    c, pid, sid, did = collab
    barrier = threading.Barrier(4)
    results: list[dict] = []
    errors: list[Exception] = []

    def worker(editor, op_no, text):
        try:
            barrier.wait(timeout=5)
            r = c.post(f"/drafts/{did}/insert", json={
                "editor": editor, "op_no": op_no, "base_version": 1,
                "position": 2, "text": text,
            })
            if r.status_code != 201:
                raise AssertionError(r.text)
            results.append(r.json())
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(ed, f"t{i}", txt))
        for i, (ed, txt) in enumerate(
            [("alice", "AA"), ("bob", "BB"), ("carol", "CC"), ("dana", "DD")]
        )
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert not errors, errors
    assert len(results) == 4
    # 版本号互不相同、四段插入都在
    versions = sorted(r["result_version"] for r in results)
    assert versions == [2, 3, 4, 5]
    # 服务接受先后即 result_version 顺序，且每段插入文本内部不交错
    by_version = {r["result_version"]: r["text"] for r in results}
    expected = "ab" + "".join(by_version[v] for v in versions) + "cd"
    assert _text(c, did) == expected


def test_threaded_adopt_race_only_one_wins(collab):
    import threading

    c, pid, sid, did = collab
    _insert(c, did, "alice", "a1", 1, 2, "X")  # version 2
    _insert(c, did, "bob", "b1", 1, 0, "Z")    # version 3
    barrier = threading.Barrier(2)
    codes: list[int] = []

    def worker(draft_version):
        barrier.wait(timeout=5)
        r = c.post(f"/splits/{sid}/adopt", json={
            "draft_id": did, "draft_version": draft_version,
            "expected_live_version": 1, "producer": "producer",
        })
        codes.append(r.status_code)

    threads = [threading.Thread(target=worker, args=(v,)) for v in (2, 3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert sorted(codes) == [200, 409]
    live = c.get(f"/splits/{sid}/live").json()
    assert live["live_version"] == 2
    # 赢家采纳的版本要么只含 X，要么含乙基于版本1加入的 Z 与甲随后可见的 X
    assert live["text"] in {"abXcd", "ZabXcd"}


# --------------------------------------------------------------------------- #
# 老库迁移：保留既有内容并补齐协作列/表
# --------------------------------------------------------------------------- #


def test_legacy_database_migrates_without_losing_content(tmp_path):
    import sqlite3

    db = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(db)
    conn.executescript("""
        PRAGMA foreign_keys = ON;
        CREATE TABLE programs (
            id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL, grid_ms INTEGER NOT NULL,
            anchor_script INTEGER NOT NULL, anchor_program INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now')));
        CREATE TABLE lines (
            id INTEGER PRIMARY KEY, program_id INTEGER NOT NULL,
            code TEXT NOT NULL UNIQUE, s_start INTEGER NOT NULL,
            s_end INTEGER NOT NULL, CHECK (s_start < s_end));
        CREATE TABLE splits (
            id INTEGER PRIMARY KEY, line_id INTEGER NOT NULL,
            program_id INTEGER NOT NULL, idx INTEGER NOT NULL,
            s_start INTEGER NOT NULL, s_end INTEGER NOT NULL,
            text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'FREE',
            window_id INTEGER, batch_id INTEGER,
            UNIQUE(line_id, idx), CHECK (s_start < s_end));
        CREATE TABLE skips (
            id INTEGER PRIMARY KEY, program_id INTEGER NOT NULL,
            s_start INTEGER NOT NULL, s_end INTEGER NOT NULL,
            note TEXT NOT NULL DEFAULT '', CHECK (s_start < s_end));
        CREATE TABLE anchors (
            id INTEGER PRIMARY KEY, program_id INTEGER NOT NULL,
            s_time INTEGER NOT NULL, p_time INTEGER NOT NULL,
            note TEXT NOT NULL DEFAULT '', UNIQUE(program_id, s_time));
        CREATE TABLE windows (
            id INTEGER PRIMARY KEY, program_id INTEGER NOT NULL,
            p_start INTEGER NOT NULL, p_end INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'ISSUED',
            note TEXT NOT NULL DEFAULT '',
            UNIQUE(program_id, p_start, p_end), CHECK (p_start < p_end));
        CREATE TABLE batches (
            id INTEGER PRIMARY KEY, program_id INTEGER NOT NULL,
            window_id INTEGER NOT NULL, seq INTEGER NOT NULL,
            note TEXT NOT NULL DEFAULT '', UNIQUE(window_id, seq));
        CREATE TABLE batch_items (
            batch_id INTEGER NOT NULL, split_id INTEGER NOT NULL,
            PRIMARY KEY (batch_id, split_id));
        CREATE TABLE receipts (
            id INTEGER PRIMARY KEY, window_id INTEGER NOT NULL,
            batch_id INTEGER NOT NULL, kind TEXT NOT NULL,
            accepted INTEGER NOT NULL, detail TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT (datetime('now')));
        INSERT INTO programs(id,code,name,grid_ms,anchor_script,anchor_program)
            VALUES(1,'OLD','老节目',1000,0,0);
        INSERT INTO lines(id,program_id,code,s_start,s_end)
            VALUES(1,1,'OLDL',0,1000);
        INSERT INTO splits(id,line_id,program_id,idx,s_start,s_end,text)
            VALUES(1,1,1,0,0,1000,'旧文案');
    """)
    conn.commit()
    conn.close()

    app = create_app(db)
    with TestClient(app) as c:
        # 既有内容保留
        lines = c.get("/programs/1/lines").json()["lines"]
        assert lines[0]["splits"][0]["text"] == "旧文案"
        # 新列默认值让既有拆段可参与采纳
        assert lines[0]["splits"][0]["live_version"] == 1
        # 可为既有拆段开草稿
        r = c.post("/splits/1/draft", json={"editor": "alice"})
        assert r.status_code == 201
        did = r.json()["draft_id"]
        _insert(c, did, "alice", "a1", 1, 1, "X")
        assert _text(c, did) == "旧X文案"

