"""按需求叙事走一遍字幕委外译制流程（冒烟脚本）。

```bash
python3 scripts/outsource_smoke.py
```

演示：设定预算 → 派单（锁定原文与直播稿版本）→ 译者送审 → 制片验收/退回 →
取消整单未验收部分 → 超时失效 → 改稿推进版本使旧版本委外失效 → 交付查询。
使用临时工作区，脚本结束即清理。
"""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient

from app.main import create_app
from app.outsource_service import create_outsource_app

T0 = 1_800_000_000_000
DAY = 86_400_000
clock = {"now": T0}


def now_ms() -> int:
    return clock["now"]


tmp = tempfile.mkdtemp(prefix="outsource-smoke-")
db = os.path.join(tmp, "workspace.db")

main = TestClient(create_app(db))
main.__enter__()
out = TestClient(create_outsource_app(db, now_fn=now_ms))
out.__enter__()

# 既有节目/台词/拆段（直播稿仍由既有服务维护）
pid = main.post("/programs", json={
    "code": "LIVE-EP1", "name": "直播一期", "grid_ms": 1000,
    "anchor_script": 0, "anchor_program": 0,
}).json()["program_id"]
main.post(f"/programs/{pid}/lines", json={
    "code": "N1", "s_start": 0, "s_end": 3000,
    "splits": [
        {"idx": 0, "s_start": 0, "s_end": 1000, "text": "开场"},
        {"idx": 1, "s_start": 1000, "s_end": 2000, "text": "中段"},
        {"idx": 2, "s_start": 2000, "s_end": 3000, "text": "收尾"},
    ],
})
splits = [s["split_id"] for s in
          main.get(f"/programs/{pid}/lines").json()["lines"][0]["splits"]]

# 1) 制片设定节目预算
r = out.put(f"/programs/{pid}/budget", json={
    "producer": "producer", "op_no": "budget-1", "budget_cents": 1000})
assert r.status_code == 201, r.text
print("预算:", r.json())

# 2) 派单：一名译者、目标语言 es、截止时刻晚于派单，锁定每项原文/版本
r = out.post("/orders", json={
    "producer": "producer", "op_no": "dispatch-1", "program_id": pid,
    "translator": "translator_es", "target_lang": "es",
    "deadline": T0 + DAY,
    "items": [
        {"split_id": splits[0], "quote_cents": 100},
        {"split_id": splits[1], "quote_cents": 200},
        {"split_id": splits[2], "quote_cents": 150},
    ],
})
assert r.status_code == 201, r.text
order = r.json()
print("派单:", {i["split_id"]: (i["source_text"], i["source_live_version"],
                             i["quote_cents"]) for i in order["items"]})
assert r.json()["quote_total_cents"] == 450

# 整单必须当场足额：再派 600 分的单会超预算 → 整单拒绝
r = out.post("/orders", json={
    "producer": "producer", "op_no": "dispatch-too-big", "program_id": pid,
    "translator": "translator_en", "target_lang": "en",
    "deadline": T0 + DAY,
    "items": [{"split_id": splits[1], "quote_cents": 600}],
})
assert r.status_code == 409, r.text
print("超预算派单被拒:", r.json()["detail"])
b = out.get(f"/programs/{pid}/budget").json()
assert b["held_cents"] == 450 and b["available_cents"] == 550

# 3) 译者能查到自己接单时的原文
item0, item1, item2 = (i["item_id"] for i in order["items"])
got = out.get(f"/items/{item0}?actor=translator_es").json()
assert got["source_text"] == "开场"
# 别人的单看不到
assert out.get(f"/items/{item0}?actor=translator_fr").status_code == 403

# 4) 逐项送审
for item, text in ((item0, "Apertura"), (item1, "Segmento")):
    r = out.post(f"/items/{item}/submit", json={
        "translator": "translator_es", "op_no": f"submit-{item}",
        "text": text})
    assert r.status_code == 200, r.text

# 5) 制片验收一项、退回一项
assert out.post(f"/items/{item0}/accept", json={
    "producer": "producer", "op_no": "accept-1"}).status_code == 200
r = out.post(f"/items/{item1}/return", json={
    "producer": "producer", "op_no": "return-1", "reason": "术语需统一"})
assert r.status_code == 200 and r.json()["status"] == "RETURNED"
b = out.get(f"/programs/{pid}/budget").json()
print("验收+退回后预算:", b)
# 验收项转为应付；退回项释放；未处理的第三项仍占用
assert b["payable_cents"] == 100 and b["held_cents"] == 150

# 6) 取消整单未验收部分：已验收转为的应付不扣回
assert out.post(f"/orders/{order['order_id']}/cancel", json={
    "producer": "producer", "op_no": "cancel-1"}).status_code == 200
b = out.get(f"/programs/{pid}/budget").json()
assert b["payable_cents"] == 100 and b["held_cents"] == 0

