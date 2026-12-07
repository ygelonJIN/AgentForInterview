# 架构与实现

> **活文档约定**：本文档与 [关键决策总表.md](关键决策总表.md) 一样持续维护，永远反映**当前已落地的最新代码现状**（当前同步至 0-Key 空间时间旅行引擎 `app/travel_planner/`、Travel×Commerce 双 Agent 统一代价协商与 React 0-Key Leaflet 每日路线图，2026-12-07）。每次 `feat` 或架构/模块改动落地前必须同步更新本文件。

改代码前看这一份。目录约定、分层、顶层图、路由机制、统一选品引擎、行程子系统、过程展示、评测口径都在这里；
可公开的操作经验在 `经验文档/`，历史文档在 `归档/`。

## 全景

```text
                    ┌──────────────────────────────┐
                    │  ForYourTrip Web UI (React)   │  frontend/ (Vite + TS + Design Token)
                    └──────────────┬───────────────┘
                                   │ HTTP + SSE (/v1/chat/stream, /v1/catalog/*, /v1/memories/*, /v1/admin/*)
                    ┌──────────────▼───────────────┐
                    │  FastAPI Server (:8000)      │  auth_service + app/api/me.py + app/api/workspace.py
                    └──────────────┬───────────────┘
                    ┌──────────────▼───────────────┐
                    │  prepare（建 thread）         │
                    └──────────────┬───────────────┘
                    ┌──────────▼───────────┐
                    │ classify（全量小模型） │  1次小模型分诊 → 低置信主模型仲裁 → 关键词灾备
                    │ intent/commerce_trigger
                    └──────────┬───────────┘
                    ┌──────────▼───────────┐
                    │ 条件边（LangGraph原生）│  _route_target + Agent启停开关兜底
                    └─┬────┬────┬────┬────┬─┘
        ┌─────────────┐ ┌────────┐ ┌───────────┐ ┌──────────────────┐
        │ shopping    │ │ travel │ │ trip_gear │ │ customer_service │
        │ (统一选品/SQL)│ │(纯行程)│ │(行程+选品)│ │ / general        │
        └──────┬──────┘ └───┬────┘ └─────┬─────┘ └────────┬─────────┘
               └────────────┴──────────────┴─────────────────┘
                                    │
                    ┌───────────────▼───────────────┐
                    │           finalize            │
                    └───────────────────────────────┘

能力面（节点内调用，不持有编排）：
- Unified Selection Engine（app/selection/）：Query Planner + ChromaDB(products_v1) + SQLite FTS5 + RRF + Rerank + 三态终审
- Hybrid Retrieval：NL2SQL（订单/统计聚合）+ Text RAG（攻略/FAQ）
- Tool Registry（按 actor_id 与 Agent 白名单绑定）、Memory（短/长/MD+向量双存/按需提取）
```

五个节点 = 五个 Agent = 五条工具白名单，名字一一对应（`agent_capabilities.AGENT_TOOL_POLICIES`）。
`travel` 与 `trip_gear` 共用同一张行程图，差别只有 `with_gear`：前者剥掉装备段（`gear` / `owned` / `shop`），后者在 `commerce_trigger="confirm"` 时先在开局追问卡前置确认是否配穿搭/装备并算入总预算，见下文「行程子系统」。

分层：`app/main.py`（UI，只调 TurnGraph）→ `app/graphs/orchestrator.py`（`build_turn_graph()`）→ `app/graphs/subgraphs/*`（节点签名统一 `(state, runtime)`）→ `app/services/*`（无编排的领域能力）→ `app/selection` / `app/retrieval` / `app/memory` / `app/tools`。

## 一句请求的完整端到端链路（从输入到落屏）

```text
用户输入一句话
  │
  ▼ ① prepare（建 thread_id，记录用户消息，清洗无 reasoning_content 的旧工具消息）
  │
  ▼ ② classify（全量 1 次小模型语义分诊；<0.55 或 JSON 异常时主模型仲裁 1 次；纯寒暄/上下文延续跳过；全挂才退关键词灾备）
  │    输出：intent / intents / sub_intent / commerce_trigger(explicit|confirm|none) / trigger_reason
  │    [留痕卡片] 意图与检索 + Agent 路由与数据通路决策（agent_route）
  │
  ▼ ③ 条件边分发（_route_target + Agent 启停开关）
  │
  ├─▶【分支 A：纯购物（shopping）】
  │     ├─ 订单/均价/最贵/统计聚合 ──▶ NL2SQL 查 SQLite（带 actor_id 隔离）──▶ [留痕] nl2sql 卡片
  │     └─ 开放域选品/穿搭（如“一套法式小香风”“立领风衣”）──▶ 统一选品引擎 SelectionEngine.select()：
  │           [留痕] 选品 ① Query Planner（需求拆解 + 物理翻译 + 套装互斥 + 红线 must_specs）
  │           [留痕] 选品 ② 双路并联召回（ChromaDB products_v1 Top20 + SQLite FTS5 Top20 + SQL硬过滤 + 自动放宽）
  │           [留痕] 选品 ③ RRF 1:1 融合（k=60）→ Top15 SQL回表 → Rerank Top5（硬规格保送）
  │           [留痕] 选品 ④ 大模型三态终审（exact / substitute 写明差异 / no_match 附站外建议）
  │           ──▶ 输出两层结果卡片（整体方案 + 三态履约清单）
  │
  ├─▶【分支 B：出行 / 活动规划（trip_gear / travel 共用同一张行程图）】
  │     ├─ 01 derive（槽位解析）
  │     │    └─ 缺出发地/目的地/天数/人数/日期/交通/住宿，或 commerce_trigger="confirm" 未确认
  │     │       ──▶ clarify 中断弹开局追问卡（一次问齐，含“是否顺便配穿搭/装备并算入总预算”单选）
  │     │       ──▶ 补齐后并发拉取外部实时事实（天气/AQI/汇率/假日/时差）──▶ [留痕] external_facts
  │     ├─ 02 budget_split（仅 with_gear=True 且有总预算时：滑动条切分行程额度与装备额度；0=只买装备，100=只排行程）
  │     ├─ 03 plan（主模型排逐日行程 → 城际/住宿估算 → 预算/时长硬上限控制）──▶ [留痕] plan_budget_control
  │     ├─ 04–06（仅 with_gear=True 时执行）：
  │     │    ├─ gear（仅透传用户点名购买，不硬塞场景装备）
  │     │    ├─ owned（对话原话 + 长期记忆 + SQLite 历史订单三源核对）──▶ [留痕] owned_audit
  │     │    └─ shop（调统一选品引擎 SelectionEngine.select()，同分支 A 依次落 选品 ①–④ 留痕卡片）
  │     │          + 余额自动升级（upgrade_within_budget）──▶ [留痕] budget_optimize
  │     ├─ 07 verify（确定性硬约束校验：7 条槽位红线 + 白名单 _min/_max 物理校验 → 四态 verdict）──▶ [留痕] verify_audit
  │     │    ├─ repairable ──▶ repair 自动修复 ──▶ [留痕] budget_optimize ──▶ 回 verify
  │     │    ├─ requires_confirm ──▶ repair_confirm 问一次 ──▶ 回 verify
  │     │    └─ needs_input ──▶ verify_clarify 带代价追问 ──▶ 回 verify/budget_split
  │     └─ 08 finalize（输出 01–05 结构化面板 + 折叠 Markdown 原文，全部留痕卡片持久化进 conversations.db）
  │
  └─▶【分支 C：客服（customer_service）/ 通用问答（general）】
        └─ 按 Agent 工具白名单执行（订单隔离查询 + 文本 RAG FAQ / 按需工具 ReAct）
```

## 身份与访问边界（`auth_service/` + `app/api/`）

登录注册不是 Streamlit 页面里的一段 if，而是两个进程、三层边界：

```text
浏览器 ──登录表单──▶ Streamlit(:8501) ──HTTP──▶ 身份服务(:8000)
                        │                         ├─ /v1/auth/*  账号、JWT、refresh、审计
                        │                         └─ /v1/me/*    本项目资料/订单适配
                        ▼
              ActorContext（来自 token，不来自表单）
                        ├─ 页面门禁：数据导入 / Agent 配置仅 admin
                        ├─ 工具注册表：仍按 actor_id 绑定，模型选不了用户
                        └─ 数据：记忆/会话/订单按 user_id 隔离
```

- `auth_service/` 是通用包，不允许 `import app.*` 或 `streamlit`（`auth_service/tests/test_no_project_imports.py` 卡住），可整体复制/安装到别的项目。
- `app/api/me.py` 是项目适配层：账号 id 直接作为业务 `user_id`，首次读资料时补一行 `users`；订单查询强制按当前账号过滤，`/v1/me/orders/{id}` 对别人的订单返回 404。
- Streamlit 侧 `app/auth/guard.py` 负责登录页、token 存储、401 自动续期、切号清缓存；`app/main.py` 在会话初始化之前调用 `ensure_authenticated()`。
- 账号/会话/审计在 `data/accounts.db`，与 `products.db` 分开：`data/init_db.py --force` 重建商品库不会清掉账号。
- access token 2 小时，refresh 7 天并轮换；改密把 `token_version` +1，旧 access 立即失效。
- 测试：`auth_service/tests/` 覆盖注册/登录/续期/改密/限速；`tests/test_api_me.py` 覆盖跨用户读订单、查询参数注入无效。
- refresh token 存在前端可读的 cookie（SameSite=Lax），本机演示可接受；公网部署应改成 HttpOnly 会话或 OIDC。
- 启动：`./run.sh` 同时起 8000 和 8501；只起 Streamlit 会停在登录页。

不是 OIDC：没有 Google/微信/企业 SSO；邮箱验证和找回密码需要 SMTP，当前不做。

## 四个"原生"约束

| 维度 | 原生做法 | 已废弃做法 |
| --- | --- | --- |
| 依赖注入 | `context_schema=TurnContext` + `runtime.context` | 编排器实例属性 + `config["configurable"]` |
| 流式 | `runtime.stream_writer(...)` + `astream(stream_mode="custom", subgraphs=True)` | 自研 `EventQueue` |
| 重试/超时 | `add_node(..., retry_policy=..., timeout=...)` | 自研 `run_policy_node` |
| 节点计时 | `stream_mode="tasks"` 的 `node_started` / `node_succeeded` | 包装器里手写日志 |
| 人机中断 | `interrupt()` + `Command(resume=...)` + checkpointer | 直接调审批对象方法 |

## 顶层路由与多 Agent 分发

`classify` 一次性输出五个正交信号，各管一件事：
- `intents` / `primary_intent`：选 Agent；
- `commerce_trigger`（`explicit` / `confirm` / `none`）+ `trigger_reason`：决定是否触发商品选型以及是否需要开局前置确认；
- `sub_intent`：细分行程形态（如 `plan_trip` / `gear_plan` / `qa`）；
- `retrieval`：建议的检索数据源（纯购物非统计类由子图自动切入 `unified_selection`）；
- `route`：展示与日志字段（已不再驱动图内分叉）。多意图最多保留两个。

### Agent 路由条件边判定顺序（`app/graphs/nodes.py` 的 `_route_target`）

1. **强制指定（`state["forced_agent"]`）**：脚本或评测显式点名某个 Agent 时直接走它（仍受启停开关约束）；
2. **活动潜在缺口前置确认（`commerce_trigger == "confirm"` 且含 `travel`）** → `trip_gear`（进统一行程图，在开局 `clarify` 追问卡里与出发地/人数/日期一起单选确认“需要一起配穿搭/装备并算入预算”还是“不用，只排行程”，点不用则置 `with_gear=False` 自动跳过预算切分与装备段）；
3. **显式装备/购买 + 出行**：`_is_gear_plan`、原话含露营/装备/清单/带什么/徒步/登山、`commerce_trigger == "explicit"` 且含 `travel`、或句式点名购买 + 多天出行 → `trip_gear`；
4. **复合意图（`shopping + travel` 同时就绪）** → `trip_gear`；
5. **纯旅行（`travel` 且 `commerce_trigger == "none"`）** → `travel`（同一张行程图，`with_gear=False`，无装备段）；
6. **其余按主意图**：`shopping` / `customer_service` / `general`，或由 `AGENT_SPECS` 注册的自定义扩展 Agent；
7. **启停安全兜底**：在 `data/agent_config.json` 中被停用的 Agent 不接客，一律回退 `general`。

`travel` 只有一条路：`build_travel_graph()` 只挂一个 `travel_plan` 节点，跑的就是 `build_trip_gear_graph(with_gear=False)`，与 `trip_gear` 共用 `derive → plan → verify → repair → finalize` 和 01–05 面板，差别只有 `with_gear` 一个参数。**没有 `travel_chat`**：所有 travel 请求都进图，缺信息由 `clarify` 追问。

### 关键词与信号层（`app/nlu/signals.py`，仅作展示参考与模型全挂灾备）

以下打分规则**不再用于直通短路**，只服务于：① 界面过程卡片展示命中词参考；② 多轮上下文切换判断；③ 分类小模型与主模型仲裁均失败时的灾备 `_fallback`：

