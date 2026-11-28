"""按需求叙事走一遍完整流程（冒烟脚本）。"""
import sys
import os
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient

from app.main import create_app

# 每次用独立临时工作区与 vault，脚本可反复运行、互不残留
SMOKE_DIR = tempfile.mkdtemp(prefix="smoke_subtitle-")
SMOKE_DB = os.path.join(SMOKE_DIR, "smoke.db")

app = create_app(SMOKE_DB)
c = TestClient(app)

pid = c.post("/programs", json={
    "code": "LIVE01", "name": "晚间直播", "grid_ms": 1000,
    "anchor_script": 0, "anchor_program": 0,
}).json()["program_id"]


def line(code, s0, s1, texts):
    n = len(texts)
    step = (s1 - s0) // n
    splits = [{"idx": i, "text": t,
               "s_start": s0 + i * step,
               "s_end": s0 + (i + 1) * step if i < n - 1 else s1}
              for i, t in enumerate(texts)]
    r = c.post(f"/programs/{pid}/lines",
               json={"code": code, "s_start": s0, "s_end": s1, "splits": splits})
    assert r.status_code == 201, r.text


# 稿钟 0~4000 共 4 条台词
line("N1", 0, 1000, ["开场"])
line("N2", 1000, 2000, ["口播甲", "口播乙"])
line("N3", 2000, 3000, ["第三段"])
line("N4", 3000, 4000, ["收尾"])

# 主播跳过稿钟 [1200,1800)：切断 N2 的两个拆段（1000~1500 / 1500~2000 各被咬）
r = c.post(f"/programs/{pid}/skips", json={"s_start": 1200, "s_end": 1800})
assert r.status_code == 201, r.text

# 迟到口播更正（还未发批）
sid = c.get(f"/programs/{pid}/lines").json()["lines"][0]["splits"][0]["split_id"]
assert c.patch(f"/splits/{sid}", json={"text": "开场（更正）"}).status_code == 200

# 窗 W1=[0,1000) 拿固定批；跳过之后 N3 稿钟2000 -> 节目钟1400，落不进 W1
w1 = c.post(f"/programs/{pid}/windows", json={"p_start": 0, "p_end": 1000}).json()
print("W1 批内容:", [(i["text"], i["p_start"], i["p_end"]) for i in w1["items"]])
assert [i["text"] for i in w1["items"]] == ["开场（更正）"]

# 重试 W1：同一个固定批
w1r = c.post(f"/programs/{pid}/windows", json={"p_start": 0, "p_end": 1000})
assert w1r.status_code == 200 and w1r.json()["batch_id"] == w1["batch_id"]

# 下一窗 W2=[1000,2000) 先报已播（W1 回执迟到）
w2 = c.post(f"/programs/{pid}/windows", json={"p_start": 1000, "p_end": 2000}).json()
print("W2 批内容:", [(i["text"], i["p_start"], i["p_end"]) for i in w2["items"]])
assert c.post(f"/windows/{w2['window_id']}/receipt",
              json={"batch_id": w2["batch_id"]}).status_code == 200

# W1 没回执 ≠ 未播：服务端不会自动释放，重试仍是原固定批，再补已播回执
w1again = c.post(f"/programs/{pid}/windows", json={"p_start": 0, "p_end": 1000}).json()
assert w1again["batch_id"] == w1["batch_id"] and w1again["window_status"] == "ISSUED"
assert c.post(f"/windows/{w1['window_id']}/receipt",
              json={"batch_id": w1["batch_id"]}).status_code == 200

# 已播字幕一个字不能回写
assert c.patch(f"/splits/{sid}", json={"text": "想改回"}).status_code == 409

# 新锚点：稿钟3000 -> 节目钟2400（与 N3 已确认终点 2400 严格衔接，不回写已播）
r = c.post(f"/programs/{pid}/anchors", json={"s_time": 3000, "p_time": 2400})
assert r.status_code == 201, r.text
# 任何会挪动已确认边界的锚点必须被拒
r = c.post(f"/programs/{pid}/anchors", json={"s_time": 3000, "p_time": 1500})
assert r.status_code == 409

