# 直播字幕服务

Python + FastAPI + SQLite。只做**稿/拆段登记、稿钟→节目钟调整、半开放播出窗与
固定批的发出/回执/交回、多人协作草稿、制片采纳与查询**；不识别语音、不渲染视频。

所有时间为整数毫秒；稿钟区间、节目钟窗一律为**半开 `[start, end)`**。
草稿文字位置一律按 **Unicode 码点**计数，删除区间同样是半开 `[start, end)`。

## 运行

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
SUBTITLE_DB=/tmp/sub.db VAULT_DIR=/var/lib/subtitle/vault \
  .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
# 独立部署的密稿备份服务（可与主服务分开运行/分开保管磁盘）
VAULT_DIR=/var/lib/subtitle/vault \
  .venv/bin/uvicorn app.backup_service:app --host 0.0.0.0 --port 8001
# 独立部署的字幕委外译制服务（与主服务共用同一 SQLite 工作区）
SUBTITLE_DB=/tmp/sub.db \
  .venv/bin/uvicorn app.outsource_service:app --host 0.0.0.0 --port 8002
# 测试（含协作并发/撤回/采纳竞争/重启持久化/密稿加密粉碎/崩溃恢复/委外并发）
.venv/bin/python -m pytest -q
# 按需求叙事走一遍完整流程
.venv/bin/python scripts/smoke.py
.venv/bin/python scripts/outsource_smoke.py
```

环境变量：`SUBTITLE_DB` 主工作区 SQLite；`VAULT_DIR` 密稿保管目录
（主密钥 `master.key`、撤回墓碑 `tombstones.db`、`backups/` 下的独立备份
文件）。默认 `VAULT_DIR` 取主库同目录下的 `vault/`。**主密钥文件应与主库、
备份文件分开存放并严格限制权限（服务自动以 0600 创建）；丢失 KEK 后所有
密稿都无法解密。**

已有数据库可直接沿用：启动时幂等建表并**只增列**迁移（`splits.live_version`、
`batch_items.snap_text`、新增 `secret_docs` 表），不删除、不改写既有稿件/批
记录。草稿按需用 `POST /splits/{id}/draft` 为拆段建立（取建立时的直播稿
文字为初版）；老库中的既有拆段同样按此方式获得草稿。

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

## 播前密稿托管

独立于直播稿与协作草稿的一套收存/撤回/备份恢复机制，沿用 Python、FastAPI、
SQLite，不依赖外部账号系统。

### 加密粉碎模型（撤回为何不可还原）

* **逐稿 DEK**：每次收存生成一把独立的 32 字节内容密钥，AES-256-GCM 加密
  原文；即使两份密稿文字完全相同，密文、DEK、编号也各自独立，可分别撤回。
* **KEK 包装**：DEK 由独立主密钥文件 `vault/master.key`（0600）以
  AES-256-GCM 包装后入库。主库与所有备份文件里只有密文、nonce、wrapped DEK，
  从不出现原文。
* **撤回即销毁密钥材料**：撤回一个编号时——
  1. 先在与主库**独立的墓碑库** `vault/tombstones.db` 落撤回记录（编号、节目、
     收存/撤回时间、操作人、原文 sha256；不含原文）；
  2. 主库事务内把该编号的 `ciphertext/nonce/wrapped_dek` 清空，只留元数据；
  3. 逐份备份文件删除该编号密文并 `VACUUM`，物理回收含旧密文的页；
  4. 主库执行 `wal_checkpoint(TRUNCATE)` + `VACUUM`，WAL/空闲页也不残留。

  撤回成功后，即使拿到 KEK 也没有该编号的 DEK/密文可解——**密码学上不可
  还原**，而不只是接口隐藏。管理边界为本部署的持久工作区与备份资料（含服务
  保管的中间文件）；使用者先前自行另存的副本、磁盘物理残留不在此列。
* **墓碑抗替换**：墓碑独立于主库。主库文件被旧拷贝替换、服务重启后，启动
  对账（`SecretService.reconcile`，也可由备份服务 `POST /admin/reconcile`
  触发）会按墓碑重新强制执行撤回：补回"仅元数据"的撤回行、重新抹净所有
  备份。撤回未返回成功时，对同一编号重试是幂等的。

### 备份与恢复

```
POST /secret-backups                       # 建工作区备份 → 稳定备份编号
GET  /secret-backups/{bid}                 # 备份清单（只有编号，无原文）
POST /secret-backups/{bid}/restore         # 仅允许在空工作区恢复
```

* 备份是 `vault/backups/<备份编号>.db` 的**独立 SQLite 文件**，经
  `.staging/` 临时文件 + 原子 rename 发布，可脱离主库单独保管/下载（见
  备份服务 `GET /backups/{bid}/download`）。
* 恢复是某一备份时点的快照：只含备份当时已收存的密稿，**备份之后才收存的
  不进入恢复结果**；编号保持不变，不会把一份恢复成两份。
* 已全局撤回的编号为例外：只恢复编号、所属节目、收存与撤回时间，**不交付
  原文**（读取返回 410）。恢复旧备份不能覆盖撤回决定——恢复时全局墓碑优先
  于备份内密文。
* 恢复在单个主库事务内完成：要么整份快照一次可用，要么明确 409 报错、工作区
  原样不动，读请求不可能看到只恢复了一部分的状态。非空工作区拒绝恢复。
* 撤回后备份编号仍可用于恢复同批中的其他密稿；同批未撤回密稿不受影响。

### 崩溃与并发

写操作由主库全局写锁 + vault 复合排他锁（进程内 RLock，跨进程可重入
flock）串行化；备份/墓碑库用 DELETE 日志模式并保证连接关闭，不留持锁的
空闲事务。`app/faults.py` 提供注入点，测试以子进程 `os._exit(77)` 模拟
备份/撤回/恢复途中硬退出，验证：重启不复活原文、不产生重复密稿、撤回可
重试、半成品备份只留在 staging 并在启动时清理。

### 密稿端点

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/programs/{pid}/secrets` | 按节目收存一份原文，返回稳定密稿编号 |
| GET  | `/programs/{pid}/secrets` | 节目下密稿编号与状态（不含原文） |
| GET  | `/secrets/{doc_id}` | 按编号取原文；已撤回返回 410 + 元数据 |
| POST | `/secrets/{doc_id}/withdraw` | 全局撤回（加密粉碎），幂等可重试 |
| POST | `/secret-backups` | 创建工作区备份，返回备份编号 |
| GET  | `/secret-backups/{bid}` | 备份清单与墓碑信息 |
| POST | `/secret-backups/{bid}/restore` | 空工作区恢复（撤回编号只给元数据） |