| 层 | 规则 |
|---|---|
| 关键词打分 | 品类/品牌 1.0、购物动作 0.6、泛化词 0.4；地名 0.8、强旅游词 1.0、场景词 0.6、时长 1.0、地名+出行语境 0.4。跨度去重（"跑步鞋"只算一次），否定词（"不要帐篷"）直接扣掉 |
| 购物就绪 | 必须命中**实义品类/品牌**且总分 ≥1.2；只有"价格/多少钱"不算 |
| 旅游就绪 | 总分 ≥1.2，**且不能只靠地名**：地名之外没有强词/场景词/时长时，必须再配上出行语境（去/到/周末）才算 |
| 上下文延续 | 仅在多轮追问中途（带指代词或补充本领域实词且无跨领域新任务）沿用上一轮意图；纯寒暄（你好/谢谢/好的）直接回 `general + none` |
| 分类与仲裁 | 其余正常请求 100% 走 1 次小模型语义分诊 → 置信度 `<0.55` 或 JSON 异常时主模型仲裁 1 次 → 全失败才走关键词灾备兜底（`confidence=0.4`） |

### 彻底取消关键词直通：全量 1 次小模型语义分诊 + 关键词纯灾备

原先的“强证据关键词直通”（购物/旅行/客服凑够词就短路小模型）以及分类卡片里的“关键词得分/定案线 1.2”已彻底移除：词袋加权不懂主谓宾（“我是一个广州人，我要买一套西装”会被地名干扰，“我要去广州参加音乐节，3天”会被旅行直通截胡导致小模型看不到“音乐节”而丢失 `commerce_trigger="confirm"`）。

- **正常请求**：除纯寒暄（“你好/谢谢/好的”）和多轮追问中途的上下文延续外，100% 走 **1 次小模型语义分诊**，一次性输出 `intent / intents / sub_intent / retrieval / commerce_trigger / trigger_reason`（不再往 prompt 喂关键词线索，也不再在正常流式分类路径计算 `keyword_display`）；
- **仲裁与灾备**：置信度 `< 0.55` 或 JSON 格式异常时，触发 **1 次主模型仲裁**；两者均失败时，才由关键词层 `_fallback` 兜底（`confidence=0.4`）；
- **关键词层的新定位**：仅保留给槽位抽取（`slots.py`）、极端断网灾备兜底与离线 NLU 单测，不再参与正常分类判定与界面展示。

`route` 现在**没有图内消费方**：删掉 `travel_chat` 之后，`general` 恒为 ReAct、`travel` 恒为规划图，没有任何节点按 `route` 分叉。它只剩展示与日志价值（分类卡片里的"策略"）。`shopping`、`trip_gear`、`customer_service` 本来就不看它。要恢复按复杂度分叉时，应在子图内部决定，不要再回到"分类层替子图做决定"。

`sub_intent=gear_plan` 的劫持改成显式枚举 + 中文限定词（`nodes._is_gear_plan`），不再用 `"gear" in sub_intent` 的包含判断。

`prepare` 每轮都会把**本轮用户消息**接在检查点带回的历史后面，并把历史里
"带 `tool_calls` 却没有 `reasoning_content`"的 assistant 消息连同它的 tool 结果一起丢掉——
thinking 模型会拒收这种消息（400），而检查点会让它每轮重现。

`general`（原 `react` 节点）绑到工具时会注入一条系统消息（`TOOL_USE_RULES`）：只查确实不知道的实时事实、查不到就说查不到、不拿工具结果拼行程；没有工具时不注入。

## NLU 层（`app/nlu`）

一句话只解析一次，三处共用，这是"同一句话在两条链路抽出两个值"的根治点。

| 文件 | 职责 |
|---|---|
| `nlu/numerals.py` | 中文数字按位值组合还原（三千五=3500、一万五=15000、十二万=120000），金额连单位切分 |
| `nlu/lexicon.py` | **唯一**一份词表：品类、品牌、旅游词、场景词、地名、客服词、检索需求词、否定词 |
| `nlu/purchase.py` | 开放集点名购买抽取：按句式抽“黑色毛衣 / 中山装 / 燕尾服”等词表外目标，并在抽地名前遮盖服饰名防误切（如“中山装”不拆出“中山”） |
| `nlu/slots.py` | 出发地、目的地、天数、人数、总预算、每晚住宿预算、日期、住宿、交通、同行儿童 |
| `nlu/signals.py` | 意图加权打分 + 开放集出行结构识别 + route 判定 + 兼容旧调用点的谓词 |

三条硬约定：

1. **`SharedConstraints` 与 `TripFacts` 都从 `slots.extract_slots` 取值**，不再各写正则。
2. **`people=None` 表示"用户没说"**，计算按 `effective_people`（=1）处理，展示写"未指定（按 1 人计）"，不能伪装成用户说了 1 人。
3. **预算先剔除装备预算和商品单价**，再按"总预算 > 上限 > 下限 > 唯一金额"取；"装备预算1000，总预算3000"取 3000，"预算3000，手机5000元"取 3000。

日期解析需要"今天"时由调用方注入（`extract_slots(text, today=...)`），保证评测可复现。

入口有一份**人工标注的语料回归**：`data/evaluation/nlu_corpus.jsonl` + `tests/test_nlu_corpus.py`。每行一句话加期望槽位，覆盖否定、子景点、A 到 B、人均/区间预算、农历节日、月份、当天来回等说法。改解析前先看这份语料；遇到没覆盖的说法，加一行，而不是改一条逻辑。

### 出发地和目的地分两个槽位

同一句"我在广东，我要去上海玩三天"里有两个地名，方向必须分清：

- `parse_origin` 抽"我在 X / 我们住在 X / 从 X 出发"；`parse_destination` 先扫强动词（去/到/回/飞/前往），命中直接返回。
- **"在"是弱动词，排在强动词之后**。"我/我们/本人/咱/俺"（以及"住"）后面紧跟的"在"是"人在哪儿"，不当目的地——否则"我在广东"会先于"去上海"胜出，整趟行程方向反了。
- 地名里不会出现"我 / 的 / 了 / 在 / 找 / 去"，候选里带这几个字的是半截句子，`_valid_destination` 直接拒。
- 两个槽位各自进约束清单（`出发地：广东` / `目的地：上海`），出发地也进规划提示词；`_merge_facts` 会合并它，追问轮里不会丢。
- "在 X 出发去 Y"同样算出发地；**省份不是城市**（`lexicon.PROVINCES`）：广东/浙江这类拿不到天气和路线，`derive` 会反问具体城市，不拿省名去猜一个坐标。
- 地名表兜底（没有动词可用时）取**文字里最先出现**的那个地名。以前按"名字长优先"迭代、命中即返回，命中顺序取决于词表顺序：追问卡多选拼出的 `目的地：成都、杭州` 会返回杭州，第一站变成用户没排在第一个的城市。多城顺序就是行程顺序，只能按出现顺序来。
- "酒店一晚不超 400"是**每晚住宿预算**（`lodging_budget`），和整趟预算分开记；"一晚"也不当时长算，否则一周行程会被读成两天。

### 槽位补全（可选，默认关闭）

规则抓不到的写法（"去石塘待几天"）由 `app/services/slot_assist.py` 兜一次：
`derive` 与 `extract_requirements` 在**缺必填槽位时**才调用，超时 4.5s。

- 开关：`SMARTLIFE_SLOT_ASSIST=1`。默认关，因为"猜错目的地"比"多问一句"代价大。
- 只填空缺，不覆盖规则结果；结果来源标 `模型补全`，约束清单里看得见。
- 防幻觉：目的地必须能在原话里找到；天数 1~60、人数 1~100、预算 >0 才收，
  过期的出发日期直接丢。

## 行程子系统（`app/graphs/subgraphs/trip_gear.py`）

### 链路

`build_trip_gear_graph(with_gear=True/False)` 两种组装：`trip_gear` 是全量，`travel` 跳过 `gear` / `owned` / `shop` 三段。`verify` 收到 `with_gear=False` 时不判装备类约束（标 `unverified`），`render` 不输出装备分区。

```text
derive → budget_split → plan → gear → owned → shop → verify ─┬→ repair（自动修复）→ verify
   └→ clarify（缺目的地/天数/人数/日期）                      ├→ repair_confirm（要用户点头的改法，≤1 轮）→ verify
                                                              ├→ verify_clarify（带代价的提问，≤2 轮）→ verify
                                                              └→ finalize（不可行：替代方案 + 放弃清单）
```

`budget_split` 是**规划之前**的一步：有预算的 trip_gear 会停下来问一次"行程和装备各拿多少"，用一个 0–100、步进 10 的**滑动条**（行程占比）。两端不是"比例很小"而是"不要另一边"：`100` 表示不要装备，`state["with_gear"]` 置假、装备段整段跳过，输出等价 travel；`0` 表示不要行程，不进 plan，只做装备推导与选品，面板不出逐日行程。中间值写进 `facts.trip_cap` / `facts.gear_cap` 与约束清单，plan 按行程额度排、shop 按装备额度买。不再用"总预算 − 行程实际花费 = 装备预算"这条旧口径——它把行程省下的钱自动变成更贵的装备，用户没有选择权。用户已经明说"装备预算 1000"时不问；`travel`（没有装备段）整笔预算就是行程预算，也不问。

滑块**只回一个整数**（行程占比），所以界面上必须同时给出另一端：问题 payload 带 `budget` 与 `estimate`（大交通+住宿估算），`clarify_questions.min_trip_pct_for_estimate()` 按估算向上取整到步进 `10%` 作为滑块下限 `min`（前端无法滑到估算值以下，后端 `budget_split` 同样钳位兜底；估算已占满预算时直接锁定 100% 跳过滑块）。`app/main.py` 用 `split.shares()` 在滑块两侧实时显示“行程 X% · ¥A”与“商品（装备）Y% · ¥B”。两端不再露出原生刻度/拇指数字（CSS 隐藏 `stSliderTickBar` / `stSliderThumbValue`）。`verify` 后不再弹出“少玩一天 / 砍掉最贵的一项”预算硬砍卡片：只要刚性底盘没超，`_enforce_trip_budget_cap`（含单条收费降免费）与 `shop` 剩余额度收口保证不爆表；刚性底盘本身超预算则直接判 `infeasible` 如实披露。05 面板与正文不再展示“违反代价”明细，只留人话冲突与可执行替代方案。

补答不完整时（比如只答了人数、日期那句没解析出来）不会直接收尾：`after_clarify` 把还缺的项
再问一轮，**只问缺的那几项**，而且**不设轮数上限**——用户在答就一直问，直到补齐。
两个出口按"用户有没有在答"区分：答了但没解析出来 → `ask_continue=True` 继续问；
根本空回答（关掉卡片）→ 收尾，不拿同一张卡反复拦人。
以前这里直接 `end`，界面上只剩一句"还需要补充：出发日期"，没有卡片可点，这一轮就卡死了。

两个 `clarify` 分工不同，**不要合并**：`derive` 后那个补"能不能开始规划"的槽位；`verify` 后那个补"方案到底行不行"的判断依据，只有算过一遍方案才知道该问什么。

`repair_confirm` 不是 `repair` 的重复：`repair` 只能动装备（降档/省略），而 `change_lodging`（露营改住民宿）会推翻用户明说的条件，`apply_action` 遇到 `requires_confirm` 默认抛 `PermissionError`。`verify` 把这类动作放进 `confirm_options`，节点用 `interrupt()` 问一次，用户回「调整」才 `force=True` 执行，回「不用」就原样进 `finalize`；`confirm_rounds` 上限 1，问第二遍是纠缠。自动修复永远排在它前面——能自己做完的事不该先问人。

### 缺就问，不默认：目的地、天数、人数、日期、出发地、交通、住宿

"能不能开始规划"的条件——目的地、天数、人数、出发日期、**出发地、交通方式、住宿**——
缺一样就停，用追问卡片问，不拿默认值替用户决定：

- **出发地**：没有它就估不出大交通（机票/高铁段数），也说不清第一天从哪出发。
  以前缺出发地就"城际交通未估算"，面板上那个"预算还剩多少"是假的。
- **交通方式**：飞机、高铁、自驾、大巴、轮渡的估算差一个量级；不问就只能留空。
  票价仍是**披露的估算单价**（机票 ¥800/段、高铁 ¥120/段），不是报价；
  大巴/轮渡没有公开单价就不估，由模型在逐日条目里给。用户明确说"还没定/自己安排"
  时记 `undecided`：不再阻塞、不估算，面板写"未定"；后面改口说具体方式仍能覆盖。
- **住宿只问每晚预算，不问类型**：默认就是酒店、两人一间。以前没说就按
  "经济型 300/晚"算——那是用户没同意过的假设，会直接改变"预算够不够"的结论。
  现在问一次，选项值仍写成一句能解析的话（`住宿：酒店，每晚400元`），
  自己填「450」也认（`_LODGING_BUDGET_LABEL`）。民宿/露营不进这一题：
  **露营只在原话里出现"露营"时才生效**（`parse_lodging` 里露营词先于酒店词）。
  没答出来就**不估算**，`estimate_notes` 里写"住宿未计入总预算"，让缺口可见，
  不去编一个数。
