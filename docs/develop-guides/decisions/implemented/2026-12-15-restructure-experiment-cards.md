# 文件级重新结构化：解耦实验卡片与入库操作

状态：implemented
类型：feature
Owner：backend/package/yuxi/services/knowledge_structure_service.py

## 问题

实验卡片结构化只能由 paper 预设入库顺带触发，或对 failed/cancelled 版本用固定知识库入库模型重试（`retry_experiment_cards`）。无法对已成功入库的文档独立发起结构化，也无法选择模型；重新提取的唯一途径是完整重新入库（重新解析 + 重新向量化），成本高且与目标无关。入口模型校验若只查存在性，embedding/rerank 模型会在 worker 端可预测失败并顶替面板好草稿。

## 决策

新增入口契约 `POST /knowledge/databases/{kb_id}/documents/{doc_id}/experiment-cards/structure`（知识库 MANAGE 权限）：钉住当前正文指纹 + 显式选择 chat 模型，对 `{indexed, done}` 的 PDF 论文分块文档创建全新结构化任务（`reuse_batches=false`）。执行引擎零改动：复用 `_create_structure_intent`、`_publish_structure_task`、`run_knowledge_structure`、`extract_paper_record` 与 Task 终态收敛；进度与取消复用任务中心和实验卡片面板既有机制。新 revision 成为 latest 后自动取代旧 draft；旧版本数据保留（模型用量审计依赖），人工审核不继承（替换提示按用户要求移除，界面无前置警告）。进行中的结构化任务阻止新提交（后端 409 兜底）。前端在文件操作列增加"重新结构化"按钮与模型选择弹窗。retry 端点原样保留，两者是独立契约。

### 实现方案

- `backend/package/yuxi/services/knowledge_structure_service.py`：`restructure_experiment_cards` 校验编排——模型非空且 `model_type == "chat"`（Redis 模型缓存只读，镜像 worker `_require_chat_model_info` 契约）→ 文档锁 + `require_file(MANAGE, lock=True)` → PDF/`{indexed, done}` → latest pending 409 → `has_paper_chunks` → 正文指纹 → 复用 intent/publish，成功路径一条 info 日志；`read_experiment_cards` 的 `not_generated` 分支经 `_not_generated_source_sha256` 防御性补当前正文指纹（MinIO 读取失败返回空，面板展示不变）。
- `backend/package/yuxi/repositories/knowledge_structure_repository.py`：只读 `has_paper_chunks`（`LIMIT 1` 查询，与 EXISTS 等价：kb_id/file_id + `jsonb_typeof = 'object'` + `->>'chunk_preset_id' = 'paper'` + `->>'source_sha256'` 相等，与 worker 分块收集逐字段对齐）。
- `backend/server/routers/knowledge_router.py`：`RestructureExperimentCardsRequest`（sha 64 位十六进制 + model_spec ≤512）与薄路由，异常映射与 retry 端点同构（404/409/403/400，422 由请求模型产生）。
- 前端：`knowledge_file_policy.js` 的 `canRestructureFile`（PDF + indexed/done，与后端 `_is_pdf_file` 同口径）；`knowledge_api.js` 的 `restructureExperimentCards`；新组件 `RestructureExperimentModal.vue`（ModelSelectorComponent chat 预填必选 + 提交 loading 防重复）；`FileTable.vue` 操作列按钮 + 两段式点击编排（可选链读预设，仅明确非 paper 阻断；快照 pending/running/stale 阻断，not_generated 进弹窗）+ 弹窗挂载。

## 替代方案

- 扩展 retry 端点加可选 `model_spec` 并放宽状态白名单：拒绝——"重试失败"与"重新生成"是两个契约，合并后语义稀释、改变既有失败重试路径的校验行为，回归面扩大。
- 历史文件指纹经 `getDocumentContent` 获取（后端零改动）：拒绝——全量正文 + 全部分块载荷只为取一个摘要；改为在 `not_generated` 分支直接补指纹，响应口径与其余分支统一。
- 人工审核随新版本迁移：拒绝——跨模型输出的 record_id/canonical_id 无法对应，合并逻辑复杂且易错；改为覆盖，旧版本数据保留在系统中可追溯。

## 后果

- 已入库论文文档可独立发起全新结构化并自选模型；历史无 revision 文件走同一入口，不再被迫完整重新入库。
- 重新结构化覆盖当前结果：旧 draft 的人工审核/参数编辑不再展示（界面无回看入口），数据保留在旧 revision 行并由模型用量面板列为"更早的结构化版本"。
- 接受的竞态：提交后百毫秒内新入库完成会以更新的 revision 顶替手动任务（费用作废、失败原因可见、可再次提交）；跨进程时钟偏差可致 latest 排序误判（任务立即失败，再次提交自愈；多主机部署要求 NTP 同步）。
- `not_generated` 分支新增一次 MinIO 读取（面板打开/按钮点击路径，无轮询放大）；Redis 模型缓存不可用时合法模型也会 400，与 worker 侧既有降级语义一致。
- 进行中的结构化任务需等待完成或取消后才能重新提交（决策 2 的阻止语义）。

## 验证

静态与可运行检查（本机，2026-12-15）：

- `py_compile` 三个后端改动文件：通过。
- `ruff check`（0.16.4，与 uv.lock 锁定一致）：新增代码零违规；三个改动文件含 12 个既有行 E501（`--select E501` 显式核对，均不在本次新增行，按规范不顺手清理）。
- `ruff format --check`：未执行全量格式化——65 个含未改动文件会被重排，系项目格式基线早于 ruff 0.16 格式风格（版本本身一致，非版本漂移），避免越界改动，留待基线统一重刷。
- `verify_engineering_contracts.py`：报 76 个问题，全部为本次改动前的既有记录/文件问题（旧决策记录格式、`web/src/utils/document_parse_state.js:141` 的 /api 路径）；本记录与本次改动文件零新增错误。
- `web lint:check`：报 10 个既有错误，全部位于未改动的 `CanonicalExperimentWorkspace.vue`；新组件与 FileTable 改动零 lint 错误。
- `pytest test/unit` 收集 0 项、`scripts.test_verify_engineering_contracts` 模块不存在：均系自动化测试按 [移除决定](./2026-11-04-remove-project-test-suites.md) 清理后的预期状态，相关门禁命令已过时；当前验证遵循 [验证规范](../../testing-guidelines.md) 的人工验证观察边界。
- 容器挂载核验：api 容器内可见三处后端新代码。

待部署电脑完成的人工验证（真实 HTTP + SQL 回读 + 真实页面）：

- 权限：read-only 身份 POST → 403。
- 并发：pending 中二次提交 → 409 且 revisions/tasks 无新行。
- 状态/PDF：非 indexed → 409；非 PDF → 400；failed/cancelled 文件 → 409。
- 分块：无 paper 分块（同 sha）→ 400。
- 模型：embedding/rerank spec → 400 且两表无新行；不存在的 model_spec → 400。
- 指纹：篡改 source_sha256 → 409；review-confirmations 同步正文后提交 → 409。
- 正向：draft 换模型重跑 → 回读确认 latest/所选模型/旧版本保留；status=done 文件允许提交（对照 retry 拒绝 done）。
- 历史文件：无 revision 的 paper PDF → 弹窗提交 → 新 revision 为 latest。
- 前端：按钮可见性（PDF/非 PDF、indexed/解析中）、弹窗浅/深色、预填、错误文案、提交后进度到新结果、旧审核不再展示、basic 降级无 TypeError。
