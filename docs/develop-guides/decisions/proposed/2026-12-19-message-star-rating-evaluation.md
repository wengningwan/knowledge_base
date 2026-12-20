# 问答回复星级评价与导出评估

状态：proposed

类型：feature

Owner：backend/package/yuxi/services/star_rating_service.py

## 问题

管理员只能在 Dashboard 反馈弹窗看到点赞/点踩二元信号（[MessageFeedback](../../../../backend/package/yuxi/storage/postgres/models_business.py)），无法区分"满意程度"，也没有结构化的差评原因沉淀；用户反馈数据无法以机器可读形态交给更强模型做"回复是否合理、为何不准确"的根因评估。知识库问答的不准确有四种病根（检索未命中 / 知识库未收录 / 检索命中但生成偏离 / 知识内容本身错误），仅凭问题与回答文本无法归因，必须携带当次实际检索到的知识片段。

用户裁决的需求边界：星级与现有点赞/点踩**完全独立**（点赞模块零改动）；评价对象为每条 AI 回复消息；1~5 星加选填备注，可修改覆盖且只保留最新一次；仅会话主人可评价；后台提供独立查看入口与导出，评估动作在系统外进行，结果不回流。

## 提案

新增独立的星级评价模块：问答页每条 AI 回复操作条（[RefsComponent.vue](../../../../web/src/components/RefsComponent.vue) 同层）增加五角星入口，点星后就地展开备注输入框与确认按钮，提交后可重打覆盖；Dashboard Overview 新增"星级评价"统计卡片（评价总数 + 平均星级），点击打开全新弹窗——星级筛选（第一版唯一筛选维度，无时间范围）、"问/答/备注"卡片列表、标题栏"导出 JSON"按钮；导出跟随当前星级筛选，单次上限 5000 条，文件名带时间戳。导出 JSON 每条记录含：record_id、message_id、conversation_id、conversation_title、agent_id、user（uid/username）、question（自动关联同会话该回复之前最近一条用户消息）、answer、stars、comment、created_at、retrieved_context（从该消息工具调用结果提取的检索片段，按相似度分排序取 top 10、单片段截断 2000 字符）、web_sources；不含任何点赞/点踩信号。`export_info` 记录导出时间与筛选口径。

### 实现方案

后端：新表 `message_star_ratings`（id、message_id + uid 唯一约束、stars 1~5 CHECK、comment、created_at/updated_at 均由 Python `utc_now_naive()` 写入、FK ondelete="CASCADE"），经 `BUSINESS_SCHEMA_VERSION` 9→10 版本化迁移创建（[storage_migration.py](../../../../backend/package/yuxi/storage_migration.py) 业务域 `upgrade_from` 扩展 `(2,7,8,9)` 并新增 v9→v10 分支；不走 `ensure_business_schema`——其业务域 gate `{None,2,7}` 不含存量环境的 9，永不执行）。不触碰 `message_feedbacks`。[chat_router.py](../../../../backend/server/routers/chat_router.py) 消息反馈分组内新增薄路由 `POST /chat/message/{message_id}/star-rating`（校验星级范围；消息必须为可评对象——存在、role=assistant、非 audit 类型，否则 404；会话属主人且 status∉{subagent, deleted}，否则 403）；用例在 `star_rating_service.py`，写入用 `pg_insert(...).on_conflict_do_update(...).returning(记录, xmax=0)` 原子 upsert（先例 [agent_env_repository.py](../../../../backend/package/yuxi/repositories/agent_env_repository.py)），新持久化查询归 `star_rating_repository.py`。提交成功后照抄点赞的 Langfuse 上报模式（[feedback_service.py](../../../../backend/package/yuxi/services/feedback_service.py)）：trace 存在时于线程池上报 score `star_rating`（value 1~5），失败仅记日志不阻塞落库。Dashboard 侧新增 `GET /dashboard/star-ratings`（`stars` 可选筛选，join conversation/user 排除 deleted 与 subagent 会话、不 join Agent，按 updated_at DESC 有界窗口，超管权限）与 `GET /dashboard/star-ratings/export`（同一筛选，`Response` 附件下载，先例 [knowledge_eval_router.py](../../../../backend/server/routers/knowledge_eval_router.py)；`question` 用 LATERAL 单查回溯并复用 history 可见性过滤；`retrieved_context`/`web_sources` 按 Run 粒度读取工具调用并解析——ToolCall 挂在发起调用的 AI 行而非被打星的最终行，口径与前端会话底部来源面板 `extractSourcesFromConversation` 对齐；解析含 results[]/windows[]/单文档与 Milvus/Dify 包装全部形态及去重键优先级链；超 5000 条返回 400 中文提示）。

