# 结构化失败标记入库失败并经继续入库接续

状态：proposed
类型：feature
Owner：backend/package/yuxi/repositories/knowledge_structure_repository.py

## 问题

Paper 策略 PDF 入库（分块与向量化）成功后，同一事务把文件发布为 `indexed` 并创建 `knowledge_structure` 任务意图；实验卡片抽取失败时只把 `knowledge_structure_revisions` 行记为 `failed`，文件行保持 `indexed`。文件列表对 `indexed` 显示「已入库」，管理者完全看不到结构化已失败；唯一补救入口藏在文件详情的实验卡片面板。此外从文件列表「重试入库」重跑入库后，新结构化意图不带批次复用参数，已保存的抽取批次被丢弃、从头重新抽取。

## 提案

结构化失败或被取消时，在 Task failure 事务内同步把文件行落为 `error_indexing`，让既有列表红牌、「重试入库」按钮和批量待入库扫描（`parsed` + `error_indexing`）直接复用；重试入库后的结构化意图仅在输入完全兼容时继承上一版已保存批次，不兼容时全新抽取，worker 对残余指纹漂移兜底转全新重跑而不是再次失败。结构化成功的文件保持 `indexed` 不变。

### 实现方案

| 模块 | 改动 | 职责 |
|---|---|---|
| `backend/package/yuxi/repositories/knowledge_structure_repository.py` | `finish_failure` 在 revision 置 `failed`/`cancelled` 的同一事务内更新文件行：`status=error_indexing`，错误前缀区分「结构化失败」与「结构化已取消」。任一守卫不满足即静默返回，状态原因一律不抛出：revision 存在且 pending；文件行存在且状态为 `indexed`/`done` **或 `error_indexing` 且错误带前缀（续跑再失败时刷新错误信息）**；`markdown_file` 与 revision 一致；失败 revision 是 `latest`（旧任务迟到失败不改写新版本状态）。锁序沿用调用方 Task 行锁 → 文件行锁，先 `FOR UPDATE` 再查 latest。错误前缀同时是「纯结构化失败」的判据：`require_input` 对该状态放行（仅此函数单点，覆盖 worker 读取、`save_result` 与 `finish_success` 三个调用方）；`finish_success` 在同事务把前缀匹配的 `error_indexing` 恢复为 `indexed` 并清错误信息（利用已持文件行锁，窄守卫不动其余状态） | 失败可见性与状态恢复的语义 Owner |
| `backend/package/yuxi/services/knowledge_structure_service.py` | `_create_structure_intent` 先判定继承资格再写 payload：仅当上一版存在且为 `failed`/`cancelled`、同 `source_sha256`、同 `markdown_file`、同 prompt/schema 版本且模型兼容时才携带 `reuse_batches` 与 `resume_from_revision_id`——模型兼容语义：库未配置入库模型时沿用 `resume_input` 固定的实际模型并写入新 revision；库显式配置了不同的入库模型即视为换模型，放弃批次、按库模型全新抽取；无固定模型时要求 `model_spec` 与 `parse_assets_file` 一致。资格不足或首次入库（无上一版）全新抽取；`run_knowledge_structure` 对继承路径的 `resume_input` 指纹漂移（分块配置、附属数据变化）清空批次转全新重跑并记录日志，不再抛 `StructureConflictError` | 重试入库后的接续 Owner；面板「继续结构化」按已固定模型续跑，抽取规则变化由 `retry_experiment_cards` 前置校验给出明确错误 |
| `web/src/components/FileDetailModal.vue`、`web/src/components/knowledge/ExperimentCardsPanel.vue`、`web/src/utils/knowledge_file_policy.js` | 文件详情把 `file.status` 传入实验卡片面板；面板按 `read_experiment_cards` 新增的 `structure_only_resume` 标志分流：纯结构化失败（分块与向量完好）显示「可直接继续结构化」文案与续跑入口，入库环节失败维持「请在文件列表重试入库」引导；`CHUNK_PREVIEW_STATUSES` 增加 `error_indexing`，对齐详情弹窗既有的 `has-indexes` 判断；`retry_experiment_cards`/`restructure_experiment_cards` 对前缀匹配的 `error_indexing` 放行（409 文案仅对真入库失败保留） | 列表红牌、「重试入库」按钮与批量待入库扫描均为既有事实，不改语义；入库环节失败的文件 chunk 可能不完整，面板续跑入口保持关闭 |
| `docs/intro/knowledge-base.md`、`docs/mechanisms/knowledge-base.md` | 状态机补 `indexed --> error_indexing: 结构化失败或取消`；`error_indexing` 含义扩展为「分块、嵌入、存储失败或结构化失败」；同步改写机制文档「`indexed` 只表示原文可检索」「失败后到实验卡片点继续结构化」「重新入库从头抽取」及 intro 状态表与实验卡片段 | 机制文档拥有状态机当前事实 |

