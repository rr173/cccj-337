# 直播字幕服务

Python + FastAPI + SQLite。只做**稿/拆段登记、稿钟→节目钟调整、半开放播出窗与
固定批的发出/回执/交回、制片查询**；不识别语音、不渲染视频。

所有时间为整数毫秒；稿钟区间、节目钟窗一律为**半开 `[start, end)`**。

## 运行

```bash
uv venv .venv
uv pip install --python .venv/bin/python -r requirements.txt
SUBTITLE_DB=/tmp/sub.db .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
# 测试
.venv/bin/python -m pytest -q
```

## 领域模型

| 概念 | 含义 |
|---|---|
| 节目 program | 一期节目；指定网格 `grid_ms` 和初始锚点 `(anchor_script, anchor_program)` |
| 台词 line | 按唯一编号 `code` 登记，带稿中毫秒区间 `[s_start,s_end)` |
| 拆段 split | 台词内独立字幕拆段，首尾相接铺满台词；状态 `FREE/FROZEN/CONFIRMED` |
| 跳过 skip | 稿钟 `[s_start,s_end)` 连续部分被主播跳过，**不占节目时间** |
| 锚点 anchor | 一对 `(s_time,p_time)`，从该稿钟点起 1ms 稿钟兑 1ms 节目钟 |
| 播出窗 window | 编码器请求的半开节目钟区间，按网格对齐、窗间不重叠 |
| 批 batch | 窗首次发出时生成的**固定**内容清单；重试同一窗返回同一批 |

### 稿钟 → 节目钟

对稿钟点 `s`，取 `anchor.s_time <= s` 的**最晚锚点**（初始锚点兜底），则：

```
p(s) = anchor.p_time + (s - anchor.s_time)
       − Σ 跳过段与 [anchor.s_time, s) 的交集长度
```

锚点之前的跳过已折进锚点的 `p_time`，不会被重复扣减；跳过段不占节目时间，
因此跳过结束后节目钟比稿钟"少走"跳过的长度。

### 调整合法性（锚点/跳过，违例返回 409）

1. 跳过段之间不得重叠（相邻允许）。
2. `FROZEN/CONFIRMED` 拆段映射出的节目钟时刻一个毫秒都不许变——已发出/已播
   字幕不可回写。
3. `FREE` 且完整存活的拆段映射后必须保持正时长、不倒序、不互相重叠，且不得
   进入任何已锁定播出窗（`ISSUED/CONFIRMED`）。半开区间相邻合法。
4. 被跳过切到的拆段**整体弃用**（`cut_by_skip`），绝不把跳过内容的一半当
   完整字幕，也不会进入任何批。

## 窗口/批协议

```
POST /programs/{pid}/windows  {p_start,p_end}   # 网格对齐；锁定窗之间不重叠
  → 首次：建窗+固定批，命中拆段 FREE→FROZEN
  → 同界重试且批未交回：200 返回同一个批（reused=true）
  → 同界窗此前已 RETURNED：获准替换，发新批（新 batch_id）

POST /windows/{wid}/receipt  {batch_id}         # 明确"已播"
  → 编号与当前批相符且窗为 ISSUED：窗 CONFIRMED、拆段 CONFIRMED，入播出证据
  → 已 CONFIRMED 的同批回执：幂等
  → 批编号不符（含替换后的旧批回执）：409，绝不确认
  → 已 RETURNED：409

POST /windows/{wid}/return   {batch_id}         # 明确证明"完全未播"并交回
  → 编号相符且窗为 ISSUED：拆段释放回 FREE，窗 RETURNED，之后才能替换
  → 已 CONFIRMED：409（超时不等于未播，没有明确未播证明不能交回）
  → 编号不符：409
```

关键语义：

* **批一发出，除非获准交回，该窗的内容和时刻都不能再改。** 没有回执（编码器
  播了但没及时回传、下一窗先报已播、重试前窗）不代表未播，窗保持 `ISSUED`。
* 只有编码器**明确证明整批完全未播**才能交回；交回后同界请求才生成替换批。
* 与批编号不符的旧回执不能确认替换后的内容；所有回执（含被拒）都落
  `receipts` 表留痕。
* 本服务不做无缝跨编码器抢主：窗/批状态以服务端单点为准。

## 迟到口播更正

`PATCH /splits/{id} {"text": ...}` 仅当拆段为 `FREE` 时允许；`FROZEN/CONFIRMED`
一律 409。已播出的字幕文字一个字都不会被回写。

## 制片查询

`GET /programs/{pid}/report` 分四类，每个拆段恰好归入一类：

* `confirmed_on_air`：画面已确认显示（凭当前批的明确已播回执）
* `issued_unconfirmed`：批已发出、尚未确认（可能已播但回执迟到）
* `correctable`：仍可更正的存活稿段
* `cut_by_skip`：被跳过切断、不完整而弃用的拆段

确认只认当前批编号，且拆段状态单向迁移（FREE→FROZEN→CONFIRMED，交回时
FROZEN→FREE），跨窗口迟到回执不可能把同一字幕重复算成两次播出。

## 主要端点一览

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/programs` | 建节目（网格+初始锚点） |
| POST | `/programs/{pid}/lines` | 登记台词与字幕拆段 |
| GET | `/programs/{pid}/lines` | 查台词/拆段及状态 |
| POST | `/programs/{pid}/skips` | 主播跳过连续稿段 |
| POST | `/programs/{pid}/anchors` | 提交稿钟/节目钟锚点 |
| PATCH | `/splits/{id}` | 迟到口播文字更正（仅 FREE） |
| POST | `/programs/{pid}/windows` | 请求半开播出窗/重试取固定批 |
| GET | `/programs/{pid}/windows` | 窗口列表 |
| GET | `/windows/{wid}` | 查窗当前批 |
| POST | `/windows/{wid}/receipt` | 已播回执 |
| POST | `/windows/{wid}/return` | 完全未播证明并交回 |
| GET | `/programs/{pid}/report` | 制片四象限查询 |
| GET | `/programs/{pid}/schedule` | 可更正稿段当前节目钟排期 |