# 7) 截止未送审失效：新派一项，到截止后未送审即失效并释放报价
clock["now"] = T0
r = out.post("/orders", json={
    "producer": "producer", "op_no": "dispatch-2", "program_id": pid,
    "translator": "translator_fr", "target_lang": "fr",
    "deadline": clock["now"] + DAY,
    "items": [{"split_id": splits[0], "quote_cents": 300}],
})
assert r.status_code == 201, r.text
late_order = r.json()
late_item = late_order["items"][0]["item_id"]
clock["now"] += 2 * DAY
rep = out.get(f"/programs/{pid}/report").json()
assert {i["item_id"]: i["status"] for i in rep["items"]}[late_item] == \
    "EXPIRED"
print("超时失效后预算:", {k: rep[k] for k in
                     ("budget_cents", "held_cents", "payable_cents",
                      "available_cents")})

# 8) 改稿推进直播稿版本 → 旧版本未验收委外立即失效；已验收仍可追账
#    注意：同拆段同版本同语言已有“已验收”时不能再派；用另一拆段演示。
clock["now"] = T0 + 3 * DAY
r = out.post("/orders", json={
    "producer": "producer", "op_no": "dispatch-3", "program_id": pid,
    "translator": "translator_es", "target_lang": "es",
    "deadline": clock["now"] + DAY,
    "items": [{"split_id": splits[2], "quote_cents": 120}],
})
assert r.status_code == 201, r.text
void_order = r.json()
void_item = void_order["items"][0]["item_id"]
out.post(f"/items/{void_item}/submit", json={
    "translator": "translator_es", "op_no": "submit-void", "text": "Viejo"})
# 既有改稿流程推进版本
r = main.patch(f"/splits/{splits[2]}", json={"text": "收尾（更正）"})
assert r.status_code == 200 and r.json()["live_version"] == 2
assert out.get(f"/items/{void_item}?actor=producer").json()["status"] == "VOID"
assert out.post(f"/items/{void_item}/accept", json={
    "producer": "producer", "op_no": "accept-void"}).status_code == 409
print("改稿后旧版本委外已失效，不能验收")

# 9) 制片查询：原文版本、处理结果、报价与预算三态
clock["now"] = T0 + 4 * DAY
rep = out.get(f"/programs/{pid}/report").json()
print("制片报告预算:", {k: rep[k] for k in
                   ("budget_cents", "held_cents", "payable_cents",
                    "available_cents")})
print("各项:", [(i["split_id"], i["status"], i["source_live_version"],
               i["quote_cents"]) for i in rep["items"]])
assert rep["payable_cents"] == 100
# 旧版已验收项仍在应付台账，可追账
assert len(rep["payables"]) == 1 and rep["payables"][0]["quote_cents"] == 100

# 10) 交付：仅当前直播稿版本、指定语言的已验收译文
#     拆段 1 在版本 1 的 es 已验收且版本未变，直接可见；
#     拆段 3 已推进到版本 2，其旧版已验收不计入当前交付。
clock["now"] = T0 + 4 * DAY
d = out.get(f"/programs/{pid}/deliverables?lang=es").json()
print("当前交付:", [(x["split_id"], x["source_text"], x["translation"])
                 for x in d["deliverables"]])
assert [x["split_id"] for x in d["deliverables"]] == [splits[0]]
assert d["deliverables"][0]["live_version"] == 1
assert d["stale_accepted_count"] == 0
# 拆段 3 推进版本后重派同语言，验收成功后旧版仍不进当前交付
r = out.post("/orders", json={
    "producer": "producer", "op_no": "dispatch-4", "program_id": pid,
    "translator": "translator_es", "target_lang": "es",
    "deadline": clock["now"] + DAY,
    "items": [{"split_id": splits[2], "quote_cents": 130}],
})
assert r.status_code == 201, r.text
fresh = r.json()["items"][0]["item_id"]
assert r.json()["items"][0]["source_live_version"] == 2
out.post(f"/items/{fresh}/submit", json={
    "translator": "translator_es", "op_no": "submit-fresh",
    "text": "Cierre v2"})
assert out.post(f"/items/{fresh}/accept", json={
    "producer": "producer", "op_no": "accept-fresh"}).status_code == 200
d = out.get(f"/programs/{pid}/deliverables?lang=es").json()
by_split = {x["split_id"]: x for x in d["deliverables"]}
assert by_split[splits[2]]["translation"] == "Cierre v2"
assert by_split[splits[2]]["live_version"] == 2
assert d["stale_accepted_count"] == 0   # 旧版失效项是 VOID，不算已验收

# 11) 操作号幂等：同号同载荷取回原结果
again = out.post("/orders", json={
    "producer": "producer", "op_no": "dispatch-1", "program_id": pid,
    "translator": "translator_es", "target_lang": "es",
    "deadline": T0 + DAY,
    "items": [
        {"split_id": splits[0], "quote_cents": 100},
        {"split_id": splits[1], "quote_cents": 200},
        {"split_id": splits[2], "quote_cents": 150},
    ],
})
assert again.status_code == 201 and again.json()["order_id"] == order["order_id"]
assert again.json()["idempotent"] is True
print("同号重放取回原译单", order["order_id"])

out.__exit__(None, None, None)
main.__exit__(None, None, None)
print("\nOUTSOURCE SMOKE OK")