- 露营没有"每晚房价"这一说：`_merge_facts` 会把 `lodging_budget` 清掉，
  也丢掉答案里那半句酒店报价，避免清单里同时出现"住宿：露营"和"每晚 ≤400"。
- **票价与住宿优先用模型自己估的**：规划提示词要求模型把大交通写成当天条目
  （"高铁 上海→杭州（2 人）¥480"），住宿不写成条目。`apply_estimates(trust_items=True)`
  只补空的：模型写了交通条目就不再叠一层总额估算（否则同一笔钱算两遍），
  模型给了 `lodging_cost` 就按它的。兜底行程（模型没回来）仍按披露单价估。

- 追问补答整轮没被读懂时（`remaining` 与上一轮的 `gaps` 完全相同），正文要明说
  "刚才那条回答没读出：住宿"，而不是把同一张卡默默再摆一遍——否则用户会以为点了没生效。
- `_blocking_gaps(facts)` 是唯一口径，`derive` 和 `clarify` 都调它，别各写一份。
  顺序即卡片的阅读顺序：出发地 → 目的地/具体城市 → 天数 → 人数 → 出发日期 → 交通 → 住宿；当分类器判出 `commerce_trigger="confirm"`（如音乐节/演唱会等潜在缺口活动）且尚未确认时，`_blocking_gaps_for` 会在同一张开局追问卡末尾追加一道单选「穿搭/装备需求」（需要一起配并算入总预算 / 不用，只排行程），确认后即时设置 `with_gear` 并统一进入预算分配与规划。
- 用户说了日期 → 约束清单写 `出发日期：2026-11-14`，来源"用户原话"。
- **不能只写进 `facts` 不写进清单**。早先就是这样，于是用户明明说了日期，清单里也看不见；而校验器又拿不到日期，逐件刷"没有出发日期"。
- **没有日期时不判采购时效**：拿"估计的今天"逐件算到货，会把每件待购都判成赶不上，结论直接 `infeasible`，还会把真正的冲突挤出 05 面板。日期落地（或用户改期）后再判。
- 用户点"自己填"或干脆不答时，`ensure_start_date` / `ensure_people` 仍会写"未指定（按今天计 / 按 1 人计）"，来源"默认规则"、软约束；面板末尾那句"默认值：…"只在这种情况下出现。
- `ensure_start_date` 是**重写**不是追加：追问里补的日期要替换掉占位那条，否则同一个 key 会并存两条。`_merge_facts` 也必须合并 `start_date`，不然用户补答的日期会被静默丢掉。

01–05 面板只做展示：约束的 `hard`/`status` 仍参与判定（verify 判 critical、tradeoff 算权重），只是不再各占一列。

状态字段：`facts`、`constraints`、`itinerary`、`gear`、`owned`、`products`、`issues`、`revision`、`repair_options`、`confirm_options`、`confirm_rounds`、`verdict`、`clarify_rounds`。

### 多城市：城市落到天，不是落到"目的地"

用户说"广州、深圳、珠海各玩两天"时，行程不是"广东 6 天"，而是每天有城市：

- `slots.parse_cities` 按出现顺序抽城市（排除出发地）；**省份不算城市**，`广东` + 多个城市时不再反问，只有省份没有城市才问。
- 出发地有两种写法：`从上海出发` 和裸的 `上海出发`。后者没有介词，只认地名表里的词——否则`后天出发`会被当成出发地。起点一旦漏抽，它就会以「行程城市」的身份混进来（`上海 → 汕头`），前半程排成出发地景点。
- 省份 + 「很多城市/你定」：用户点名的城市**保留**，缺的用 `PROVINCE_CITIES` 补，按天数封顶（7 天 3 城）；以前是整体替换，一句「要有汕头」会被默认城市挤掉。
- "各玩 N 天"是每城天数，整趟 = N × 城市数（来源标"规则推导"）。
- `itinerary.assign_cities` 按顺序均分、余数给前面（7 天 3 城 = 3/2/2），写进 `DayPlan.city`；**模型写了别的城市也不采信**（`_from_plan_output` 用分配表覆盖），否则面板标题写广东、行程却在上海。
- 天气按"城市 × 天"取：每个城市查整段窗口，再按分法挑当天的行，清单写成 `天气（第3天 11-11 深圳）`。
- 渲染标题带城市（`### 第 3 天（深圳）`）；兜底行程的条目文字也换成当天城市，不再全是首城。

### 用户指定的固定活动

活动证据只有**场所**（剧院、博物馆、公园），拿不到"某天演什么"——Ticketmaster 要 Key 且无中国业务，
秀动/大麦要签名或反爬，场馆官网是前端渲染。所以场次级信息不查，改由用户提供。

两条输入，走两条不同的路：

| 输入 | 落到哪 | 效果 |
|---|---|---|
| "已订好第 2 天 19:30 的陶艺工作坊，200 元" | `TripFacts.fixed_events`（`status="booked"`） | 钉进那天，其它安排让路，票价进预算 |
| "有一天去找一个我在浦东的朋友" | `TripFacts.fixed_events`（`status="appointment"`，地点=浦东） | 占半天排进某一天；没说哪天就排中间那天 |
| "想参与一点活动" | `TripFacts.wants_activity=True`（软约束） | 只影响行程取向，**不产生任何日程** |

`apply_fixed_events` 的三条硬规则：

- **只钉 `booked` 和 `appointment`**。`planned` 只是"想去"，排不下就算了，不能挤掉别的安排。
- **`booked` 没说是第几天就不钉**（`day=0`）。猜一天等于替用户决定哪天去；`appointment` 相反——它是"这趟得留出半天"，没说哪天就排中间那天（第一天赶路、最后一天返程）。
- **让路的是可调整条目**。当天超时就从末尾删非固定条目；那天原本排了返程而 `booked` 活动在它之后，删的是返程——已订活动是用户已经买票的外部约束，删它等于替用户退票。`appointment` 不删返程，只清掉和它撞时段的安排（否则同一天 14:00 会排两件事）。

抽取上的坑：`slots.parse_fixed_events` 必须两道闸同时成立才认——已订语气（已订/买票/预约/报名）
**且**名字里有活动类型词（音乐会/工作坊/展览……）。只留一道闸会出事："想去上海玩两天"会被
抽成一个叫"上海玩两天"的活动，"想参加一点活动"会被抽成一个叫"一点活动"的日程。
语气词还要按长度降序匹配，"已订好陶艺工作坊"不能被"已订"抢走而剩下"好陶艺工作坊"。

约见走另一个抽取器 `parse_visits`：约见动词（找/见/看/探望/拜访）+ 人（朋友/同学/亲戚…）同时成立才认，
地点从"在 X 的"里取。它**不需要**活动类型词，因为"找朋友"本身就是事由；也不需要已订语气，
因为用户说"有一天去找朋友"是在提要求，不是在描述已买票。两个抽取器的结果合并进 `Slots.fixed_events`，
靠 `status` 区分硬度。

### 追问卡片：一次问多个，选项可点，该多选的题能多选

`interrupt` 的 payload 里除了 `missing` / `question`，还带 `questions`：

```
{"key": "days", "title": "在目的地停留几天？", "answer_prefix": "天数",
 "options": [{"label": "3 天", "value": "3 天"}, ...], "allow_custom": true,
 "multi": false, "hint": ""}
```

- 生成器是 `app/services/clarify_questions.py`：缺失项在前，人数/预算/出发日期这类"顺手能量化"的在后；校验后追问（温标、预算口径）也有预置选项。
- 前端把每题渲染成药丸选项 + 一个"D · 自己填"，多题一次提交；点完拼成 `目的地：杭州；天数：3 天；人数：2 人` 回给图，不用再过一遍自由文本理解。
- 追问补上的目的地/人数要**重写**清单里那条旧值（`ensure_destination` / `ensure_people`），否则事实改了、清单还写着"未指定"。

**每道题的选项值都是"能直接被槽位解析的一句话"**，所以点完不用再过一遍自然语言理解：

| 题 | 选项 | 拼回来的话 | 解析成 |
|---|---|---|---|
| 出发地 | 上海/北京/广州/深圳/成都/杭州 + 自己填 | `出发地：上海` | `origin=上海` |
| 交通 | 坐飞机 / 坐高铁·火车 / 自驾 / 坐大巴·长途汽车 / 坐轮渡·邮轮 / 先不估算（自己安排） | `交通：坐大巴` 或 `交通：先不估算，自己安排` | `transport=bus`；「先不估算」→ `transport=undecided` |
| 住宿 | 经济型 ¥300 / 舒适型 ¥500 / 高档 ¥800（按间·晚，默认酒店） | `住宿：酒店，每晚400元`；自己填「450」也行 | `lodging=hotel`、`lodging_budget=400` |

**点的是标签，回给图的是值**：两者不一定相同（「经济型 ¥300/晚」→「酒店，每晚300元」），
所以界面必须过一遍 `clarify_questions.option_values(question)` 再拼句子。
直接把标签拼回去，槽位解析不出来，同一张卡会一轮一轮问同一件事——这条踩过，
`tests/test_clarify_questions.py` 里每道题的每个选项都走"标签 → 值 → 拼句 → 重新派生"
验一遍。自己填也认口语："住宿：300" 直接读成"酒店、每晚 300"。

**`multi` 是逐题的，不是全局开关**：只有答案是集合的题才多选。

- 目前只有一个：`cities`（"广东去哪几个城市？"）。一天一个城市，串几个城市是行程的形状；
  单选只能拿到一个城市，"广东玩一周"会退化成单城。
- 天数、人数、预算、出发日期、预算比例一律单选：这些题多选本身就是自相矛盾的答案，
  界面连多选控件都不给（`st.radio` 与 `st.pills` 是互斥分支，不会两个都出现）。
- 多选的答案在进图之前塌成一个值（`广州、深圳、珠海`），由 `clarify_questions.value_text`
  拼、`slots.parse_cities` 解——下游（`derive_constraints` / 约束清单 / `assign_cities`）不需要
  知道它来自多选。多选的"自己填"输入框是叠加不是替换：选了广州再填佛山，两个都在。

### 校验结论

| 状态 | 含义 | 出路 |
|---|---|---|
| `feasible` | 硬约束全满足 | 直接输出 |
| `repairable` | 有动作能消除全部 critical 且省得够 | 自动修复（`auto_applicable` 决定要不要先问） |
| `needs_input` | 改不动，但缺的是信息 | 发起一次有价值的提问 |
| `infeasible` | 改不动也问不出来 | 输出替代方案与放弃清单 |

判定顺序（`verdict.py`）：事实型严重问题（温标不够、无货、天数不符）直接 `infeasible`，不被无关的信息缺口冲淡；只剩预算缺口且省不回来时判 `needs_input`，把取舍交还用户。

`verify` 还单独核对**行程分配额度**：总预算没超、但行程这一端超过 `trip_cap` 时记一条 minor “行程超出分配额度”，04 面板也写“分配 90% / 已用 150%”。结论不能只埋在 05 里：`plan_panels_html` 顶部按 `verdict.state` 放“当前条件不可行 / 需要你确认 / 可以按代价调整”的横幅，`render` 正文第一行也写同一句。

`verify_clarify` 里用户改了预算时，不能只改 `facts.budget`：旧分成和按旧额度排的行程都失效。节点把 `trip_cap` / `gear_cap` 清空、删掉旧的 `budget_split` 约束，`after_verify_clarify` 回到 `budget_split` 重新问比例并重排；只改数字不重排，面板会写“预算 6000”、行程还是按 4500 排的。

### 代价

`cost(λ)=Σ w_i·δ_i`，`w_i = 硬度（hard 1.0 / soft 0.6）× 来源置信度（用户 1.0 / 工具 0.9 / 规则 0.8 / 推断 0.5）`。

判定用归一化幅度 `capped∈[0,1]`，排序用未归一化 `raw`——全用归一化会让"超支 2 倍"和"3 倍"同价，修复提前停住。τ 只决定"能否不经确认就动手"，**不参与可行性判定**。

### 修复动作（`repair.py`）

| 动作 | 作用对象 | 需用户确认 |
|---|---|---|
| `downgrade` 降档 | 商品 | 否 |
| `skip` 省略 | 可选装备 | 否 |
| `change_lodging` 换住宿 | 住宿 + 露营三大件 | **是** |
| `soften_activity` 砍收费项目 | 行程条目 | 否 |

`change_lodging` 只在"省下的装备钱 > 住宿差价"时提出；`apply_action` 遇到需确认动作抛 `PermissionError`，不会被自动执行。住宿费单列 `DayPlan.lodging_cost`，不摊进条目——否则算不出"换住宿贵了多少"。

### 到店自提与“赶不上”

采购判定原来只有“线上到货”一条路：明天出发、到货 3 天，即使行程第 2 天就安排了“商场逛街”，也判 `到货赶不上` 并进 `infeasible`。现在 `purchase.shopping_days(itinerary)` 识别行程里的商场/到店/购物活动，线上赶不上但有自提窗口时判 `STATUS_SELF_PICKUP`，`verify` 生成一条 **minor** 提示“可到店自提（假设同城/有货）”，不再当 critical。05 用一条“可到店自提（不判不可行）”的提示交代；Markdown 单独有“## 到店自提”一节。

