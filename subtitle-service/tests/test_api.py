"""HTTP 协议级测试：窗口/固定批/回执/交回/制片查询。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.conftest import add_line  # noqa: E402


def _window(client, pid, start, end, **kw):
    return client.post(f"/programs/{pid}/windows",
                       json={"p_start": start, "p_end": end, **kw})


# --------------------------------------------------------------------------- #
# 基础生命周期
# --------------------------------------------------------------------------- #

def test_window_issues_fixed_batch_and_retry_returns_same(client, program):
    add_line(client, program, "L1", 0, 2000, ["你好", "世界"])
    r1 = _window(client, program, 0, 1000)
    assert r1.status_code == 201, r1.text
    b1 = r1.json()
    assert b1["reused"] is False
    assert b1["batch_id"] > 0
    assert len(b1["items"]) >= 1

    # 重试同一半开窗：返回同一个固定批
    r2 = _window(client, program, 0, 1000)
    assert r2.status_code == 200
    b2 = r2.json()
    assert b2["reused"] is True
    assert b2["batch_id"] == b1["batch_id"]
    assert [i["split_id"] for i in b2["items"]] == \
           [i["split_id"] for i in b1["items"]]


def test_grid_alignment_enforced(client, program):
    r = _window(client, program, 50, 1050)
    assert r.status_code == 422


def test_windows_must_not_overlap(client, program):
    add_line(client, program, "L1", 0, 4000, ["a", "b", "c", "d"])
    assert _window(client, program, 0, 2000).status_code == 201
    r = _window(client, program, 1000, 3000)  # 与 [0,2000) 重叠 [1000,2000)
    assert r.status_code == 409
    # 相邻半开窗允许
    assert _window(client, program, 2000, 3000).status_code == 201


def test_played_receipt_confirms_and_is_idempotent(client, program):
    add_line(client, program, "L1", 0, 1000, ["你好"])
    batch = _window(client, program, 0, 1000).json()
    r = client.post(f"/windows/{batch['window_id']}/receipt",
                    json={"batch_id": batch["batch_id"]})
    assert r.status_code == 200 and r.json()["status"] == "CONFIRMED"

    # 幂等重复回执
    r2 = client.post(f"/windows/{batch['window_id']}/receipt",
                     json={"batch_id": batch["batch_id"]})
    assert r2.status_code == 200 and r2.json()["idempotent"] is True

    rep = client.get(f"/programs/{program}/report").json()
    assert rep["counts"]["confirmed"] == 1
    assert rep["counts"]["issued"] == 0
    assert rep["confirmed_on_air"][0]["text"] == "你好"


def test_wrong_batch_receipt_rejected(client, program):
    add_line(client, program, "L1", 0, 1000, ["你好"])
    batch = _window(client, program, 0, 1000).json()
    r = client.post(f"/windows/{batch['window_id']}/receipt",
                    json={"batch_id": batch["batch_id"] + 999})
    assert r.status_code == 409
    # 被拒后窗仍是 ISSUED，未入证据
    w = client.get(f"/windows/{batch['window_id']}").json()
    assert w["window_status"] == "ISSUED"


# --------------------------------------------------------------------------- #
# 迟到口播更正
# --------------------------------------------------------------------------- #

def test_correction_allowed_only_while_free(client, program):
    add_line(client, program, "L1", 0, 1000, ["旧文案"])
    split_id = client.get(f"/programs/{program}/lines").json()["lines"][0] \
        ["splits"][0]["split_id"]

    # FREE 时可更正
    r = client.patch(f"/splits/{split_id}", json={"text": "新文案"})
    assert r.status_code == 200

    batch = _window(client, program, 0, 1000).json()
    # 已发出（FROZEN）：不可回写
    r = client.patch(f"/splits/{split_id}", json={"text": "想改"})
    assert r.status_code == 409

    client.post(f"/windows/{batch['window_id']}/receipt",
                json={"batch_id": batch["batch_id"]})
    # 已播（CONFIRMED）：更不可回写
    r = client.patch(f"/splits/{split_id}", json={"text": "想改"})
    assert r.status_code == 409

    # 批里发出去的内容是更正后的文案
    assert batch["items"][0]["text"] == "新文案"


# --------------------------------------------------------------------------- #
# 跳过段对台词的裁切
# --------------------------------------------------------------------------- #

def test_skip_cuts_line_keeping_only_whole_splits(client, program):
    # 台词 0~2000，四个各 500ms 的独立拆段
    add_line(client, program, "L1", 0, 2000, ["甲", "乙", "丙", "丁"])
    # 跳过 [600,1400)：切断 乙(500~1000) 与 丙(1000~1500)；甲、丁完整保留
    r = client.post(f"/programs/{program}/skips",
                    json={"s_start": 600, "s_end": 1400})
    assert r.status_code == 201, r.text

    rep = client.get(f"/programs/{program}/report").json()
    texts_alive = {v["text"] for v in rep["correctable"]}
    texts_cut = {v["text"] for v in rep["cut_by_skip"]}
    assert texts_alive == {"甲", "丁"}
    assert texts_cut == {"乙", "丙"}
    assert rep["counts"]["cut"] == 2

    # 跳过不占节目时间：丁稿钟 1500 → 节目钟 1500-800=700
    ding = next(v for v in rep["correctable"] if v["text"] == "丁")
    assert ding["p_start"] == 700 and ding["p_end"] == 1200


def test_cut_split_never_enters_a_batch(client, program):
    add_line(client, program, "L1", 0, 2000, ["甲", "乙", "丙", "丁"])
    client.post(f"/programs/{program}/skips",
                json={"s_start": 600, "s_end": 1400})
    batch = _window(client, program, 0, 2000).json()
    texts = {i["text"] for i in batch["items"]}
    assert texts == {"甲", "丁"}


def test_overlapping_skips_rejected(client, program):
    client.post(f"/programs/{program}/skips",
                json={"s_start": 100, "s_end": 200})
    r = client.post(f"/programs/{program}/skips",
                    json={"s_start": 150, "s_end": 300})
    assert r.status_code == 409


# --------------------------------------------------------------------------- #
# 锚点调整
# --------------------------------------------------------------------------- #

def test_anchor_shift_remaps_correctable_splits(client, program):
    add_line(client, program, "L1", 2000, 3000, ["晚到的口播"])
    # 新锚点：稿钟2000 → 节目钟5000
    r = client.post(f"/programs/{program}/anchors",
                    json={"s_time": 2000, "p_time": 5000})
    assert r.status_code == 201, r.text
    sched = client.get(f"/programs/{program}/schedule").json()
    item = sched["items"][0]
    assert item["p_start"] == 5000 and item["p_end"] == 6000


def test_anchor_cannot_move_frozen_split(client, program):
    add_line(client, program, "L1", 0, 1000, ["先播的"])
    add_line(client, program, "L2", 2000, 3000, ["后播的"])
    batch = _window(client, program, 0, 1000).json()  # L1 被冻结
    # 试图在稿钟 500 处改锚点 → 会改动已冻结拆段时刻
    r = client.post(f"/programs/{program}/anchors",
                    json={"s_time": 500, "p_time": 900})
    assert r.status_code == 409
    # 不影响已发出的批内容/时刻
    again = client.get(f"/windows/{batch['window_id']}").json()
    assert again["items"][0]["p_start"] == 0


def test_anchor_rejected_when_pushing_split_into_locked_window(client, program):
    add_line(client, program, "L1", 0, 1000, ["窗内"])
    add_line(client, program, "L2", 2000, 3000, ["被推的"])
    _window(client, program, 0, 1000)  # 锁定 [0,1000)
    # 把 L2 平移到节目钟 500 起 → 撞进锁定窗
    r = client.post(f"/programs/{program}/anchors",
                    json={"s_time": 2000, "p_time": 500})
    assert r.status_code == 409


# --------------------------------------------------------------------------- #
# "播了但没及时回传 / 下一窗先确认 / 重试前窗"
# --------------------------------------------------------------------------- #

def test_timeout_is_not_unplayed_and_later_window_can_confirm_first(client, program):
    add_line(client, program, "L1", 0, 1000, ["第一段"])
    add_line(client, program, "L2", 1000, 2000, ["第二段"])
    a = _window(client, program, 0, 1000).json()
    b = _window(client, program, 1000, 2000).json()

    # 下一窗口 B 先报已播
    rb = client.post(f"/windows/{b['window_id']}/receipt",
                     json={"batch_id": b["batch_id"]})
    assert rb.status_code == 200

    # A 没回执 ≠ 未播：重试 A 仍是原固定批，内容时刻不变
    a_retry = _window(client, program, 0, 1000).json()
    assert a_retry["batch_id"] == a["batch_id"]
    assert a_retry["window_status"] == "ISSUED"

    rep = client.get(f"/programs/{program}/report").json()
    assert rep["counts"]["confirmed"] == 1
    assert rep["counts"]["issued"] == 1

    # A 补回执后入证据
    ra = client.post(f"/windows/{a['window_id']}/receipt",
                     json={"batch_id": a["batch_id"]})
    assert ra.status_code == 200
    rep = client.get(f"/programs/{program}/report").json()
    assert rep["counts"]["confirmed"] == 2
    # 每个拆段只算一次播出
    assert len({s["split_id"] for s in rep["confirmed_on_air"]}) == 2


# --------------------------------------------------------------------------- #
# 明确完全未播 → 交回 → 替换
# --------------------------------------------------------------------------- #

def test_return_then_replace_then_stale_receipt_rejected(client, program):
    add_line(client, program, "L1", 0, 1000, ["旧批内容"])
    split_id = client.get(f"/programs/{program}/lines").json()["lines"][0] \
        ["splits"][0]["split_id"]
    old = _window(client, program, 0, 1000).json()

    # 未交回前不能替换/改动
    r = client.patch(f"/splits/{split_id}", json={"text": "新批内容"})
    assert r.status_code == 409

    # 明确证明完全未播并交回
    r = client.post(f"/windows/{old['window_id']}/return",
                    json={"batch_id": old["batch_id"]})
    assert r.status_code == 200 and r.json()["status"] == "RETURNED"

    # 交回幂等
    r = client.post(f"/windows/{old['window_id']}/return",
                    json={"batch_id": old["batch_id"]})
    assert r.status_code == 200 and r.json()["idempotent"] is True

    # 拆段重新可更正
    r = client.patch(f"/splits/{split_id}", json={"text": "新批内容"})
    assert r.status_code == 200

    # 重新请求同一半开窗 → 新固定批、新批编号
    new = _window(client, program, 0, 1000).json()
    assert new["batch_id"] != old["batch_id"]
    assert new["items"][0]["text"] == "新批内容"
    assert new["window_status"] == "ISSUED"

    # 旧批编号的回执不能确认替换后的内容
    r = client.post(f"/windows/{old['window_id']}/receipt",
                    json={"batch_id": old["batch_id"]})
    assert r.status_code == 409
    w = client.get(f"/windows/{old['window_id']}").json()
    assert w["window_status"] == "ISSUED"  # 没被旧回执确认

    # 交回旧批编号同样被拒
    r = client.post(f"/windows/{old['window_id']}/return",
                    json={"batch_id": old["batch_id"]})
    assert r.status_code == 409

    # 新批正确回执才能入证据
    r = client.post(f"/windows/{old['window_id']}/receipt",
                    json={"batch_id": new["batch_id"]})
    assert r.status_code == 200
    rep = client.get(f"/programs/{program}/report").json()
    assert rep["counts"]["confirmed"] == 1
    assert rep["confirmed_on_air"][0]["text"] == "新批内容"


def test_cannot_return_confirmed_window(client, program):
    add_line(client, program, "L1", 0, 1000, ["x"])
    b = _window(client, program, 0, 1000).json()
    client.post(f"/windows/{b['window_id']}/receipt",
                json={"batch_id": b["batch_id"]})
    r = client.post(f"/windows/{b['window_id']}/return",
                    json={"batch_id": b["batch_id"]})
    assert r.status_code == 409


def test_return_with_wrong_batch_id_rejected(client, program):
    add_line(client, program, "L1", 0, 1000, ["x"])
    b = _window(client, program, 0, 1000).json()
    r = client.post(f"/windows/{b['window_id']}/return",
                    json={"batch_id": b["batch_id"] + 1})
    assert r.status_code == 409
    w = client.get(f"/windows/{b['window_id']}").json()
    assert w["window_status"] == "ISSUED"


# --------------------------------------------------------------------------- #
# 跨窗口不重复计算
# --------------------------------------------------------------------------- #

def test_confirmed_split_not_reissued_in_later_windows(client, program):
    add_line(client, program, "L1", 0, 1000, ["甲"])
    add_line(client, program, "L2", 1000, 2000, ["乙"])
    b1 = _window(client, program, 0, 1000).json()
    client.post(f"/windows/{b1['window_id']}/receipt",
                json={"batch_id": b1["batch_id"]})
    b2 = _window(client, program, 1000, 2000).json()
    assert {i["text"] for i in b2["items"]} == {"乙"}

    # 任何迟到的、编号不符的回执都无法让"甲"再确认一次
    r = client.post(f"/windows/{b2['window_id']}/receipt",
                    json={"batch_id": b1["batch_id"]})
    assert r.status_code == 409
    rep = client.get(f"/programs/{program}/report").json()
    confirmed_ids = [s["split_id"] for s in rep["confirmed_on_air"]]
    assert len(confirmed_ids) == len(set(confirmed_ids)) == 1


def test_line_split_validation_rejects_gapped_splits(client, program):
    r = client.post(f"/programs/{program}/lines", json={
        "code": "BAD", "s_start": 0, "s_end": 1000,
        "splits": [
            {"idx": 0, "s_start": 0, "s_end": 400, "text": "a"},
            {"idx": 1, "s_start": 500, "s_end": 1000, "text": "b"},
        ],
    })
    assert r.status_code == 422


def test_404_for_unknown_program(client):
    assert client.get("/programs/999/report").status_code == 404
    assert client.patch("/splits/999", json={"text": "x"}).status_code == 404