主链路：结构化任务失败 → `fail_knowledge_structure` → `finish_failure`（同事务落文件 `error_indexing`）→ 列表显示「重试入库」→ 重试入库重跑分块与向量化 → `finish_index_with_structure` 同事务创建新结构化意图（输入兼容时在意图创建阶段把上一版 `resume_input` 与 `stage_results` 复制进新 revision）→ worker 校验冻结输入后只补缺失批次，输入不兼容则全新抽取。chunk 与向量数据全程不动，只改状态与错误信息；实现完成后把本记录移入 `implemented/` 并改写为当前事实。

## 替代方案

- 新增独立状态 `error_structure`：语义更精确，但文件列表状态集合、批量待入库扫描、统计口径、前端状态映射与筛选全都要新增分支，而管理者关心的动作与「重试入库」完全相同，新状态不带来新信息。拒绝。
- 保持 `indexed`，只在文件详情或实验卡片面板加警示：实现最小，但失败可见性仍依赖管理者点开详情，批量续跑入口依然扫不到该文件。拒绝。
- 结构化失败时回滚 chunk 与向量、落回 `parsed`：让「重试入库」字面成立，但要删除已写入的向量与统计再重建，浪费且引入新的失败面；原文索引成功是既成事实，不应被结构化失败撤销。拒绝。

## 验收标准

