# 已入库状态延迟到结构化收敛

状态：implemented
类型：feature
Owner：backend/package/yuxi/repositories/knowledge_structure_repository.py

## 问题

Paper 策略文件入库（分块与向量化）完成时，[结构化失败标记入库失败](2026-12-22-structure-failure-marks-indexing.md)之前的设计在同一事务把文件发布为 `indexed` 并创建结构化任务意图；实验卡片抽取耗时长且常失败，失败时 `finish_failure` 把文件从 `indexed` 改写为 `error_indexing`。用户看到的时间线是：点入库后很快显示「已入库」，随后又倒退为「入库失败」——前者让未完成伪装成完成，后者让已完成出现失败，两个感知都矛盾，根源是 `indexed` 置位早于真正耗时的结构化环节。

## 决策

`indexed` 的置位时机从入库完成推迟到结构化收敛，状态单调前进、不再倒退：结构化接管文件终态期间文件保持 `indexing`（列表显示「入库中」），成功由 `finish_success` 置 `indexed`，失败或取消由 `finish_failure` 落 `error_indexing`（沿用既有「重试入库」接续与批次继承口径）。

### 实现方案

| 模块 | 改动 | 职责 |
|---|---|---|
| `backend/package/yuxi/services/knowledge_structure_service.py` | `finish_index_with_structure` 在入库完成事务内判定结构化接管：新建意图或已有同输入 pending revision 时把文件保持 `indexing`；非 PDF 无结构化环节维持 `indexed` | 入库完成时文件终态归属的 Owner |
| `backend/package/yuxi/repositories/knowledge_structure_repository.py` | `_index_pending_structure` 定义「入库已完成（processing 身份为空）、结构化未收敛的 indexing」；`require_input` 放行该状态供 worker 执行；`finish_success` 同事务把该状态（或前缀匹配的 `error_indexing`）置为 `indexed` 并清错误；`finish_failure` 把该状态落为 `error_indexing` | 结构化期间文件状态收敛的语义 Owner |
| `backend/package/yuxi/services/document_model_usage_service.py` | embedding 视图的 running 判断加记录终态条件：结构化阶段的 indexing 不把已完成的向量化显示为进行中 | 用量面板展示口径 |
| `web/src/components/FileDetailModal.vue`、`web/src/components/knowledge/ExperimentCardsPanel.vue` | 详情弹窗实验卡片页签在 `indexing` 也开放以跟踪抽取进度；面板状态文案去掉「原文已入库」前缀，改为说明入库完成后的状态变化 | 入库中期间的结构化进度可见性 |

主链路：入库向量化完成 → `finish_index`（processing 身份清空，状态保持 `indexing`）→ 结构化任务执行（`require_input` 放行 indexing）→ 成功置 `indexed` / 失败或取消落 `error_indexing` → 「重试入库」接续。入库任务仍在跑时（processing 身份非空）结构化终态不写文件行，排除重新入库期间旧任务抢写状态的竞态；存量旧数据（`indexed` + pending 结构化）的任务终态钩子行为不变，无需迁移。

连带口径（排查确认后维持不变）：检索不读文件状态，索引写入完成即可命中；「已入库」统计、`INDEXED_STATS_STATUSES` 与列表筛选在结构化期间少计该文件（未完成不算完成即本次目的）；分块预览、下载、参数编辑、正文校对、重新入库与删除在 `indexing` 期间保持既有关闭状态；前端列表经 `ensureAutoRefreshForProcessing` 对 `indexing` 持续轮询，收敛后状态自动刷新；非 paper preset 文件不走本链路，入库完成即 `indexed`。

## 替代方案

- 保持 `indexed` 语义，结构化进度用独立徽标展示：多一个展示面，且「已入库 → 入库失败」的状态倒退依旧存在。拒绝。
- `indexing` 期间屏蔽该文件的问答检索：语义最严格，但向量已可用而强行不可检索，要动检索链路且收益低。按产品口径维持检索可用。拒绝。
- 拆分「入库中 / 结构化中」两个状态：新状态需要列表、筛选、统计、前端映射与批量扫描的全量新分支，而管理者可执行的动作完全相同（等待或失败后重试）。拒绝。

## 后果

- 文件在「入库中」停留的时间从秒级延长到结构化全程（分钟级），期间不出现在「已入库」统计与筛选、不可删除、不可再入库——这是本次要的语义，代价是管理员需通过详情弹窗实验卡片页签或用量面板观察结构化进度。
- 机制文档状态机删除 `indexed --> error_indexing` 边，`error_indexing` 仅从 `indexing` 或重试路径进入；`indexed` 含义收紧为「结构化已收敛」。
- 非论文文件（非 paper preset 或非 PDF）入库完成即 `indexed`，无中间等待。