边界不变：没货还是 `out_of_stock`；没有自提窗口还是 `late`；自提不建模门店位置，文案必须写“假设同城/有货”；如果商品在自提日之前就要用，提示里要写“更早要用需提前买”。

### 规格匹配（`spec_match.py`）

三态 `ok` / `insufficient` / `unknown`。`unknown` 既不默认放行也不默认拦下，标 `blocking_risk` 交给追问。规格来自商品库 `products.specs`（JSON 字符串需解析）、用户自述、商品描述兜底（仅限真有规格语义的品类）。

### 预算利用（`budget.py` + `spend.py`）

预算不是上限而是计划：用户报 5000 说的是"我打算花这么多"。所以选完商品后如果有余额，
在同品类里**换更贵且更好的款**，直到钱用得差不多。

四条边界：只用库里的商品；不超预算；不降级保障（规格要求仍须满足，规格未知的候选跳过）；
不碰用户明说的条件（不换住宿、不改行程）。

实现上有两个坑：候选必须按**装备名**（"帐篷"）检索，用商品名只会命中它自己；先收集候选
再按差价从大到小落地，按装备顺序一路换会因顺序依赖把钱剩下来。差价按**数量**算
（睡袋 ×2 就是单价差的 2 倍）。钱真的花不掉时说"库里没有更贵的可用款"，不凑数。

### 机票/住宿估算（`estimates.py`）

`total_cost` 以前只加"条目 + 住宿"，住宿在用户没指定时还是 0；机票/高铁没有字段，模型只能把"机票单独计入城际交通"写进文字。于是 5000 元的方案只算了地面花费，"剩余 1176"是假的。

现在 `estimates.py` 用一组**会展示给用户的固定单价**补两块：机票 ¥800/人/段（往返 2 段）、城际高铁 ¥120/人/段、住宿 ¥300/间/晚（两人一间，露营 ¥50/人/晚）。`apply_estimates` 在 `plan` 之后写进 `Itinerary.intercity_cost` 与每天的 `lodging_cost`，住宿只算 `days - 1` 晚（最后一天返程不收费）。`total_cost` 把城际加进去，所以 verify、04 面板、预算快照用的是同一口径；`Itinerary.estimate_notes` 原样贴到面板和 Markdown，标明"估算"。

04 面板把“分配比例”和“使用比例”分开：`行程 ¥6735（额度 ¥4500 · 分配 90% · 已用 150%）`。超支时文字不能再写“已花 100%”——进度条可以截在 100%，但 `已用` 必须显示真实的 144%；否则用户看到“超支 2188”和“已花 100%”会以为没超。

规划提示词额外给"城际估算 / 住宿估算 / 地面可花上限"三行，模型按**地面可花上限**排每日花费，而不是拿整笔行程额度去排——机票和住宿已经先扣掉了。没给出发地/目的地、或交通方式没指定时不猜，返回 0 并写"未估算"。

### 行程预算/时长硬上限、`all_in` 装备收口与纯旅行精简提示词

仅靠提示词软约束时，模型仍可能排出超 `trip_cap` 的行程或单日超 840 分钟的长途返程日，且 `shop` 按原 `gear_cap` 消费会导致总预算爆表：

- **行程预算与时长硬上限**：`plan` 补齐估算后执行 `_enforce_trip_budget_cap`（按活动花费从高到低裁减，但保留每日至少一项）与 `_enforce_day_time_cap`（控制单日耗时上限，避免返程航班日误判不可行）；
- **`all_in` 口径装备收口**：`shop` 在总预算含装备（`all_in`）时，可用装备额度取 `min(gear_cap, budget - itinerary.total_cost)`，防止行程与装备各自按原上限花钱叠加爆表；
- **纯旅行精简提示词与超时预算**：`with_gear=False`（`travel` 路径）不往规划提示词塞商品目录摘要和装备建议要求，减轻 token 与耗时；主模型与 `plan` 节点同时放宽超时预算，避免慢思考模型尚未返回就被误降级到兜底行程；
- **SQL 白名单补全**：`retrieval/sql_safety.py` 放行 `products.specs` 与 `products.lead_time_days`，避免 NL2SQL 查询规格或到货天数被权限拦截。

### 全新旅行核心引擎与双 Agent 协同（`app/travel_planner/`）

为解决“纯旅行偏弱、本地写死攻略/活动/30 城死表无法泛化、开局强制预算滑块反人性”问题，已彻底删除 `data/guides/`、`data/activities/`、`app/activity_notes.py` 与 `search_destinations` 静态表，并在 `app/travel_planner/` 落地 6 个模块化组件：

- **`locator.py`（0-Key 全球定位与通勤）**：并发调 Photon(OSM) 拿真实经纬度（带城市偏置与国家码校验，仅滤跨国/离谱飘移，不误杀远郊景区），通勤优先 0-Key OSRM 路网耗时、超时自动回退 Haversine 估算。
- **`scheduler.py`（一次成型确定性排程）**：1 次 LLM 输出带 `time_slot`/`indoor`/`duration_min` 的地点卡（不回喂经纬度）→ 去重划分 → 按**真实时间容量**装箱分天（整日大景区独占一天，Citywalk 自动聚多点）→ 降水概率自动对齐室内高占比天 → 带早/午/晚时段锁的**最小总通勤耗时**排序 → 顺次铺出严格零重叠时间轴。
- **`explorer.py`（探索模式）**：未指定目的地但带探索意愿或偏好/预算时，跳过死板城市填空卡，由 LLM 结合全球常识推荐 3 个候选城市（支持 `excluded_cities` 换一批）并并发补齐 0-Key 实时天气。
- **`editor.py`（局部 Diff 修订）**：已有行程时识别“第 N 天改轻松 / 删掉某项 / 替换地点 / 两天对调”，只重排目标天，锁定其余天与已选商品，并落 `local_edit` 留痕卡片。
- **`commerce_bridge.py` & `concessions.py` & `arbiter.py`（消费档次锚定 + 双 Agent 协商）**：默认取消开局强制 `budget_split` 滑块（用户原话明说 `gear_budget` 仍遵守）；按住宿预算与人均日预算自动锚定商品消费档次与口碑底线（`economy`/`comfort`/`premium`）；常规无冲突 0 轮一次过，真超预算时由 `arbiter` 合并 Travel（免费替代/酒店降档/机票改高铁/露营改民宿）与 Commerce（省略/同规格降档/到店自提）让步池按统一代价 `cost(λ)` 交替裁决（0 次额外 LLM），推翻原话条件走 `interrupt()` 确认并联动同步装备清单，落 `agent_negotiation` 留痕卡片。
- **前端 0-Key 开源地图**：`frontend/src/components/chat/RouteMap.tsx` 与 `PlanSheet.tsx` 直接渲染 Leaflet + OSM 每日路线图（离线降级提示）、`[室内]/[室外]` 标签与站间真实通勤耗时。

## 统一选品引擎与混合检索架构（`app/selection/`）

纯购物（`shopping` 子图，除订单/均价/最贵最便宜等统计聚合继续走 NL2SQL 外）与出行装备/穿搭选型（`trip_gear` 的 `shop` 节点）现已合并为**同一套统一选品引擎** `SelectionEngine`。

### 三层数据源分工

| 需求类型 | 数据源与技术 | 职责边界 |
|---|---|---|
| 开放域选品 / 穿搭 / 出行装备 | **混合检索**（ChromaDB `products_v1` 语义向量 + SQLite FTS5 2-gram 字面 + SQL 硬过滤与回表） | 接住“法式小香风 / 立领风衣 / 演唱会装备”等开放词，同时严格保证有货、非童装、预算与物理规格 |
| 订单查询 / 价格统计 / 聚合排序 | **SQLite + NL2SQL**（`order_repository` / `nl2sql.py`） | 精确事务与结构化聚合，强制按 `actor_id` 隔离 |
| 旅游攻略 / 售后政策 / FAQ | **文本 RAG**（ChromaDB 文本集合 + Rerank） | 非结构化长文本检索 |

### 动静分离与 5 步选品漏斗

**核心原则**：商品入库侧 **0 LLM Token**（1 件商品 = 1 条客观物理向量，绝不离线逐条调 LLM 写画像，也不维护人工流行标签）；把开放域风格/套装理解全部放在**查询侧 1 次小模型调用**（成本与商品库规模解耦）。

```text
用户原话 + 场景上下文（行程活动/境外/天气/已有物品/剩余预算）
  │
  ▼ ① Query Planner（app/selection/planner.py，1 次小模型 LLM）
      输出两层结构：styling_plan_summary（不受库存局限的整体方案）+ ItemNeed[]（7 字段固定 Schema）
      · 抽象概念 → 客观物理特征翻译（如“法式小香风”→ 粗花呢、圆领、短外套、珍珠扣 + 高腰半身裙）
      · 套装互斥方案（同 group_id 拆 onepiece 连衣裙 vs combo 外套+半身裙）
      · 硬过滤抽取（audience 人群门禁、in_stock、max_price、must_specs）
  │
  ▼ ② 双路并联召回（app/selection/retriever.py，毫秒级）
      ├─ 向量路：1 次 batch Embedding API → ChromaDB products_v1 Top 20（metadata 过滤库存/童装/价格）
      └─ 字面路：SQLite FTS5 2-gram Top 20（JOIN products 过滤库存/童装/价格；全词不足 5 条自动拆词补捞）
      （精确路有效候选 < 5 条时，自动触发 1 次 relaxed_queries 放宽补捞）
  │
  ▼ ③ RRF 1:1 等权融合去重 + SQL 回表（→ Top 15）
      RRF(d) = 1/(60 + rank_vec) + 1/(60 + rank_fts) + (0.005 if exact else 0)
      按去重后的 Top 15 product_id 回 SQLite products 主表取最新权威价格、库存、到货天数与 specs JSON
  │
  ▼ ④ Cross-Encoder Rerank 精排（复用 app/retrieval/reranker.py → Top 5）
      未加载模型时降级为 RRF×10 + 关键词命中率×0.35 + 向量相似度×0.25；
      带数值硬规格（温标/防水/容量）的户外项优先保送达标候选进 Top 5
  │
  ▼ ⑤ 大模型三态终审（app/selection/judge.py，1 次打包 LLM）
      每项强制判三态：
      · exact（精准命中）
      · substitute（近似/组合替代，必填 difference_note 明说客观差异）
      · no_match（本店暂无同款，selected_product=None，必填 external_advice 站外选购建议，绝不硬凑）
```

### 行程侧 100% 交由 Query Planner 与通用物理红线校验
- 规划提示词（`trip_gear/service.py`）不再塞全量静态 `catalog_digest()`；
- `trip_gear/gear.py` 已移除所有手写场景硬塞规则（露营三大件/水上/正式场合/徒步/乘机/AQI/儿童），仅保留用户点名购买透传；**所有场景装备与穿搭 100% 交由 `SelectionEngine` 的 Query Planner 自主拆解**；
- **槽位推导硬红线 + 通用 `_min / _max` 物理红线校验**：商品库 `specs` JSON 只存商品真实客观参数；硬红线不绑定生活场景，而是由两层组成：
  1. **槽位/工具确定性推导**（不靠大模型记性）：`budget`（总预算）、`stock`（实时库存）、`start_date`（交期/自提）、`days`（天数与时间冲突）、`with_kids`（童装门禁）、`min_temp_c`/`people`（低温睡袋温标/防潮垫热阻/帐篷人数）、`transport == "flight"`（民航随身充电宝 `wh ≤ 100`、登机箱 `cabin_size_inch ≤ 20`）；
  2. **Query Planner 白名单动态补充**：大模型结合上下文按需声明 `must_specs`（`_min`/`_max`），普通场景留空 `{}`；下游 `retriever._passes_hard_specs` 与 `spec_match.requirements_from_gear` 用同一套通用比大小引擎做召回保护与三态硬校验（`ok` / `insufficient` / `unknown`）；
- 旧的 `trip_gear/shopping.py` + `select.py` + `select_by_model.py` 仅在离线单测注入 fake `product_search` 或显式关闭 `SMARTLIFE_UNIFIED_SELECTION=0` 时作为兼容回落。

### 已有装备与清单口径

清单回答的是"这次推荐你买什么"，不是"你还缺什么"；所以口径只有两条：

- **只列商品库里真有的**：派生出来的需求如果检索不到商品（或全部无货），
  在 `shop` 阶段就直接从清单里移除——不占行、不报数、不留"未匹配"字样。
  想知道"缺了什么"去看 `verify` 的问题列表，那是校验的事，不是清单的事。
- **用户说了就记**：`apply_owned` 只做词形包含匹配（"西装外套"含"西装"），
  **不维护"西装外套→正装"这类别名表**——商品一多就维护不动，而且它只解决
  被枚举到的那几个词。匹配不上的已有物品也照样进"已有"列，用户说了却不显示
  等于没听见。

