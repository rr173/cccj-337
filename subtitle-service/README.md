# 直播字幕服务

Python + FastAPI + SQLite。只做**稿/拆段登记、稿钟→节目钟调整、半开放播出窗与
固定批的发出/回执/交回、多人协作草稿、制片采纳与查询**；不识别语音、不渲染视频。

所有时间为整数毫秒；稿钟区间、节目钟窗一律为**半开 `[start, end)`**。
草稿文字位置一律按 **Unicode 码点**计数，删除区间同样是半开 `[start, end)`。

## 运行

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
SUBTITLE_DB=/tmp/sub.db .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
# 测试（含协作并发/撤回/采纳竞争/重启持久化）
.venv/bin/python -m pytest -q
# 按需求叙事走一遍完整流程
.venv/bin/python scripts/smoke.py
```

已有数据库可直接沿用：启动时幂等建表并**只增列**迁移（`splits.live_version`、
`batch_items.snap_text`），不删除、不改写既有稿件/批记录。草稿按需用
`POST /splits/{id}/draft` 为拆段建立（取建立时的直播稿文字为初版）；老库中的
既有拆段同样按此方式获得草稿。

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
一律 409。已播出的字幕文字一个字都不会被回写。直接改稿推进该拆段的
`live_version`（直播稿版本），并返回新版本号。

## 多人协作草稿

草稿是拆段文字的一份**独立演进线**，与直播稿互不覆盖。编辑身份用本地预设账号
（`GET /accounts`：

| 账号 | 角色 |
|---|---|
| `alice` / `bob` / `carol` / `dana` | 编辑（editor） |
| `producer` | 制片（producer） |

也可直接在 `accounts` 表增行。

### 创建与版本

```
POST /splits/{sid}/draft  {"editor":"alice"}
  → 首次：以拆段**当前**文字建立草稿初版 version=1（201）
  → 已存在：原样返回当前草稿，不覆盖其演进（200）
GET  /programs/{pid}/drafts           # 节目下所有草稿当前视图
GET  /drafts/{did}                    # 当前版本文字 + 直播稿文字/版本
GET  /drafts/{did}/versions           # 全部历史完整版本（文字/操作者/操作号/类型）
GET  /drafts/{did}/versions/{v}       # 指定版本的完整文字
GET  /drafts/{did}/ops                # 操作归属、类型、ACTIVE/REVOKED/APPLIED、被谁撤回
GET  /splits/{sid}/live               # 直播稿当前文字、live_version、状态
```

每个**被接受**的插入/删除/撤回都生成一个完整版本（`version` 单调递增），版本可
永远查询，也可作为任意后续操作的 `base_version`。

### 提交插入/删除

```
POST /drafts/{did}/insert {"editor","op_no","base_version","position","text"}
POST /drafts/{did}/delete {"editor","op_no","base_version","start","end"}
  → 201 接受；200 同操作号同载荷重试（幂等，返回首次结果）
  → 409 同操作号换了载荷；或撤回违规
  → 422 位置越界 / 空区间 / 空文本（不产生任何部分修改）
  → 404 草稿或所依据版本不存在
```

字符身份模型：每个字符有稳定身份，插入贡献新身份，删除记录被遮去的身份集合。

* **删除**只遮去操作者在 `base_version` 里选中的那些字符身份，不会顺带删掉别人
  此后插入的字。
* **插入**锚定在 `base_version` 中 `position` 两侧字符身份之间：右字符之后被删
  也不丢字；不同旧间隙保持原有先后；同一旧间隙的并发插入按**服务接受先后**
  整体连接，每次插入的文本不与他人交错。
* 允许依据任意仍可查询的历史版本修改；越界/不存在的版本拒绝且不部分应用。
* 幂等键为 `(草稿, 编辑, op_no)`，连同载荷哈希落库，**服务重启后仍生效**。

### 撤回

```
POST /drafts/{did}/revoke {"editor","op_no","target_op"}
  → 201 接受；200 同操作号同载荷重试
  → 403 不能撤回别人的操作
  → 409 目标已撤回 / 目标是撤回本身（不支持撤回的撤回）
```

* 撤回插入：只去掉该操作贡献的字符；别人插在其中的字仍在原相对位置。
* 撤回删除：只恢复被该操作遮去、**且没有仍有效删除遮住**的原字符，不以整段
  旧文本覆盖当前稿。
* 撤回本身也生成版本、按操作号幂等；不支持撤回的撤回。

示例（原稿 `abcd`）：甲基于初版删 `bc`，乙也基于初版在 `b|c` 间插 `X`，当前
`aXd`；甲撤回后 `abXcd`。若乙另外也删除了初版的 `c`，甲撤回后为 `abXd`。

### 制片采纳

```
POST /splits/{sid}/adopt
  {"producer","draft_id","draft_version","expected_live_version"}
  → 200 直播稿文字恰好等于指定草稿版本，live_version +1
  → 409 直播稿自 expected_live_version 起已被别的编辑/采纳改变，
         或拆段已 FROZEN/CONFIRMED（已发到编码器）；两边都不变
  → 403 非制片账号；404 拆段/草稿/版本不存在
```

采纳是原子的乐观并发：校验预期直播稿版本后一次性写入。成功只取**指定草稿版本**
的快照，不混入随后到达的协作修改；草稿本身不受影响。交回（完全未播）后拆段回到
`FREE`，可在新的直播稿版本上重新采纳。

### 与现有协议的关系

* 直接改稿、发批、交回、回执接口继续可用并遵守原规则。
* 直接改稿与采纳都会推进 `live_version`，因此二者会互相触发采纳的版本冲突。
* 批一旦发出，其文字用发出时的快照固定：之后继续编辑直播稿（交回后）或编辑/
  撤回草稿，都不会改变已发批的文字。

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
| PATCH | `/splits/{id}` | 迟到口播文字更正（仅 FREE），推进直播稿版本 |
| POST | `/splits/{id}/draft` | 为拆段创建协作草稿（取当前文字为初版） |
| GET | `/programs/{pid}/drafts` | 节目下草稿当前视图 |
| GET | `/drafts/{did}` | 草稿当前文字/版本 |
| GET | `/drafts/{did}/versions` | 草稿全部历史完整版本 |
| GET | `/drafts/{did}/versions/{v}` | 指定版本完整文字 |
| GET | `/drafts/{did}/ops` | 操作归属与撤回状态 |
| POST | `/drafts/{did}/insert` | 插入（码点位置，可依据历史版本） |
| POST | `/drafts/{did}/delete` | 删除（半开码点区间，可依据历史版本） |
| POST | `/drafts/{did}/revoke` | 撤回自己的一次插入/删除 |
| POST | `/splits/{sid}/adopt` | 制片采纳草稿版本到直播稿 |
| GET | `/splits/{sid}/live` | 直播稿当前文字与版本 |
| POST | `/programs/{pid}/windows` | 请求半开播出窗/重试取固定批 |
| GET | `/programs/{pid}/windows` | 窗口列表 |
| GET | `/windows/{wid}` | 查窗当前批 |
| POST | `/windows/{wid}/receipt` | 已播回执 |
| POST | `/windows/{wid}/return` | 完全未播证明并交回 |
| GET | `/programs/{pid}/report` | 制片四象限查询 |
| GET | `/programs/{pid}/schedule` | 可更正稿段当前节目钟排期 |