## 验证

| 验收主张 | 失败面 | 语义 Owner | 直接证据 / 命令 | 负向案例 | 当前结果 |
|---|---|---|---|---|---|
| paper 文件入库完成后保持 `indexing`，不再立即置 `indexed` | 状态仍过早翻绿伪装完成 | backend/package/yuxi/services/knowledge_structure_service.py | 部署环境对 paper PDF 提交入库，向量化完成后回读 `knowledge_files.status` 为 `indexing` | 非 paper preset 文件入库完成应直接 `indexed` | Passed |
| 结构化成功后文件置 `indexed` 且错误信息为空 | 成功路径漏写终态、文件永远入库中 | backend/package/yuxi/repositories/knowledge_structure_repository.py | 等结构化任务成功后回读文件状态为 `indexed`、`error_message` 为空 | 手动重新结构化时已终态文件不应被改写 | Passed |
| 结构化失败或取消后文件从 `indexing` 落 `error_indexing` 且带前缀 | 失败不可见或前缀丢失破坏续跑判据 | backend/package/yuxi/repositories/knowledge_structure_repository.py | 库模型改为必败值后重新入库，回读状态为 `error_indexing` 且错误以「结构化失败」开头（UTF-8 hex 逐字节比对） | 取消场景错误应以「结构化已取消」开头 | Passed |
| 全程状态不出现「已入库 → 入库失败」倒退 | 状态机仍存在倒退边 | backend/package/yuxi/repositories/knowledge_structure_repository.py | 成功链路 12 秒间隔采样 18 分钟、失败链路 20 秒间隔采样至终态，均无 `indexed` 中间态或回落 | 存量 `indexed` 文件的 pending 任务失败仍应落 `error_indexing`（旧钩子行为不变） | Passed |
| 入库任务运行中旧结构化任务终态不抢写文件状态 | 重新入库期间旧任务把 `indexing` 改成终态、入库任务认领校验失败 | backend/package/yuxi/repositories/knowledge_structure_repository.py | 结构化 pending 期间对 `indexed` 文件重新入库，回读旧任务以冲突失败收敛、入库与结构化最终正常完成 | 无并发入库时结构化终态正常写入 | Not run |
| 结构化期间问答检索仍可用 | 状态门槛误伤检索主链路 | backend/package/yuxi/knowledge/implementations/milvus.py | 文件 `indexing`（结构化 pending）时对库执行 aquery，返回 10 条命中且包含目标文件 | 文件终态后检索不回归 | Passed |
| 用量面板与详情页签在入库中期间展示正确 | 向量化被显示为进行中或实验卡片页签不可见 | backend/package/yuxi/services/document_model_usage_service.py | 结构化运行时打开用量页签：embedding 显示 completed、experiments 页签可见且面板显示进行中文案 | 非 paper 文件入库中无 experiments 页签噪音不可接受时另行收敛 | Not run |
| 非论文文件入库完成即 `indexed` | 无结构化环节的文件被卡在入库中 | backend/package/yuxi/services/knowledge_structure_service.py | 非 paper preset 走 milvus 入库 else 分支，`update_fields_if_status` 直接置 `INDEXED`，不进入 `finish_index_with_structure` | paper 文件不得走该捷径 | Inspected |

运行级验证（2026-12-24 本机部署环境）：对同一 paper 文件依次执行成功链路（入库后 `indexing` 持续 18 分钟至结构化收敛 `indexed`，两次独立成功）、失败链路（库模型注入必败值，从 `indexing` 直落 `error_indexing`，错误前缀 hex 精确匹配「结构化失败：」）与恢复链路（恢复模型后重试入库，批次接续至 `indexed` 且错误为空）。`scripts/verify_engineering_contracts.py` 本次改动零新增错误（既有基线 76 项与本次无关）；`scripts.test_verify_engineering_contracts` 在当前仓库无该模块，无法执行。用量页签与详情页签的浏览器渲染验证未执行，如实记录 `Not run`。

旧能力不存在：入库完成事务不再存在「存在结构化接管时直接置 `indexed`」的路径；状态机不再有 `indexed --> error_indexing` 的结构化失败倒退边（[结构化失败标记入库失败](2026-12-22-structure-failure-marks-indexing.md) 引入的旧边随本决定移除）。
重新引入条件：只有当结构化环节被移出入库主链路（例如产品决定实验卡片完全手动触发且不占用文件状态）时，才恢复入库完成即置 `indexed` 的语义。