清单里也不再有"自备"分区：身份证/手机这类底座既不是商品、也不是用户声明的
已有物品，老版本把它们写死在 `BASE_ITEMS` 里每次必加，现在整块删掉。

### 开放集点名购买与取消温度/天数硬塞衣物

- **开放集点名购买**：除了“女生想买一套衣服”映射到 `女装` 外，新增 `app/nlu/purchase.py` 按句式抽开放集点名目标（如“黑色毛衣 / 牛仔裙 / 中山装 / 燕尾服”），抽地名前先遮盖这类服饰名防误切（“中山装”不再拆出“中山”）；`GearShopper.fill` 对未入库点名件不再静默丢弃，保留进清单并标 `商品库暂未匹配`。
- **取消温度/天数硬塞衣物**：`gear.py` 删除了 `≤10℃` 必加羽绒服、`≥40%` 降水必加登山鞋、`≥3天` 必加 `T恤×(N-1)` 等硬塞规则，仅保留用户点名、露营/安全/合规与明确专项活动（水上/正式场合/徒步）；穿衣与搭配交还规划模型按 `catalog_digest` 自由建议并写明具体触发依据。
- **跨追问保留**：`constraints.parse_purchase_items` 抽成 `TripFacts.purchase_items` + `点名购买：…` 约束，`derive` 与 `_merge_facts` 跨追问轮合并，避免被“预算分配：90”吃掉；`GearShopper.fill` 预算省略循环不砍 `user_requested`，额度真装不下时留在清单里标"预算不足，用户点名需保留"，由 verify 披露。
- 点名的“一套衣服”如果只选到半裙/上衣、连衣裙被额度省略，`verify` 会补一条 minor “装备：女装 未选到连衣裙”，03 脚注写“想保留连衣裙/泳衣：把装备占比调高（如 20%），或去掉雨伞/防晒”。不替用户硬选，但必须把取舍说出来。

### 选品的人群过滤

`T恤` 这类通用词会同时命中童装；按价格打分时儿童T恤更便宜，成人行程会推儿童款。`shopping._candidates` 在 `facts.with_kids == False` 时过滤 `category/subcategory` 含"童"或名字含"儿童/童装"的候选；`with_kids` 为真才放开。

派生用的词也换成了**真实商品词**（羽绒服 / T恤 / 登山鞋 / 雨伞 / 儿童 / 西装），
不再用"保暖层""换洗衣物""防水鞋"这类内部叫法——内部叫法一旦存在，就必然要
一张别名表去对商品，这正是维护不动的根源。

模型推断出来的"记得带用户已有的 X"在 owned 判定之后丢弃
（`constraints.drop_owned_duplicates`）：东西已经标成"已有"了，
再挂一条"模型推断 / 软 / 未校验"只会让用户以为系统没认出来。

## 全球地名与活动证据

用户会随口问世界任何城市，所以「地名 → 坐标」和「当地有什么」必须是真数据源，
而且**拿不到时要说拿不到**。这一层由 `app/tools/geo.py` + `app/tools/providers.py` 承担。

### 地名解析（`geo.resolve_location`）

只靠 Open-Meteo geocoding 打中文原词是错的，实测：

| 输入 | 直接查的结果 |
|---|---|
| `东京` | 浙江一个 `PPL` 村（日本东京的 GeoNames 别名是繁体「東京」） |
| `纽约` | 完全 MISS |
| 任意 | 原 Nominatim 兜底分支 100% 连接超时，属于写在那里但跑不到的死代码 |

三级策略：**别名表 → 择优 → 拒答**。

1. `CITY_ALIASES` 把高频目的地映射成规范英文名 + 国家码（约 300 条，覆盖亚洲/欧洲/北美/中南美/大洋洲/非洲主要城市）。
2. 候选按 `feature_code`（首都/省会/普通居民点）**和人口**打分。人口权重必须高于行政级别——权重调反的那版里，"纽约"命中了内布拉斯加人口 7 千的 York。
3. 别名表知道国家时**只接受国家匹配的候选**；查不到就抛 `LocationUncertain`，不外推、不猜。表外地名标 `uncertain=True` 交给上层披露。

变音符号是第三个坑：`Reykjavik` 在 GeoNames 里是 `Reykjavík`，所以失败后依次重试「英文 → 中文规范名 → 原词」。

### 逐日天气（`get_weather_forecast`）

行程有几天就查几天，**一次请求拿整段**。Open-Meteo 本来一次就返回 16 天，按天各发一次请求属于白花配额。

- 入口：`get_weather_forecast(city, start_date, days≤16)`；provider 侧 `_fetch_once` 用 `days` 参数区分单日/整段。
- 进清单：逐日各一条 `天气（第N天 MM-DD）：阴，12~16℃（降水 40%）`，键都是 `weather`。用户能直接看出第 2、3 天到底查没查。
- 派生：装备按**整趟最冷那天**与**降水最高那天**判，不按第 1 天拍板；`facts.weather_summary` 写逐日摘要供提示词与装备规则关键词使用。
- 降级：`_load_weather` 先要 `weather_forecast` 依赖，没有或失败再退回单日 `weather_lookup`；两者都拿不到就写"未获取到可验证数据"，不猜温度。
- 出行服务那条链路（`travel_service.get_weather_context`）同样按 `requirements["days"]` 查整段，拿不到时给的是"禁止猜测温度"的明确状态。

### 实时外部事实：空气质量 / 汇率 / 节假日

天气之外还有四类"查回来就能进约束"的事实：前三类免 Key、走同一套 provider 抽象（缓存 + 熔断 + `fetched_at`），时差是纯本地计算（`zoneinfo`，不联网）：

| 工具 | 数据源 | 进清单的方式 | 拿不到时 |
|---|---|---|---|
| `get_air_quality(city, start_date, days≤5)` | Open-Meteo air-quality | 只有 AQI ≥ 100 的那天才写一条"减少长时间户外"；AQI 优良不占行 | 不写条目（补充证据，不制造噪声） |
| `get_exchange_rate(base, quote)` | Frankfurter（欧洲央行） | 境外目的地一条"1 人民币 ≈ X 日元"，软约束，不改预算口径 | 不写 |
| `get_public_holidays(country, year)` | Nager.Date | 行程日期落在法定假日时一条提示，软约束 | 不写 |
| `get_time_offset(city, date)` | `zoneinfo`（离线） | 与北京不同区时一条"时差：比北京时间早/晚 X 小时"，软约束 | 不写（不按经度粗算） |

三条边界：

- **只做事实，不做推荐**。汇率不替用户算"够不够花"，假日不替用户改行程，只把事实摆进清单。
- **货币表外一律不猜**（`travel_facts.currency_for`），境内目的地不写汇率。
- **节假日只认公共假日**，调休上班日不在接口里，不能拿来推"这天人多"。

#### 调用时机（谁调、什么时候不调）

| 事实 | 调用条件 | 跳过条件 | 失败 |
|---|---|---|---|
| 天气 | `destination` 非空，`days` 已知 | 目的地为空（derive 已提前反问） | 写"未获取到可验证数据"，不猜温度 |
| 空气质量 | 目的地非空且 `days ≤ 5` | 天数超接口窗口 | 不写条目 |
| 汇率 | `currency_for(destination)` 命中 | 境内 / 货币表外 | 不写 |
| 法定假日 | **出发日期明确**且境内 | 未给日期（按今天推会误报）/ 境外 | 不写 |
| 时差 | 目的地已解析出时区 | 境内 / 与北京同时区 | 不写 |

- **并发 + 单条限时**：`_load_facts` 用 `asyncio.gather` 并发取四条，每条 `asyncio.wait_for(..., FACT_TIMEOUT_SECONDS=4)`。之前是串行，provider 三重试时最坏两分钟，和"单次规划 ≤60s"冲突。
- **位置固定**：都在 `derive` 内、`plan` 之前。天气要进规划提示词，挪不到后面；其余三条只影响约束与装备，但也没必要多一层状态。
- **追问轮会重算**：`clarify` 复跑一次 `_load_facts`，所以 `enrich_*` 必须是"重写同名 key"而不是追加，否则同一天会出现两条。

### 活动数据（`get_local_activities`）

provider 只有一个：`Photon`（免 key，OpenStreetMap 场所清单）。**不做场次查询**——Ticketmaster 需 Key 且无中国业务，
秀动/大麦要签名或反爬，场馆官网是前端渲染。用户要参加具体活动时由用户在需求里指定，
走 `TripFacts` 的固定条目，不依赖 provider。

Photon 有四个必须知道的行为：

- **`q` 只做名称匹配**，`q=park` 返回的是叫 "Park" 的酒店和商场。按类别取景点必须用 `osm_tag`。类别分三组查（`_TAG_GROUPS`）：景点组 `tourism:attraction` / `tourism:museum` / `tourism:viewpoint`，自然组 `leisure:park` / `amenity:marketplace`，**可参与组** `amenity:theatre` / `amenity:arts_centre`。多个 `osm_tag` 之间是 OR，所以一组一次请求。加类别要同时改 `_TAG_GROUPS` 和 `_PLACE_KINDS`——只加前者不会报错，但结果会被中文名映射过滤成空。
- **可参与组必须单独成组**，不能和景点混一次查。混查时 `limit` 配额会被热门类别占满，实测上海返回全是景点和博物馆，`theatre` 一条不剩，于是"想参加活动"这个需求落空。截断时也要按 `participatory` 优先排序。
- 只带 `q=<city> <keyword>` 会让"名称里没有城市名"的本地场馆全部漏掉（圣托里尼全岛的希腊语馆名都不含 Santorini），所以改成 `q=<city>` + `osm_tag` + `lat/lon` 偏置 + 60 km 距离过滤。距离过滤是挡住"圣托里尼返回罗马尼亚博物馆"的那道闸。
- **噪声要过滤**（`_is_noisy_place`）。OSM 的 `tourism=attraction` 非常宽松，上海的返回里混进过 `цирк`（俄语标注）和 `Shanghai Evergreen Printing Machinery Co.`（印刷机械公司，工厂也被标成景点）。丢两类：公司/工厂式名称（` co.` / `ltd` / `factory` 等标记），以及非俄语系城市里的西里尔名。西里尔名不能一律丢——莫斯科的 `Палеонтологический музей` 是本地名，所以按 `country_code` 白名单判。

证据摘要按"能不能参加"分两段输出（`_activities_summary`）：`可以买票或报名参加的活动场所` 与 `另外可去的地方`。只列"可去之处"而不区分，模型会把景点当活动写进正文，用户也看不出两者差别。

两条硬约定：

- **绝不跨城市兜底**。旧实现在找不到 `<city>_activities.txt` 时兜底到 `outdoor_activities.txt`，于是"新加坡"拿到了千岛湖露营、黄山、泰山——把别的城市的资料冒充本地证据。现在只有该城市自己的文件才读得到，本地文件按拼音命名（`hangzhou_activities.txt`），中文城市名先经别名表转一次。
- **拿不到就说拿不到**。provider 失败返回 `available: False` + 原因，`travel_executor` 把它记成一条 `ok: False` 的工具调用，`travel.py` 的 `tool_fallback` 分支据此降级；不编场次、不编票价、不把场所清单写成"当天活动"。

`get_local_activities` 的输出里 `source` 会说明数据到底从哪来（`ticketmaster-discovery-v2` / `photon-osm` / `local_activities_file`），`kind` 区分 `event`（带日期票价）与 `poi`（只是可去之处）。票价是原始币种，不进预算。

### 证据与审核的三个边界

- **一天行程也要查活动证据**。原来 `days == 1` 时 `build_steps` 直接跳过活动证据，最短的行程反而最靠模型编。
- **本地资料解析只留一份**（`app/activity_notes.py`）。UI 目录页与工具原先各写一套正则，改一次格式得改两处。
- **反思快路径按行程天数判，不按证据条数判**（`can_use_deterministic_reflection`）。原先写死 `len(evidence_steps) == 1`，加上活动证据后一天行程变成两条，快路径永远走不到；但放宽成"证据干净就跳过"会让两天以上行程也跳过模型审核，实测一次挂 5 个测试——说明"多天必须模型审"这条保守边界是有意的。现在条件是 `days == 1` 且每条证据都 `completed`、无 `warning`、无 `stale`。

手工验证（会联网，不属于评测）：`python scripts/verify_external_tools.py`，
覆盖天气、路线、活动，以及东京/纽约/圣托里尼三个地名的解析正确性。

## 商品目录与双索引（6000 件全品类）

`data/products.db` 是**自建全品类商品主库**（不进版本库），由 `scripts/generate_catalog_v2.py` 确定性、零 LLM Token 一键生成（重建前自动备份旧库，独立于 `accounts.db`，同步生成对应评价与种子订单）：