独立备份服务（`app/backup_service.py`，默认端口 8001）另有
`GET /backups`、`GET /backups/{bid}`、`GET /backups/{bid}/download`、
`GET /tombstones`、`POST /admin/reconcile`。

## 字幕委外译制（独立服务）

`app/outsource_service.py`，默认端口 8002，**可单独启动**，与既有直播字幕
服务共用同一个 SQLite 工作区（`SUBTITLE_DB`）。委外记录完全归本服务管理，
直播稿仍由既有的改稿（`PATCH /splits/{id}`）与草稿采纳（`POST /splits/{id}/adopt`）
流程维护；本服务只读取拆段的原文与 `live_version`。

### 预算与报价

* 制片为节目**设定一次**预算，单位**分**，必须为非负整数；设定后不可修改
  （同值重复设定幂等）。未设预算的节目不能派单。
* 译单中每项报价必须为**正整数分**。
* 金额三态：`budget_cents`（预算）、`held_cents`（占用＝OPEN/SUBMITTED 报价和）、
  `payable_cents`（应付＝ACCEPTED 报价和）；`available_cents = 预算 − 占用 − 应付`。
* 派单**整单当场足额**：整单报价和 ≤ 当前可用，否则整单拒绝，不占用任何分。
* 退回 / 取消 / 超时 / 版本失效立即释放该项报价，余额可马上用于其他派单；
  验收把该项报价转为应付，**应付不会**因之后改稿、取消整单或重新派单而扣回。
  本服务只记录应付，不对接实际支付。

### 译单与失效规则

派单时指定一名译者、一个目标语言、一个**晚于派单时刻**的交稿截止时刻，以及
同一节目内若干互不相同的拆段及各自报价。每项**锁定派单时刻的原文与
直播稿版本**（`source_text`、`source_live_version`），译者可凭项编号查到自己
接单时的原文。

* 同一拆段、同一直播稿版本、同一目标语言，最多只能有一份有效委外
  （`OPEN/SUBMITTED`）或已验收译文（`ACCEPTED`）；由数据库部分唯一索引兜底。
* 冲突 / 拆段不属于该节目 / 余额不足 / 同一单内重复拆段 → **整单拒绝**，无部分落库。
* 译者可**逐项**送审；制片可逐项**验收 / 退回**已送审译文，也可**取消整单的
  未验收部分**（已验收项不受影响）。