| 验收主张 | 失败面 | 语义 Owner | 直接证据 / 命令 | 负向案例 | 当前结果 |
|---|---|---|---|---|---|
| 结构化失败后文件为 `error_indexing` 且错误信息以「结构化失败」开头 | failure 事务只记 revision、文件仍 `indexed` 假成功 | backend/package/yuxi/repositories/knowledge_structure_repository.py | 部署电脑配置必败抽取模型后对 paper 文件入库，回读 `knowledge_files.status` 与 `error_message` | 抽取全部成功的同批文件应保持 `indexed` 且无「结构化失败」信息 | Not run |
| 重试入库后结构化只补失败批次 | 复用参数未生效、已保存批次被丢弃从头抽取 | backend/package/yuxi/services/knowledge_structure_service.py | 修复模型后点「重试入库」，任务日志与新版 revision 显示继承批次数大于 0 且总调用批次少于全量 | 重入库前修改正文使指纹变化后应全新生成、不继承旧批次 | Not run |
| 结构化成功文件保持 `indexed` | 成功路径被误标为失败 | backend/package/yuxi/services/knowledge_structure_service.py | 正常入库并等结构化成功，回读文件状态为 `indexed` | 失败文件不应出现在「已入库」筛选结果中 | Not run |
| 取消结构化同样落入可接续失败态 | 取消被视为正常结束、列表回到「已入库」 | backend/package/yuxi/repositories/knowledge_structure_repository.py | 对进行中的结构化任务执行取消后回读文件状态为 `error_indexing` | 取消后重试入库应能接续而非清空进度 | Not run |
| 失败期间原文检索仍可用且列表可批量续跑 | 状态变更连带破坏检索或扫描遗漏 | backend/package/yuxi/repositories/knowledge_file_repository.py | 对 `error_indexing` 文件执行检索测试命中原文片段；批量待入库列表包含该文件 | 「已入库」统计在失败期间不应包含该文件 | Not run |
| 首次 Paper 入库（无历史版本）正常落 `indexed` 并创建结构化意图 | 继承资格判定前解引用空 `previous` 崩溃 | backend/package/yuxi/services/knowledge_structure_service.py | 新上传 paper PDF 首次入库，回读状态 `indexed` 且结构化任务排队 | 同一文件第二次重新入库仍应成功且批次兼容时继承 | Not run |
| 旧任务迟到失败不改写新版本状态 | 守卫只看文件状态、误伤排队中的新意图 | backend/package/yuxi/repositories/knowledge_structure_repository.py | 结构化运行中触发重新入库，等旧任务失败后回读文件状态仍为 `indexed` 或新版本终态 | 新任务自身失败时仍应正确落 `error_indexing` | Not run |
| 模型或抽取规则变化后重试入库全新抽取而非失败循环 | 继承缺少兼容校验、每轮重嵌入后再失败 | backend/package/yuxi/services/knowledge_structure_service.py | 用指定模型重新结构化失败后重试入库，新 revision 无 `resume_input` 且任务成功 | 模型未变时仍应继承且复用批次数大于 0 | Not run |
| 库未配入库模型（系统默认回落）时两条路径均继承批次 | 继承以库模型字段比较、恒不等导致接续静默失效 | backend/package/yuxi/services/knowledge_structure_service.py | 知识库不配入库模型、由系统默认模型抽取失败后，面板「继续结构化」与重试入库的新 revision 均含 `resume_input` 且复用批次数大于 0 | 库显式配置不同模型时不应沿用固定模型 | Not run |
| 库显式配置不同入库模型后重试入库按库模型全新抽取 | 换模型后仍沿用旧固定模型续跑 | backend/package/yuxi/services/knowledge_structure_service.py | 结构化失败后把库入库模型改为另一可用模型再重试入库，新任务使用库新模型且复用批次数为 0 | 库模型与固定模型一致或库未配模型时仍应继承 | Not run |
| 取消的前缀与失败可区分 | 取消被标为失败、误导重试范围 | backend/package/yuxi/repositories/knowledge_structure_repository.py | 取消排队中的结构化任务，回读错误信息以「结构化已取消」开头 | 超时或抽取失败应以「结构化失败」开头 | Not run |
| 面板不再提供死路入口 | 409 文案误导且与列表红牌矛盾 | web/src/components/knowledge/ExperimentCardsPanel.vue | 对入库环节失败的 `error_indexing` 文件打开实验卡片，无重试按钮且显示列表引导 | `indexed` 文件的面板重试仍可用 | Not run |
| 纯结构化失败文件面板续跑成功后文件回 `indexed` 且草稿可审核保存 | 续跑成功后状态仍说谎、审核链 409 | backend/package/yuxi/repositories/knowledge_structure_repository.py | 对结构化失败的 `error_indexing` 文件面板续跑至成功，回读文件 `indexed`、错误信息已清，审核保存成功 | 入库环节失败文件续跑仍 409、文件状态不变 | Not run |
| 续跑再失败或取消时文件错误信息刷新且仍可再续 | 错误信息停留在旧原因误导排查 | backend/package/yuxi/repositories/knowledge_structure_repository.py | 续跑再次失败/取消后回读文件 `error_message` 为新前缀信息 | 正常 `indexed` 文件的结构化失败不受新守卫影响 | Not run |
| 续跑期间重试入库抢占后旧续跑失效、新意图正常 | 抢占后旧任务写回冲突状态 | backend/package/yuxi/services/knowledge_structure_service.py | 面板续跑中点列表重试入库，旧任务失败收敛、入库完成、新结构化意图继承批次 | 无并发入库时续跑正常完成 | Not run |

本机不启动 PostgreSQL、Milvus、OCR 或模型环境；上述主张由部署电脑按命令列运行级验证，本机仅完成静态审阅与契约校验，未运行项如实记录 `Not run`。

## 风险

- `indexed` 语义变化：结构化失败期间知识库「已入库」统计少计该文件，检索测试仍能命中其原文（检索不过滤文件状态）；文档需说明该窗口期口径。
- `error_indexing` 含义扩展后，错误前缀区分「结构化失败」与「结构化已取消」；文件列表与详情弹窗当前不渲染 `error_indexing` 的错误信息，失败环节需经任务中心、实验卡片面板或数据库查询确认，本次不新增渲染位。
- 项目已移除自动化测试套件，本变更无负向回归测试兜底，依赖运行级验证与独立 Review；回归路径见验收矩阵。
- 重新入库会重跑分块与向量化（即使结构化批次可复用），多次失败重试会产生重复嵌入用量；现有用量统计按环节记录，可观察。