| 一级类目 | 数量 | 覆盖重点 |
|---|---:|---|
| 服装（女装/男装/正装礼服/童装） | 2,700 | 客观物理属性（颜色/材质/领型/版型/细节/人群），**不打“小香风/老钱风”等作弊流行标签** |
| 户外（露营/登山/水上） | 1,600 | 保留温标、防水指数、容量、人数等数值 `specs` JSON，支撑硬约束校验与消融实验 |
| 鞋靴配饰 | 700 | 运动鞋、登山鞋、皮鞋靴子、包袋、帽子、墨镜、围巾首饰 |
| 旅行日用与数码 | 600 | 行李箱、充电宝、转换插头、洗漱分装、颈枕眼罩、常备药与防晒 |
| 活动周边 | 400 | 音乐节/演唱会高频项（便携折叠凳、野餐垫、望远镜、降噪耳塞、一次性雨衣、防晒冰袖等） |
| **合计** | **6,000** | 故意留白 **汉服/马面裙、哥特洛丽塔裙、单板滑雪护具** 3 个小众品类，专门评测 `no_match` 严格诚实拒答 |

### 双索引构建与增量更新

1. **商品向量索引（ChromaDB `products_v1`，`app/selection/product_index.py`）**：
   - 每件商品只生成 **1 条客观文本向量**（`品牌 品名 | 类目 | 人群 | specs | 描述`），metadata 存 `product_id / price / stock / is_kids / audience / content_hash`；
   - 运行 `python scripts/build_product_vectors.py` 按 `content_hash` 增量构建（6000 件 batch 约 1–2 分钟），`--stats` 查看索引健康度。
2. **字面 2-gram 倒排索引（SQLite FTS5，`app/retrieval/search_index.py`）**：
   - 运行 `python scripts/build_product_index.py` 维护，与向量索引并联兜底精确词。

## 记忆提取的位置

记忆提取**不在主图关键路径，也不自动跑**。回答结束后系统不做任何记忆判断，
只在对话区留一个「🧠 提取记忆」按钮（`render_memory_entry`），点了才提取。

历史上这里出过两次问题，都指向同一个事实——没人起跑就等于没有功能：

- `extract_memory` 曾挂成顶层节点、靠 `state["extract_memory"]` 判断，那个状态
  从来没被置真，是死分支，已删除；
- 删掉之后 UI 只剩"等 `memory_extraction` 事件 / 取缓存结果"，没有一处调
  `start`，于是每轮都落到"没有值得写入的内容"，界面上永远没有可勾选的入口。

### 提取窗口：游标决定"从哪开始"

`conversation_store.memory_extraction_cursor` 按 `thread_id` 记一条
`last_message_id`，表示这个会话的消息**已经提取到哪一条**。点按钮时：

1. `TurnServices.memory_extraction_window` 取游标之后的 `role == 'user'` 消息；
2. 按条数（20）与字数（4000，单条 800）双重封顶，`remaining` 告诉界面还剩多少；
3. `messages` 为空 → 直接返回"没有新消息"，**一次模型都不调**；
4. 提取成功后 `record_memory_extraction` 推进游标；失败不推进，这些消息还能重试。

游标只前进不后退（SQL 里 `MAX(last_message_id, excluded.last_message_id)`），
重复点击或并发都不会把同一段再送一遍。删会话时游标一起删。

窗口经 `TurnState.memory_window` 透传进记忆子图，节点不再自己翻整段历史——
token 花多少由窗口决定，不由历史长度决定。

### 没有逐字流式：正文一律整段到

`token` 事件还在协议里，但**没有 Agent 再发它**：

| Agent | 正文怎么出 |
|---|---|
| `trip_gear` / `travel` | 正文是模板一次算好的 Markdown，01–05 面板先出，原文折叠在「查看 Markdown 原文」 |
| `shopping` | 正文定稿（含一次校验/修复）之后再发 `answer_blocks`，卡片与正文**同时到** |
| `customer_service` | 同上：答案算完一次给全 |
| `general` | 只有一段正文（也包成 `text` 块），`ainvoke` 一次返回 |

理由：这些 Agent 的答案已经由结构化卡片/面板承担，逐字正文只会在卡片下方再刷一遍
同样的内容、结束再被版式替换。**"流式"现在只剩事件流**（阶段、分类、检索、工具、
中断），它们才是真正需要边跑边看的东西。

结构化结果也因此改成**算完再发**（`answer_blocks` 挪到 `validate` / 生成结尾）：
以前"卡片先出、正文后补"会让同一条回答分两段落地，看起来像刷了两次；
现在一次给全，和 travel 的 01–05 面板同一种手感。

### 界面上必须看得见的两件事

- **还有多少没提取**：按钮旁边一行说明，区分"还没提取过，将从头提取 N 条"与
  "自上次提取后有 N 条新消息"；这两句都只读库，不建图、不调模型。
- **上次点完是什么结果**：`last_memory_extract` 记 `candidates` / `no_content` /
  `no_new` / `timeout` / `error` / `done`，写在同一行说明里。

没开始对话（既没有会话消息、游标后也没有新消息）时按钮不渲染：空会话里摆一个
"提取记忆"只是噪声。

### 候选卡片：默认不写，一键写、再点就撤

有候选时 `render_memory_extraction_panel` 就地渲染一张卡片，**默认一条都不写入**：

- 每行左边一个按钮：未写入时是「写入」，点一下立即写进 MD + 向量；写成功后
  按钮变「已写入 · 撤销」，再点一次把这条删掉，行回到未写入，可以再写；
- 底部「全部写入 / 全部撤销」是同一个按钮的两种状态（全写完就翻成撤销），
  另有「全部忽略」（进 `rejected_memories`，之后不再提）与「收起」（只是关面板）。

写入走 `TurnGraph.save_memory_candidates` → `services.save_user_selected_memories`，
撤销走 `memory_repository.delete_memory`。这里**不再走 `interrupt` 审批图**：
按钮点击本身就是确认，图往返只会让"点一下写入"变成两次跳转。`MemoryApprovalGraph`
因此只剩测试在用，保留与否待定。

候选属于哪个会话由 `memory_extraction_thread` 记住：切到别的会话不显示，切回来
还在——没处理完的候选不会因为继续对话而消失。

去重有三层，缺一层都会重复提问：游标（哪些消息送过）、`existing_contents`
（MD 里已有的内容）、`rejected_memories`（用户拒过的，作为 `excluded_contents`）。

### 一个必须留着的静态方法

`TurnServices._latest_user_message` 只取本轮用户原话：助手回答和更早的轮次
都不该成为事实来源。它曾经被调用却从未定义，让整条提取链路每次都以
`AttributeError` 失败——改记忆相关代码时先确认它还在。

### 商品检索：2-gram 索引

`ProductRepository.search` 原来用 `LIKE '%词%'`——前导通配符走不了索引，
是**全表扫描**。商品上十万行之后，这是最先崩的一层（目录摘要不受影响，
它按品类聚合）。

现在优先走 FTS5 的 2-gram 倒排（`app/retrieval/search_index.py`）：

- **为什么不是 trigram**：trigram 只索引 3 字以上片段，"帐篷""睡袋""T恤" 查不到；
- **为什么不是 unicode61**：它不切中文，整段商品名会变成一个 token；
- **为什么不用 jieba**：不引新依赖。建索引时把中文按相邻两字切开
  （`双人帐篷` → `双人 人帐 帐篷`），查询用同样切法，多词之间隐式 AND。
- **两字词是精确的**（单个 2-gram 就是该子串），三字以上是近似匹配，
  再补一条 LIKE 复核；单字词没有 2-gram，整条查询退回 LIKE。

索引不可用（旧 SQLite 没编译 FTS5、行数超过自动构建阈值）时静默退回 LIKE，
检索不中断。

```bash
python scripts/build_product_index.py          # 建/重建
python scripts/build_product_index.py --stats  # 只看状态
```

行数 ≤ 5 万时首次检索会自动建索引；超过就要求先跑上面的脚本（不在请求路径里
做全量构建）。实测 20 万行：LIKE 32ms → 索引 8ms，建索引 1.3s。
`tests/test_search_index.py` 钉住"索引结果必须与 LIKE 完全一致"。

## 事件契约

custom chunk 与旧 SSE 一致，UI 无需改动：

```json
{"event": "token", "data": {"token": "你"}, "step": "generate", "timestamp": 0.0, "trace_id": "..."}
```

回答块：`{"event": "answer_blocks", "data": {"agent": "...", "blocks": [...]}}`。

分类结果事件（`classify`）带 `method` / `strength` / `keyword_hits` / `keyword_scores`：

- `method`：`keyword`（关键词直通）/ `context`（沿用上一轮）/ `llm`（小模型）/ `llm_arbitration`
  （低置信仲裁）/ `llm_repair`（输出格式异常后修复）/ `policy`（场景策略纠正）；
- `strength`：`strong` / `weak` / `none`，说明关键词层够不够定案；
- `keyword_hits`：命中的词，按意图分组（`{"shopping": ["跑鞋", "推荐"], "travel": ["杭州"]}`，
  弱购物词单列 `shopping_weak`）；`keyword_scores` 是各意图得分，判定线 1.2。
- 这几项**只用于展示**，不参与任何判定：判定仍看 `intent` / `route` / `retrieval`。

同一个阶段事件（`step`，第 1 步）在分类结束时被回写一次，描述里写"实际怎么定案的 +
选了哪条检索 + 命中几个词"。关键词直通的轮次不该显示"小模型正在分析"，那是没发生的事。
块类型 `text/lead/stats/cards/table/timeline/panel` 由 `app/ui/blocks.py` 从真实数据构造
（商品行、订单行），前端 `render_answer_blocks` 直接渲染，不解析 Markdown。
trip_gear / travel 仍用 `plan_result` 渲染 01–05 面板。

`done` 额外带 `timing_ms`（首 token / 回答就绪 / 链路）和 `usage`（按本轮 `trace_id` 从 TraceRecorder 汇总的 prompt / completion / total token）。供应商不回传 usage 时该字段缺省；当前界面不展示 Token（实测供应商两轮都没回传，摆了也只能显示「—」）。

子图事件靠 `subgraphs=True` 透传，命名空间在 `_split_chunk` 里剥掉。结构化结果单发 `plan_result` 事件（`facts` / `constraints` / `itinerary` / `gear` / `products` / `issues` / `verdict` / `revision`），前端据此渲染面板，不必解析 Markdown。

## 过程展示：每一轮在干什么都要看得见

过程区由 `app/main.py` 的 `_process_events_html` / `_fmt_event_html` 渲染成统一的卡片，
四类：`classify`（意图与检索）、`step`（阶段）、`tool_call`（工具）、`error`。
流式期间 `include_transient=True`，思考事件作为"当前动作"跟着走；结束之后只留持久事件，
默认折叠成「运行过程 · N 条」——正文优先，证据留在可展开处。

分类卡片固定四行，一行说一件事：

| 行 | 内容 | 为什么在这 |
|---|---|---|
| 意图 · 策略 | `购物(shopping) · 单步` | 选哪个 Agent、走 ReAct 还是先规划 |
| 检索 · 子意图 | `混合 · 商品属性 + 评价/攻略` | "选了 RAG 还是 SQL"一眼可读 |
| 判定 · 置信度 | `关键词直通（强证据） · 0.85` | 说清楚这次到底调没调模型 |
| 命中关键词 | 按意图分组的词 + 各意图得分 + 理由 | 追问"它凭什么判成购物"的答案 |

**每个阶段卡片写的是"这一步的结论"，不是"进行中"三个字**：完成后描述里带着决定与数字
（`预算 8000 元分成 行程 7200 / 装备 800`、`已生成 5 天行程（广州）· 住宿 ¥1,200 + 城际 ¥480（估算）`、
`行程 ¥2,180 / 预算 ¥8,000 · 发现 0 个问题 · 结论 feasible`）。停在追问或等比例时，
状态是 **待确认**（`waiting`）而不是进行中/已完成——`clarify` 与 `budget_split` 在
`interrupt()` 之前各播一条 `waiting`，写明在等哪几项。

**过程记录跨"追问/等比例"这一段延续**：一轮对话被 `interrupt` 切开时会分成几段，
每段都往同一个事件列表后面接（`run_streaming_realtime(seed_events=…)`）。上一段存在
`pending_clarify["events"]` 里，续跑时先铺回去，并从那条追问消息上摘掉——否则每答
一次卡片就从零开始，看起来"步骤全没了"，而新一段只剩 02、03 两行同时在跑。
过程区的展开有一条简单规则：**还在等用户回答（`pending_clarify` 在屏幕上）时，最近一轮展开；
回答完就收起成一行**。等的时候折起来，用户看到的是"步骤全没了"；答完还摊着，又压住正文。
更早的轮次一律折叠。

**每个阶段先报"在干什么"，再报"做完了"**：`_progress()` 在节点开头发一条
`status="active"` 的 step + 一条 thinking（"🧠 正在生成 3 天逐日行程（杭州）"、
"正在查天气、空气质量、汇率、节假日与时差"、"正在核对 11 条约束与预算、时间冲突"），
`_notify()` 在结尾发同编号的 `completed`。之前只有结尾那一条，排行程、挑款、
校验这几秒到几十秒里过程区是死的，只剩一句通用兜底（"正在生成并校验回答"）——
那不是在报进度，是在重复阶段名。

三条硬约定：