前端：问答页星级组件进消息操作条显隐配置机制，入口只挂会话底部权威操作条（[AgentChatComponent.vue](../../../../web/src/components/AgentChatComponent.vue) 底部 RefsComponent 白名单），组件直接读 `msg.star_rating` 无需新 prop；Dashboard 新增 `StarRatingModalComponent.vue`（卡片网格，样式复用现有反馈弹窗模式）与"星级评价"统计卡片，导出按钮 try/catch 取 `error.message`（base.js 对非 2xx 统一 throw）调下载接口。

失败边界：Langfuse 不可达只影响外部观测；导出超限 fail-fast 提示缩小筛选；无工具调用的纯对话回复 `retrieved_context` 为空数组，评估模型只能依赖自身知识判断；改分覆盖丢弃旧值，无历史。

### 多文件职责分工

`Owner`（star_rating_service.py）拥有星级提交用例、upsert 语义与 Langfuse 上报编排。其余分工：manager.py 与 storage_migration.py 拥有新表迁移与版本推进；star_rating_repository.py 拥有持久化查询；chat_router.py 拥有打星路由接线与权限依赖；dashboard_service/dashboard_repository 拥有列表装配、统计与导出 JSON 组装；AgentChatComponent.vue 与 RefsComponent.vue 拥有问答页入口；StarRatingModalComponent.vue 与 DashboardView.vue 拥有后台展示与导出交互。

## 替代方案

| 方案 | 取舍 |
| --- | --- |
| 星级并入现有 `message_feedbacks` 表 / 反馈列表加星级列 | 用户裁决两模块完全独立、点赞零改动；合并需动现有表约束（rating 非空）与列表查询主体，不采用 |
| 后台列表以"消息"为主体合并三类反馈信号 | 数据不漏但重构现有反馈查询与展示；独立模块语义下无必要，不采用 |
| 现有反馈弹窗内加 tab 切换 | 物理上仍耦合一个组件，与"完全独立"裁决不符；改为独立卡片 + 独立弹窗 |
| 系统内自动调用评估模型形成闭环 | 用户裁决评估在系统外人工进行，系统只负责导出数据，不引入评估模型依赖 |
| 只导出问题/回答/星级/备注基础字段 | 无法支撑根因归因（看不到当次检索依据），升级为带 retrieved_context 与 web_sources |
| 附带会话历史（前 3 轮） | 多轮追问场景问题可能不完整，用户接受该残留限制，第一版不做 |
| 保留打分历史 | 已确认"可修改覆盖只留最新"，留历史属过度设计 |
| 时间范围筛选 | 用户裁决第一版只按星级筛，后续需要再加 |
| 全量导出 | 改为跟随筛选 + 5000 条上限，防止内存与文件体积失控 |
| 导出 JSON 预留评估结果字段位 | 评估结果处理在系统外，系统不解析不回流，预留位属无效表面 |
| 走 `ensure_business_schema` 幂等建表不升版本 | storage_migration 业务域 gate `{None,2,7}` 不含存量环境的 9，永不执行，新表缺失导致 `/history` 全站 500；改为升版本 v9→v10 |
| SELECT...FOR UPDATE 先查后写 upsert | SELECT 对不存在的行不加锁，并发首评一方撞唯一约束 500；改用 `on_conflict_do_update` 原子 upsert |
| 检索依据按被打星消息的 message_id 查 ToolCall | ToolCall 挂在发起调用的 AI 行（常规为 model_audit 行），被打星最终行无 tool_calls，常规场景导出必为空；改为按 Run 粒度取整轮 |
| 写入时钟用 SQL `now()` | PG 容器 TZ=Asia/Shanghai，now() 转 naive 为 UTC+8，与 utc_now_naive 写入的 created_at 偏 8 小时；统一 Python 时钟 |
| 星级入口挂消息级 RefsComponent 实例 | showMsgRefs 白名单不含 sources 语义且与底部实例并存，会造成双排星；入口只挂底部权威操作条 |

## 验收标准

以下验收均为 `Not run`。按[验证规范](../../testing-guidelines.md)与 [AGENTS.md](../../../../AGENTS.md)，API/权限/持久化改动最低证据为真实 HTTP integration；unit 从最小相关集合开始。证据矩阵取得真实结果后收敛决策状态为 implemented。