# W3 收"收尾"（映射到节目钟 [2400,3400)），发出后编码器证明完全未播并交回，再替换
w3 = c.post(f"/programs/{pid}/windows", json={"p_start": 2000, "p_end": 3000}).json()
print("W3 批内容:", [(i["text"], i["p_start"], i["p_end"]) for i in w3["items"]])
assert [i["text"] for i in w3["items"]] == ["收尾"]
assert c.post(f"/windows/{w3['window_id']}/return",
              json={"batch_id": w3["batch_id"]}).status_code == 200
# 交回后才能更正并替换
end_sid = w3["items"][0]["split_id"]
assert c.patch(f"/splits/{end_sid}", json={"text": "收尾（终版）"}).status_code == 200
w3b = c.post(f"/programs/{pid}/windows", json={"p_start": 2000, "p_end": 3000}).json()
assert w3b["batch_id"] != w3["batch_id"]
assert w3b["items"][0]["text"] == "收尾（终版）"
# 旧批编号回执不能确认替换后的内容
assert c.post(f"/windows/{w3['window_id']}/receipt",
              json={"batch_id": w3["batch_id"]}).status_code == 409
assert c.post(f"/windows/{w3['window_id']}/receipt",
              json={"batch_id": w3b["batch_id"]}).status_code == 200

rep = c.get(f"/programs/{pid}/report").json()
print("制片查询 counts:", rep["counts"])
print("  已确认:", [s["text"] for s in rep["confirmed_on_air"]])
print("  已发未确认:", [s["text"] for s in rep["issued_unconfirmed"]])
print("  可更正:", [s["text"] for s in rep["correctable"]])
print("  被跳过切断:", [s["text"] for s in rep["cut_by_skip"]])
assert rep["counts"] == {"confirmed": 3, "issued": 0, "correctable": 0, "cut": 2}
ids = [s["split_id"] for s in rep["confirmed_on_air"]]
assert len(ids) == len(set(ids))  # 无重复计算

# --------------------------------------------------------------------------- #
# 多人协作草稿（另一条**未发出**的台词，演示并发旧版本编辑 → 选择性撤回 → 采纳）
# --------------------------------------------------------------------------- #
line("N5", 4000, 5000, ["abcd"])
c_draft_split = c.get(f"/programs/{pid}/lines").json()["lines"][-1]["splits"][0]
csid = c_draft_split["split_id"]
dd = c.post(f"/splits/{csid}/draft", json={"editor": "alice"}).json()
did = dd["draft_id"]
assert dd["text"] == "abcd"

# 甲在初版删 "bc"；乙同时基于初版在 b|c 间插 "X" → aXd
ad = c.post(f"/drafts/{did}/delete", json={
    "editor": "alice", "op_no": "a-del", "base_version": 1,
    "start": 1, "end": 3}).json()
c.post(f"/drafts/{did}/insert", json={
    "editor": "bob", "op_no": "b-ins", "base_version": 1,
    "position": 2, "text": "X"})
assert c.get(f"/drafts/{did}").json()["text"] == "aXd"
# 甲撤回自己的删除 → abXcd（乙的 X 与丙后续编辑都不被抹掉）
c.post(f"/drafts/{did}/revoke", json={
    "editor": "alice", "op_no": "a-rev", "target_op": ad["op_id"]})
assert c.get(f"/drafts/{did}").json()["text"] == "abXcd"

# 制片把草稿版本 3（aXd）采纳到直播稿（预期直播稿版本 1）
live0 = c.get(f"/splits/{csid}/live").json()
adopted = c.post(f"/splits/{csid}/adopt", json={
    "draft_id": did, "draft_version": 3,
    "expected_live_version": live0["live_version"], "producer": "producer"})