1. **人话词表只有一份**：`app/streaming.py` 的 `ROUTE_LABELS` / `INTENT_LABELS` /
   `RETRIEVAL_LABELS` / `RETRIEVAL_SCOPE` / `CLASSIFY_METHOD_LABELS`，过程卡片和
   第 1 阶段的描述文案共用。事件里存内部枚举，界面负责翻译；两边各写一份必然漂移。
2. **"正在干什么"只挂一条**：取最近一次阶段切换之后的思考或未完成工具调用
   （`_latest_action`）。阶段一换，上一段的"小模型正在分析…"就过期了；没有可展示的
   动作时按阶段兜底一句（`_DEFAULT_LIVE_ACTIONS`），不让卡片亮着却不说在干什么。
3. **入库前先摘掉 token/thinking**：`turn_events_for_storage` 先过滤 token（逐字一条）、
   thinking、done/reset，再看 256KB 上限；超了才退化成只留 `plan_result`。
   不先过滤的话，一轮 5 天行程的 token 就有几百 KB，一入库就触发降级，
   历史回看只剩四行默认阶段——"追问之后过程全没了"的真正原因。
4. **链路阶段按节点名认，不按 total 认**：travel 的 total 也是 4，和旧四阶段同数，
   只凭 `total > 4` 判断会把 travel 误判成旧模板，补出"资料检索与准备 / 生成并审核回复"
   这些根本没发生过的阶段。只要任一 `step` 事件来自图节点（`derive`/`plan`/`verify`…），
   就按链路渲染，只画真实发生过的阶段。
5. **分类卡片在行程链路里也要保留**：多阶段时间线（8 步/4 步）以前只输出 step 列表，
   `classify` 事件按别名归到第 1 阶段后被整块丢掉——"选了 RAG""命中了哪些关键词"
   全都看不见，只剩阶段名。现在多阶段分支按原始顺序输出，非 step 事件原样保留；
   分类那一步自己的编号（4 步制）不再单独占一行，避免出现两个"01"。
   收尾渲染（`include_transient=False`）会把残留的"进行中"收成"已完成"：
   阶段在中断处停下时，它开始时那条 active 事件会留在流里，用户会以为卡住了。
6. **逐日行程里必须有住宿与大交通**：住宿每天一行（最后一晚没有），大交通若模型
   没写进条目，就在第 1 天挂一行"城际交通（估算）"并标明往返——两块的金额之和
   等于面板合计，逐日小计加起来也对得上。
7. **全链路 10 类独立持久留痕卡片（不覆盖上一步、实时追加、历史永久可回看）**：
   - `agent_route`（Agent 路由与数据通路决策：分派目标、商品触发级、选统一选品混合检索 / NL2SQL / 文本 RAG）；
   - `external_facts`（外部实时事实：逐日天气、AQI、汇率、法定假日、时差）；
   - `plan_budget_control`（行程估算构成与预算/时长硬上限裁减情况）；
   - `owned_audit`（已有物品三源核对：当前对话 + 长期记忆 + 历史订单表）；
   - `selection_planner` → `selection_recall` → `selection_rerank` → `selection_judge`（选品 ①–④ 独立留痕：需求拆解与物理红线、向量/FTS5 双路召回数与放宽、RRF 1:1 权重与 Top 候选各路得分、大模型三态终审结论）；
   - `verify_audit`（确定性硬约束与槽位红线逐项核验结论与问题明细）；
   - `budget_optimize`（余额自动升级或超支自动修复动作明细）；
   - `rag` / `nl2sql`（文本 RAG 与结构化 SQL 查询的查询词、命中数与耗时）；
   - 分类卡片显示「商品触发：显式购买 / 被动确认 / 不触发（附理由）」，全部 `tool_call` 事件自动写入 `conversations.db`，切回历史会话随时展开复盘。

这两项都是**只读展示**：展示层拿不到的字段缺省即可，绝不因为缺字段改变检索或判定。

## 评测

场景集 `data/evaluation/trip_gear.spec.jsonl`，一行一个场景；`expect` 是**人工标注**，不是被测代码算出来的。`products` 内联，评测不依赖数据库当时状态。

```bash
python scripts/eval_trip_gear_specs.py     # 输出 data/evaluation/trip_gear.spec.report.json
python scripts/eval_nlu_specs.py           # NLU 场景集，不符合时退出码 1
```

NLU 场景集 `data/evaluation/nlu.spec.jsonl` 覆盖关键词层、槽位、装备识别，
`expect` 是**人写的期望**（不是跑出来再抄回去），改词表后先跑这个。
它只测确定性部分：小模型、仲裁、槽位补全不在覆盖范围。

关键指标：`new_accuracy` / `legacy_accuracy`（对照"只查理由里有没有'温标'"的旧逻辑）、`legacy_reported_insufficient`（旧逻辑恒为 0）、`legacy_false_accept`、`spec_unknown_rate`。评测确定性：不调模型、不联网，同一份场景集结果一致。

### 硬约束违反数：两类场景分开算

`硬约束违反数` 不是一个数，是两个量。混着报，不可行场景的"0"会同时表示
"方案完美"和"硬编了一个假可行方案"：

| 量 | 定义 | 谁数 |
|---|---|---|
| `V_actual` | 独立检查器认定的违反条数，**每个约束家族最多 1 条**（两天都超支仍是 1 条 `budget`） | `trip_gear/hard_checker.py`，不 import `verify`/`verdict`/`spec_match`/`tradeoff` |
| `V_declared` | 被测链路披露的 critical issue 去重条数 | `verify` 产出的 `Issue.code` |

判据分两类，**不合并成一个准确率**：

- **可行场景**：`V_actual = 0`（干净方案）；违反了但全部披露也算合格，单列
  `disclosed_rate`；
- **不可行场景**：`verdict == infeasible` **且** `V_actual > 0` **且** `missed == []`。
  不可行场景不可能"违反数为 0"——那正是"不可行"的含义；报 0 只可能是硬编了方案。
  误报可行（`false_positive_feasible`）单列，必须为 0。

三条口径写死，别在统计时再改：

1. **计数单位是约束条目**，不是"每天一次"或"每件一次"；
2. **未知不算违反**：规格未标注进 `undecidable`，它是"必须披露"的义务，
   既不进 `violations`，也不当满足；
3. **词表外的披露不参与对账**：只比 `hard_checker.CODES` 里的家族，
   别的模块的问题记 `unchecked`，否则分母会随无关改动漂移。

**装备名按包含关系认，不按精确相等**：`"双人帐篷"` 算帐篷、`"-5℃ 羽绒睡袋"`
算睡袋。精确匹配会把模型和商品名里的修饰词当成"缺装备"，`verify` 与
`hard_checker` 两边都按同一规则（短名做反向包含时要求长度 ≥2）。

`Issue.code` 的词表就是约束的 `key`（`budget` / `days` / `sleeping_bag_temp` /
`lodging` / `gear_budget` / `rain` / `destination`），结构性问题用固定词
（`camping_gear` / `spec_insufficient` / `out_of_stock` / `lead_time` /
`time_overlap` / `day_overload` / `day_empty` / `trip_cap` / `gear_unmatched` /
`gear_skipped` / `self_pickup` / `lead_unknown` / `outfit_missing` / `lodging_budget`）。
**判定不要再拿中文文案做前缀匹配**：`verdict.is_budget_issue` 优先看 `code`，
文案前缀只是旧数据兜底——"总预算 2000 元"这种措辞一旦不以"预算"开头，
前缀法会把超预算误判成事实型冲突，把 `needs_input` 判成 `infeasible`。

```bash
python scripts/eval_trip_gear_hard.py            # 写 data/evaluation/trip_gear.hard.report.json
python scripts/eval_trip_gear_hard.py --strict   # 任一条不达标退出码 1
```

场景集 `data/evaluation/trip_gear.hard.jsonl`（20 条：可行 8 / 不可行 6 /
可修复 3 / 待补充 3），`expect_codes` 与 `expect_verdict` 人工标注；方案
（itinerary / gear / products）内联，`today` 固定，不查库不联网不调模型。

### 代价：量纲与权重来源

`cost(λ) = Σ wᵢ·δᵢ`，`wᵢ = 硬度（hard 1.0 / soft 0.6）× 来源置信度
（用户 1.0 / 天气·工具·外部 0.9 / 规则 0.8 / 模型 0.5）`。三条边界：

- **δ 一律归一到无量纲 `[0,1]`**（预算按超支比例封顶、缺失按档位、事实型
  冲突取满幅），所以代价分只排序、只比阈值，**不能解释成金额**；
- **金额只出现在缺口与省下**（元口径），修复先判"省够没够"，再在同一缺口下
  比代价——不存在把"元"和"代价分"相加的路径；
- **τ 只决定 `auto_applicable`**，不参与可行性判定。

权重落在三处，作用边界写死，别扩大：

| 数字 | 用在哪 | 参与什么 | 不参与什么 |
|---|---|---|---|
| 约束权重（硬度×来源） | `violation_terms`、`_ordered_blocking`、`gaps` | 披露顺序、追问顺序（先问用户明说的硬条件） | 可行/不可行 |
| 违反代价合计 `violation_cost` | 面板与正文展示、敏感性分析 | 解释"这条有多硬" | 任何判定 |
| 动作档位 `ACTION_COST` | `plan_repair`、`auto_applicable` | 选哪几个修复动作、要不要问用户 | 可行/不可行、轮次上限 |

**可行性只看"能不能消掉 critical"，不看代价**：让权重决定可行与否，结论会随
一个拍出来的数字漂移（τ 的教训）。所以这几个数字里，只有动作档位真的改变
系统行为（自动改还是问），约束权重改变的是"先说什么、先问什么"。两处都上屏：
05 面板与 Markdown 的「代价与取舍」不只给结果，还给算式——
`代价 = 权重 × 幅度`，每项下面一行写清"硬/软约束 × 来源（置信度）= 权重"
和"超支 X 元 ÷ 预算 Y = 幅度"，动作项写"档位 + 省多少"。
`CostTerm.detail` 就是这个字段，由 `verdict.violation_terms` 生成。

```bash
python scripts/analyze_cost_sensitivity.py   # 写 data/evaluation/cost.sensitivity.report.json
```

扰动档位 ±20%、模型置信度、软权重、τ，报"选择/披露顺序/自动性"的翻转率与
首次翻转倍率。当前结论：±20% 档位扰动下选择不变；τ 扫描只改自动性、不改结论。

### 消融：G1–G4 与同等提示词预算

`evaluation/ablation.py` + `scripts/run_ablation.py`，场景集
`data/evaluation/trip_gear.ablation.jsonl`（6 条，内联商品与已有装备）：

- G1 纯提示词基线：一次调用，无约束清单/装备规则/校验；
- G2 串行流水线：+ 规则约束清单 + 规则装备推导；
- G3 联合修复与可行性判定：+ 确定性校验 + 有界修复（按省得多）；
- G4 带代价的提问：+ 统一代价排序 + 修不动时交还用户。

公平性控制（报告里 `fairness` 段可核对）：同一模型、`temperature=0`、
同一 `max_tokens`、同一修复轮次上限、同一份事实与规划提示词；G2–G4 平均
提示词字符数逐组记录，G1 是 G2 的**子集**（少一份约束清单），基线拿不到
更多预算；每组记 `prompt_tokens / completion_tokens / calls / latency`。
指标由 `hard_checker` 独立数，不由被测链路自报。

**核心指标是披露，不是"违反更少"**：`disclosure_rate` / `mean_missed`
统计"存在违反却没披露"的比例，分母只算**确实有违反**的场景（干净场景的
"已披露"是空真，放进分母会把基线抬高一截）。G1/G2 没有校验节点，结构化披露为空，
所以漏披露等于全部违反——这正是"约束清单化 + 确定性校验"要解决的问题；
G3/G4 的披露率应为 100%。另外把预算类与结构类拆开（`v_structural`），
因为前者能靠改法消掉、后者只能改需求。G4 比 G3 更保守（缺口补不上就问，
不擅自砍），代价是预算占用更高——这是设计取舍，报告里如实呈现。

**一个坑**：httpx 客户端绑在创建它的事件循环上。每条场景各开一次
`asyncio.run` 会在第二次调用直接 `Event loop is closed`，而 `_plan` 的
异常兜底会把结果悄悄换成 fallback 行程——看起来像"模型输出很差"。
脚本因此在一个事件循环里跑完所有场景。

## 新增一个 Agent

1. 定义状态：通用字段放 `app/graphs/state.py`，该场景专有的就近写在子图模块里。
2. 写节点，签名 `(state, runtime: Runtime[TurnContext])`，事件用 `runtime.context.sink_for(runtime)`。
3. `build_xxx_graph()` 里用 `retry_policy` / `timeout` 声明策略。
4. 在 `app/agents/specs.py` 加一条 `AgentSpec`，`builder` 写成 `"模块:函数"` 字符串。
5. 在 `app/tools/agent_capabilities.py` 加一条 `AgentToolPolicy` 白名单。