| 验收主张 | 失败面 | 语义 Owner | 直接证据 / 命令 | 负向案例 | 当前结果 |
| --- | --- | --- | --- | --- | --- |
| 存量库迁移后历史可用 | gate 未扩展、迁移遗漏、运行期 500 | storage_migration.py、manager.py | business=9 真实库跑 migrator：版本记 10 且表存在，随后打开会话历史 200 | 不跑 migrator 直接启动新代码 → require_current_schema 拒绝启动（fail-fast） | Not run |
| 打星落库：1~5 星 + 备注写入，返回记录含 stars/comment/updated_at | 字段校验缺失、越界值入库 | star_rating_service.py | 真实 HTTP POST 合法值，数据库回读一致 | stars=0/6/非整数被 422 拒绝且不落库 | Not run |
| 可修改覆盖：重复打分更新同一行，updated_at 刷新，无第二行 | 重复插入、旧值残留、并发首评 500 | star_rating_repository.py | 同一用户同消息连打两次，回读仅一行且为新值 | 并发双终端同时 curl 首评 → 两方均 200、回读仅一行（无 IntegrityError） | Not run |
| 写入时钟一致 | updated_at 与 created_at 偏 8 小时 | star_rating_repository.py | 改分后 SELECT created_at, updated_at → 差值为真实间隔 | SQL now() 路径（TZ=Asia/Shanghai）不出现 | Not run |
| 权限与可评对象：仅会话主人可打星；user/audit 消息 404；deleted/subagent 会话 403 | 越权评价、给不可评对象落库 | chat_router.py、star_rating_service.py | 用户 B 对用户 A 会话消息打星断言 403；给 role='user' 消息打星断言 404；已删除会话消息打星断言 403 | 会话主人正常通过 | Not run |
| Langfuse 上报：trace 存在时上报 star_rating score，失败不阻塞 | 上报异常打断提交、静默吞掉本地落库 | star_rating_service.py | 断网/伪造 trace 下提交仍 200 且本地落库，日志含上报失败记录 | 正常 trace 时 Langfuse 侧出现 star_rating score | Not run |
| 刷新回显：重进会话后星级与备注正确显示 | 回显接口缺失、错误关联他人记录 | star_rating_service.py、RefsComponent.vue | 打星后刷新页面，操作条显示已打星级与备注 | 只显示本人记录，不串其他用户；消息级实例不渲染星级（入口唯一） | Not run |
| 后台列表与统计：星级筛选生效，卡片显示总数与平均分 | 筛选参数被忽略、subagent/deleted 泄漏进列表 | dashboard_service.py、StarRatingModalComponent.vue | 分别筛 1 星与 5 星核对返回集；卡片数字与列表一致 | 点赞/点踩记录不出现在星级列表（模块独立）；列表排序按 updated_at，改分记录上浮 | Not run |
| 导出跟随筛选且上限生效 | 全量导出、超限未拦截 | dashboard_service.py | 筛 2 星导出仅含 2 星记录；构造 >5000 条断言 400 中文提示 | 文件名含时间戳；export_info.filter 与请求参数一致 | Not run |
| 导出 JSON 字段完整：question 为同会话前一条用户消息、retrieved_context ≤10 条且单片段 ≤2000 字符、web_sources 正确、含 updated_at、无点赞信号 | question 关联错行（含回溯到排队/取消消息）、截断失效、检索依据为空、混入 thumb 信号 | dashboard_service.py、messageProcessor 解析口径 | 用含 query_kb 工具调用的真实多步回答打星导出并逐字段核对 | retrieved_context 非空（按 Run 粒度取整轮）；无工具调用记录 retrieved_context=[] | Not run |
| 点赞模块零回归 | 现有反馈提交/列表/统计被改动破坏 | feedback_service.py、FeedbackModalComponent.vue | 回归现有点赞、点踩、后台反馈弹窗全流程 | message_feedbacks 表结构与接口契约不变 | Not run |
| 契约与单测门禁通过 | 工程契约漂移 | scripts/verify_engineering_contracts.py | `python3 scripts/verify_engineering_contracts.py`、`python3 -m unittest scripts.test_verify_engineering_contracts`、`docker compose exec api uv run --group test pytest test/unit -m "not slow"` | 新增 guard 均有可复现目标缺陷的负向测试 | Not run |

## 风险

**部署顺序约束**：`BUSINESS_SCHEMA_VERSION` 升至 10 后，新代码要求先跑 storage-migrator 再启动 api/worker（`require_current_schema` 对未迁移库 fail-fast 拒绝启动）；compose 中 migrator 本就先于 api/worker，顺序天然满足，但绕过 compose 的手工部署需自查顺序。导出体积随记录数与片段数增长，上限 5000 条 × 10 片段 × 2000 字符单文件可达数百 MB 量级，极端情况下浏览器下载与后端内存承压，必要时后续加时间维度分批。`retrieved_context` 依赖消息工具调用记录的存量完整性，旧数据或非知识库智能体的纯对话回复无检索依据，该部分记录评估深度退化为"基础字段"水平，导出 JSON 中以空数组如实表达，不做伪装。多轮追问场景 question 为孤立追问文本，评估模型可能误判为"答非所问"，已知情接受。JSON 含用户 uid/username 等用户数据，仅超管可导出，文件外流属管理员责任，系统不做脱敏。Langfuse 上报与现有点赞同源（日本云实例），网络波动时观测缺口，不影响本地数据。星级与点赞是两套独立口径，后台两入口并排展示可能诱发跨模块对比误读，卡片文案不暗示两者相关。评分心理（用户报复性打 1 星或习惯性 5 星）不做防抖与异常检测，评估侧由系统外模型结合备注自行判读。实现前需重新核对工作区并行改动，本提案不构成已完成行为。