* 到截止时刻仍未送审的项**失效**（`EXPIRED`）；按时送审的项在截止后仍可验收。
* **直接改稿或草稿采纳推进了某拆段的 `live_version`** 时，该拆段旧版本上尚未
  验收的委外**立即失效**（`VOID`，已送审的也不能再验收）。这由 SQLite 触发器
  在推进版本的同一事务内完成，服务读写在事务内再做一次惰性核对，两条路径都以
  服务最终落定的数据为准；已验收项不受影响，旧版已验收仍可追账。
* 身份使用本地预设：制片 `producer`；译者 `translator_es` / `translator_en` /
  `translator_fr`（可用 `POST /accounts` 增加）。译者只能查看和操作派给自己的译单。

### 操作号（幂等）

所有变更请求都带 `op_no`。以 `(身份, 操作号)` 为幂等键：**同号同载荷**重试
取回首次结果（包括首次的业务失败结果），**同号换载荷** 409。结果与操作记录
在同一个 `BEGIN IMMEDIATE` 事务内落盘，服务重启后仍然有效。

### 端点

| 方法 | 路径 | 说明 |
|---|---|---|
| GET  | `/health` | 存活 |
| GET  | `/accounts` | 本地预设身份 |
| POST | `/accounts` | 新增身份（`op_no`、`username`、`role`） |
| PUT  | `/programs/{pid}/budget` | 制片设定预算 `{producer, op_no, budget_cents}` |
| GET  | `/programs/{pid}/budget` | 预算三态 |
| POST | `/orders` | 派单 `{producer, op_no, program_id, translator, target_lang, deadline, items:[{split_id, quote_cents}]}` |
| GET  | `/orders?actor=` | 译单列表（译者只见自己的） |
| GET  | `/orders/{oid}?actor=` | 译单详情 |
| POST | `/orders/{oid}/cancel` | 取消整单未验收部分 `{producer, op_no}` |
| GET  | `/items?actor=` | 委外项列表（可按 program/status/lang/order 过滤） |
| GET  | `/items/{iid}?actor=` | 单项详情（含接单时原文） |
| POST | `/items/{iid}/submit` | 译者送审 `{translator, op_no, text}` |
| POST | `/items/{iid}/accept` | 制片验收 `{producer, op_no}` |
| POST | `/items/{iid}/return` | 制片退回 `{producer, op_no, reason}` |
| GET  | `/programs/{pid}/report` | 制片查询：预算三态、各项原稿版本/结果/报价、应付台账 |
| GET  | `/programs/{pid}/deliverables?lang=` | 指定语言中**与当前直播稿版本相符**的已验收译文 |
| GET  | `/splits/{sid}/translation?lang=` | 单个拆段当前版本的已验收译文 |

`deadline` 接受整数毫秒或 ISO-8601 时间字符串；一律按 UTC 解释，必须晚于派单时刻。

项状态：`OPEN` → `SUBMITTED` → `ACCEPTED` / `RETURNED`；`EXPIRED`（超时未送审）、
`CANCELLED`（整单取消）、`VOID`（直播稿版本推进）。

### 并发与重启

* 同一进程内所有读写在全局写锁 + `BEGIN IMMEDIATE` 事务内串行化；两个独立
  启动的委外实例（各自连接）共用同一 SQLite 时，同样由数据库写锁与唯一约束
  保证不超支、不重复计应付、同一操作号只落定一次。
* 派单、改稿、验收、超时并发时以**服务实际落定的顺序**为准：要么验收成功
  （随后改稿只会让它成为旧版已验收、不进当前交付），要么版本先推进使验收被拒。
* 全部状态、操作账本、触发器都在 SQLite 工作区里，重启后核对与续办不受影响。

### 与既有工作区的关系

启动委外服务时幂等新建 `outsource_accounts`、`outsource_budgets`、
`outsource_orders`、`outsource_items`、`outsource_ops` 五张表与相关索引，并
安装一个只作用于 `splits.live_version` 推进的触发器；不修改任何既有表结构或
稿件/窗口记录。既有节目/台词/窗口协议照常可用。

委外独立服务另有 `GET /health`；密稿备份独立服务另有 `GET /backups` 等，
详见上文密稿托管一节。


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
| PUT  | `/programs/{pid}/budget` | 制片设定节目委外预算（分） |
| POST | `/orders` | 派发委外译单（锁定原文与直播稿版本） |
| POST | `/items/{iid}/submit` | 译者逐项送审 |
| POST | `/items/{iid}/accept` | 制片逐项验收，转为应付 |
| POST | `/items/{iid}/return` | 制片逐项退回，释放报价 |
| GET  | `/programs/{pid}/deliverables` | 当前直播稿版本的已验收译文 |