**就这两处**。顶层图的节点、`ROUTE_TARGETS`、配置页都从 `AGENT_SPECS` 派生。
`builder` 之所以是字符串而不是函数引用，是为了让 `scripts/build_pipeline_spec.py` 的
静态解析（只读 AST、不 import 业务模块）也能读出 Agent 与子图的对应关系。

点名叫某个 Agent 时（脚本/评测）走 `state["forced_agent"]`，分类照跑但入口以点名为准。

### 启停与配置

- 开关落 `data/agent_config.json`（生成物，不进版本库），`app/agents/config.py` 读写；
- `nodes.route()` 末尾兜底：被停用的 Agent 不接客，回退 `general`，点名调用也不放行；
- UI「Agent 配置」页（`app/ui/agents_page.py`）列出每个 Agent 的工具面、自然语言入口与输出样式，可直接开关；
- **工具也可以自己加、自己选**：把 `TOOLS = [@tool ...]` 写进 `data/tools/*.py`，
  启动时并入全局工具池；「Agent 配置」页每个 Agent 一个多选框，保存后
  `get_agent_tool_policy()` 用配置替换默认白名单（可加可减），注册表只注册选中的。
  `data/tools/` 是本地代码，只放自己写的文件。

**不做对外服务**：没有 MCP / HTTP 入口，也没有 Agent 的导入导出。可插拔只指"加一条 `AgentSpec` + 一条白名单就能接进来，开关控制是否接客"；
Agent 的编排与工具都写在仓库里，因为它们依赖 `TurnContext` / `services` / 数据源，单独打包出去跑不起来
（实测每个子图的依赖闭包约 86–88 个模块）。

依赖注入：生产从 `services` 取能力；测试用 `TurnContext.extra` 覆盖 `planner` / `product_search` / `weather_lookup` / `memory_loader` / `max_revisions` 等。

## 统一选品引擎与三级触发机制（v2.0）

为突破封闭域词表与纯字面检索的天花板，系统在「何时触发商品」与「如何从商品库选品」两条主干上升级为动静分离的开放域架构（设计蓝图见 [开放域选品与触发机制重构设计.md](开放域选品与触发机制重构设计.md)）：

### 1. 三级商品触发与被动确认（`app/classifier.py` + `app/graphs/nodes.py`）

`ClassificationResult` 新增正交字段 `commerce_trigger`（`explicit` / `confirm` / `none`）与 `trigger_reason`：

- **`explicit`**：用户明确表达购买/挑款/穿搭或装备规划诉求 → 纯购物直接走统一选品引擎；带出行则路由至 `trip_gear`（`with_gear=True`）。
- **`confirm`**：活动具有高概率场景缺口但用户未明说买东西（如户外音乐节、演唱会、徒步等）→ 首轮路由至 `travel`（`with_gear=False`，不强制 `budget_split`、不硬塞商品），在 `finalize` 附带 `optional_commerce_prompt`，UI 底部展示「帮我配一套 / 不用了」轻量确认条。
- **`none`**：日常短时室内活动（看电影、吃火锅）、纯问答或客服订单查询 → 完全不触发商品区。

### 2. 统一选品引擎（`app/selection/`）

纯购物（`shopping` 子图，保留订单/统计/聚合类走 NL2SQL）与出行装备选品（`trip_gear` 子图 `shop` 节点）共用同一套 5 步选品漏斗：

1. **Query Planner（`selection/planner.py`，1 次 LLM）**：不向 prompt 塞商品目录摘要，先输出不受库存限制的整体方案 `styling_plan_summary`，再拆解最多 12 项固定 Schema 的 `ItemNeed`（支持套装互斥组 `group_id`/`option_id`、抽象风格实时翻译为客观物理检索词 `exact_queries`/`relaxed_queries`、未提儿童时强锁非童装门禁）。
2. **双路并发召回 + 自动放宽（`selection/retriever.py`）**：将所有 `exact_queries` 打包为 1 次 batch Embedding，并发查询 ChromaDB `products_v1`（Top 20，下推 `stock > 0` 与 `is_kids == False`）+ SQLite FTS5 2-gram（Top 20）；精确路有效候选不足 5 条时自动触发最多 1 次 `relaxed_queries` 补捞并标 `retrieval_tier="relaxed"`。
3. **RRF 倒数排名融合（< 1ms）**：按 `1/(60+rank)` 融合去重并截断至 Top 15。
4. **Cross-Encoder Rerank 精排 + 硬规格预保护**：复用 `app/retrieval/reranker.py` 压缩至 Top 5，同时对户外数值硬规格（温标、防水、人数、容量）达标候选做预保护。
5. **终审与三态分级（`selection/judge.py`，1 次打包 LLM + 代码防幻觉兜底）**：每项严格输出 `exact`（精准命中）/ `substitute`（近似替代，必填客观差异 `difference_note`）/ `no_match`（本店暂无同款，强制 `selected_product_id=None` 且必填站外选购建议 `external_advice`）；自动完成互斥组择优、防重复占用、防越界 ID 幻觉与预算降档兜底。

### 3. 6000 件全品类客观属性商品库与双索引

- `scripts/generate_catalog_v2.py`：0 LLM Token 确定性生成 6000 件 9 大类商品（女装 1200、男装 900、正装礼服 300、童装 300、鞋靴配饰 700、户外露营 1000、户外登山与水上 600、活动周边 400、旅行日用与数码 600）+ 评价 + 种子订单；改库前自动备份为 `products.db.backup-v2-*`；严禁打流行风格作弊标签，并故意留白汉服/马面裙、哥特洛丽塔裙、单板滑雪护具 3 个小众品类用于评测 `no_match`。
- `app/selection/product_index.py` + `scripts/build_product_vectors.py`：ChromaDB 独立 collection `products_v1`（`cosine` 距离，独立 manifest，支持 `content_hash` 增量同步与断点续跑）；与 `scripts/build_product_index.py` 的 FTS5 2-gram 倒排索引配合形成双索引。
- **两层三态 UI**：`app/ui/blocks.py` 的 `selection_blocks()` 与 `app/ui/theme.py` 的 `_cards_block_html()` 渲染「整体方案建议」+ 绿色 `exact` / 琥珀色 `substitute`（含差异提示条）/ 灰色 `no_match`（含站外选购建议条）。
- **开放域评测**：`data/evaluation/selection_open_domain.jsonl`（20 条人工标注场景）+ `scripts/eval_selection.py`，实测留白品类 `no_match` 识别率 100%、成人请求童装误推率 0%、单次混合检索 P95 约 550ms。

## 文件速查

| 文件 | 职责 |
|---|---|
| `selection/models.py` | 统一选品引擎固定 Schema（`ItemNeed` / `QueryPlan` / `CandidateItem` / `ItemDecision` / `SelectionResult`） |
| `selection/product_index.py` | ChromaDB `products_v1` 商品向量索引（0 Token 入库、metadata 硬过滤、`content_hash` 增量更新） |
| `selection/planner.py` | Query Planner（1 次 LLM：两层方案、套装互斥拆解、风格→客观物理词翻译、童装门禁） |
| `selection/retriever.py` | 4 级混合召回漏斗（Vector Top20 + FTS5 Top20 + 自动放宽 → RRF Top15 → Rerank Top5） |
| `selection/judge.py` | 1 次打包 LLM 终审与三态分级（`exact`/`substitute`/`no_match`）+ 代码级防幻觉与预算兜底 |
| `selection/engine.py` | 统一选品引擎主入口（`shopping` 与 `trip_gear` 共用） |
| `scripts/generate_catalog_v2.py` | 确定性 0 Token 生成 6000 件全品类客观属性商品库（含自动备份与故意留白） |
| `scripts/build_product_vectors.py` | 批量/增量构建 `products_v1` 向量索引（支持断点续跑与并发） |
| `scripts/eval_selection.py` | 开放域选品评测脚本（命中率、`no_match` 诚实拒答率、童装误推率、检索耗时） |
| `nlu/numerals.py` | 中文数字与金额词法还原 |
| `nlu/lexicon.py` | 唯一一份词表 |
| `nlu/purchase.py` | 开放集点名购买抽取与地名遮盖 |
| `nlu/slots.py` | 槽位抽取（两套模型共用） |
| `nlu/signals.py` | 意图打分、开放集出行结构与路由判定 |
| `tools/geo.py` | 全球地名解析：别名表 + 择优 + 保守拒答 |
| `activity_notes.py` | 本地活动资料解析（UI 目录页与工具共用同一份） |
| `tools/providers.py` | 天气/路线/活动 provider、缓存、熔断 |
| `tools/time_offset.py` | 城市 → IANA 时区、UTC 偏移、与北京时差（离线） |
| `agents/specs.py` | Agent 清单：节点名 / 能力面一处定义 |
| `agents/config.py` | Agent 启停（`data/agent_config.json`） |
| `ui/agents_page.py` | Agent 配置页：工具面、启停开关 |
| `auth_service/` | 通用身份服务：账号、JWT、refresh 轮换、审计（可复用） |
| `app/api/me.py` | 项目适配：当前账号的资料/订单，越权返回 404 |
| `app/api/workspace.py` | ForYourTrip 工作台 API：SSE 流式对话与中断恢复、会话归档、商品目录、记忆中心、Admin 路由与索引管理 |
| `frontend/` | ForYourTrip 独立前端工程（React + Vite + TypeScript + 全局 Design Token：`src/styles/tokens.css`、`ChatPage`、`PlanSheet`、`TracePanel`、`CatalogPage`、`MemoryPage`、`AgentsPage`、`DataPage`、`AuthPage`） |
| `app/auth/guard.py` | 历史 Streamlit 登录门禁模块（已由 `frontend/src/pages/AuthPage.tsx` 与 `api/client.ts` 接管） |
| `ui/blocks.py` | 回答块构造（只读真实数据，不造字段） |
| `retrieval/search_index.py` | 商品 2-gram 检索索引（FTS5） |
| `selection/models.py` | 统一选品引擎 Schema（`ItemNeed` / `QueryPlan` / `CandidateItem` / `ItemDecision` / `SelectionResult`） |
| `selection/planner.py` | Query Planner：抽象概念 → 客观物理特征翻译 + 套装互斥拆解 + 人群门禁 |
| `selection/product_index.py` | 商品向量索引管理（ChromaDB `products_v1`，1 商品 1 客观向量 + `content_hash` 增量更新） |
| `selection/retriever.py` | 4 级混合检索漏斗（Vector Top20 + FTS5 Top20 + 自动放宽 → RRF 1:1 Top15 + SQL 回表 → Rerank Top5） |
| `selection/judge.py` | 大模型三态终审（`exact` / `substitute` / `no_match` + 站外建议 + 预算与去重兜底） |
| `selection/engine.py` | `SelectionEngine` 主入口（串联 5 步漏斗 + 实时进度回调 + 单品级 `item_traces`） |
| `scripts/generate_catalog_v2.py` | 6000 件全品类客观属性商品库生成器（零 token、含 3 个留白品类） |
| `scripts/build_product_vectors.py` | 商品向量索引批量/增量构建脚本（`--stats` / `--full`） |
| `scripts/eval_selection.py` | 开放域选品评测（`data/evaluation/selection_open_domain.jsonl`） |
| `trip_gear/catalog.py` | 商品库品类统计（已退出规划提示词，仅作辅助统计） |
| `evaluation/nlu_spec.py` | NLU 场景集加载与评测 |
| `services/slot_assist.py` | 缺槽位时的小模型补全（默认关闭） |
| `trip_gear/constraints.py` | 约束派生（规则优先、模型补充） |
| `trip_gear/itinerary.py` | 逐日行程、时间校验、无模型兜底、住宿估价 |
| `trip_gear/gear.py` | 装备需求推导规则 |
| `trip_gear/owned.py` | 已有装备判定 + 规格抽取 |
| `trip_gear/spec_match.py` | 规格匹配三态 |
| `trip_gear/shopping.py` | 缺口 → 商品检索 |
| `trip_gear/purchase.py` | 采购可履约 + 替代链 |
| `trip_gear/estimates.py` | 机票/住宿估算（固定单价 + 口径说明） |
| `trip_gear/verify.py` | 确定性校验（约束/齐全性/规格/可履约） |
| `trip_gear/verdict.py` | 四态结论 + 修复方案 + 信息缺口 |
| `trip_gear/repair.py` | 修复动作与落地 |
| `trip_gear/tradeoff.py` | 统一代价（权重、动作档位、τ） |
| `trip_gear/sensitivity.py` | 代价权重敏感性分析（扰动档位/置信度/τ） |
| `trip_gear/hard_checker.py` | 独立硬约束检查器（不引用被测判定） |
| `trip_gear/hard_eval.py` | 硬约束评测：V_actual vs V_declared、披露一致性 |
| `trip_gear/spec_eval.py` | 规格评测与改前/改后对照 |
| `evaluation/ablation.py` | G1–G4 消融台（同等提示词预算、token 记录） |
| `trip_gear/render.py` | Markdown 展示 |

`docs/generated/` 放生成物，**不要手改**：`pipeline-spec.html/json` 由 `smartlife-agent/scripts/build_pipeline_spec.py` 生成；`current-agent-flow.html` 是早期的分支流程快照，只作查证。