assert adopted.status_code == 200, adopted.text
assert adopted.json()["text"] == "aXd"          # 恰好等于所选草稿版本
assert c.get(f"/drafts/{did}").json()["text"] == "abXcd"  # 草稿不被反向覆盖
# 同一预期版本的竞争采纳被拒
race = c.post(f"/splits/{csid}/adopt", json={
    "draft_id": did, "draft_version": 4,
    "expected_live_version": live0["live_version"], "producer": "producer"})
assert race.status_code == 409
print("协作草稿: 初版 abcd → 撤回删除后 abXcd，采纳版本3 aXd；竞争采纳 409")

# --------------------------------------------------------------------------- #
# 播前密稿托管：收存 → 备份 → 撤回（加密粉碎）→ 空工作区恢复
# --------------------------------------------------------------------------- #
pid2 = c.post("/programs", json={
    "code": "NEWS02", "name": "叫停的特别节目", "grid_ms": 1000,
    "anchor_script": 0, "anchor_program": 0,
}).json()["program_id"]

# 按节目收存两份；即使文字完全相同，也是两个独立编号、两把独立 DEK
same_text = "头条密稿：今晚的嘉宾名单"
g1 = c.post(f"/programs/{pid2}/secrets",
            json={"text": same_text, "operator": "值班制片"}).json()["doc_id"]
g2 = c.post(f"/programs/{pid2}/secrets",
            json={"text": same_text, "operator": "值班制片"}).json()["doc_id"]
g3 = c.post(f"/programs/{pid2}/secrets",
            json={"text": "另一条可以继续读的密稿"}).json()["doc_id"]
assert g1 != g2 != g3
assert c.get(f"/secrets/{g1}").json()["text"] == same_text

# 工作区备份（独立于主库的备份文件，只有密文）
backup = c.post("/secret-backups").json()
bid = backup["backup_id"]
print(f"工作区备份: {bid}，含 {backup['doc_count']} 份密稿（仅密文）")

# 备份之后才收存的密稿：不会进入任何该备份的恢复结果
g4 = c.post(f"/programs/{pid2}/secrets",
            json={"text": "备份之后才收存，恢复时不该出现"}).json()["doc_id"]

# 撤回 g1：主库与全部备份资料同步加密粉碎，可安全重试
w = c.post(f"/secrets/{g1}/withdraw", json={"operator": "值班制片"})
assert w.status_code == 200 and w.json()["status"] == "WITHDRAWN"
assert c.post(f"/secrets/{g1}/withdraw", json={}).json()["idempotent"] is True
assert c.get(f"/secrets/{g1}").status_code == 410          # 只给元数据
assert c.get(f"/secrets/{g2}").json()["text"] == same_text  # 同文字另一份不受影响

# 主工作区"丢失"：新库 + 同一备份保管资料，在空工作区按备份编号恢复
# （演示与主服务一同部署的备份服务保管同一份 vault 资料）
RESTORED_DB = os.path.join(SMOKE_DIR, "restored.db")
app2 = create_app(RESTORED_DB, app.state.vault.root)
c2 = TestClient(app2)
with c2:
    r = c2.post(f"/secret-backups/{bid}/restore")
    assert r.status_code == 200, r.text
    print("恢复结果:", r.json())
    # 备份点之后的 g4 不在；撤回的 g1 只恢复元数据；g2/g3 原文可读
    assert c2.get(f"/secrets/{g4}").status_code == 404
    assert c2.get(f"/secrets/{g1}").status_code == 410
    assert c2.get(f"/secrets/{g2}").json()["text"] == same_text
    assert c2.get(f"/secrets/{g3}").json()["text"] == "另一条可以继续读的密稿"

# 字节级取证：撤回稿原文字节不存在于服务保留的任何持久资料中
needle = same_text.encode("utf-8")
import pathlib
retained = list(pathlib.Path(app.state.vault.root).rglob("*")) + \
           [pathlib.Path(SMOKE_DB)]
leaks = [str(p) for p in retained if p.is_file() and needle in p.read_bytes()]
assert not leaks, f"撤回原文仍可从保留资料还原: {leaks}"
print(f"取证扫描: 撤回稿原文字节在 {len(retained)} 份保留资料中均不可还原")

print("\nSMOKE OK")
