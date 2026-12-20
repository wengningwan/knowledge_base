# 默认 Re-Ranker 模型接入运行时实时回落

状态：implemented
类型：feature
Owner：backend/package/yuxi/knowledge/implementations/milvus.py

## 问题

系统配置"默认 Re-Ranker 模型"（`system_options.reranker`）此前没有任何运行时消费方，是孤岛配置，默认设置页面曾如实标注"暂无运行时消费方"。知识库检索启用重排序（`use_reranker=True`）但未指定 `reranker_model` 时直接抛错；检索配置面板的"重排序模型"字段默认值为空串。同时系统内其他全局模型默认（默认对话模型、默认 OCR 引擎、默认入库模型、默认图谱抽取模型）均为"显式指定优先、否则实时回落系统当前值"的模式，reranker 是唯一不一致的 model 字段；Embedding 的创建时固化有向量空间一致性硬约束，reranker 不产生持久化数据，无此约束。

## 决策

`reranker_model` 采用与默认入库模型一致的实时回落语义，**空串与未保存等价，均视为未设置**（历史面板保存会把空串写入 `query_options`）：

1. 查询链路：`use_reranker=True` 且 `reranker_model` 为空（含未保存、保存为空串）时，实时读取 `system_options.reranker` 当前值作为重排序模型；系统默认也为空时维持显式报错，不静默跳过。
2. 检索配置面板：知识库未显式保存 `reranker_model`（含保存为空串）时，面板选中“沿用系统默认”空值选项；已显式保存的非空值永远优先，改系统默认不影响这些库。
3. 默认设置页面描述文字同步改写为实际行为，删除"暂无运行时消费方"标注。
4. 检索配置面板（2026-12-18 追加）：未保存/空串时面板选中"沿用系统默认（当前默认模型名）"空值选项（`manager.get_kb_query_params_config` 注入选项首位，default 置空串），不再把系统默认值注入为具体选中值；避免面板任意保存动作把默认值固化成显式值，并为已固化的库提供恢复跟随的入口。

### 实现方案

| 模块 | 职责 |
|---|---|
| `milvus.py` `aquery` rerank 段 | 查询时空值回落系统默认；这是回落语义的运行时 Owner，notion/dify 等无 reranker 概念的 KB 不受影响 |
| `manager.py` `get_kb_query_params_config` | 面板参数合并处对未保存或空串的 `reranker_model` 注入系统当前值；与既有"已保存值覆盖 default"逻辑同一循环完成 |
| `DefaultModelSettingsSection.vue` | 默认设置页 reranker 字段描述文字与新行为同步 |

失败边界：回落读到的 spec 若供应商未配置，`get_reranker` 失败进入既有 rerank 降级路径（保留向量分数并记录 error 日志）；默认设置页已有的"模型不在可用列表"警示覆盖该前置条件的可发现性。

## 替代方案

保存时拷贝（面板默认值改为系统当前值，用户保存后固化进知识库 `query_options`）：已拒绝。理由：与系统主流实时回落模式不一致；改系统默认后已保存库无法跟随，与用户预期不符；reranker 无数据一致性硬约束，固化没有必要性。该方案下"重置为默认"能力也不存在（`resetToDefaults` 未接 UI），固化库无法批量拉回新默认。

## 后果

- 修改系统默认 Re-Ranker 立即影响所有未显式指定 `reranker_model` 的启用重排序检索；显式保存过的库不受影响。
- 前置条件：默认 spec 必须在模型供应商管理中配置了 rerank 能力，否则回落不可用（可观察：rerank 降级日志 + 默认设置页不可用警示）。
- 原报错信息分支保留，仅当系统默认也为空时触发（fail-closed 语义不变，触发条件收窄）。

## 验证

- 2026-12-18 冒烟（api 容器内真实链路）Passed：`system_options.reranker` 当前值 `w1:BAAI/bge-reranker-v2-m3`；空串库 `kb_blpy9mgqet` 的 `get_kb_query_params_config` 返回 `reranker_model` 默认值 `w1:...`；显式保存库 `kb_qr3f8lfpx1` 面板值保持 `siliconflow-cn:...` 不被覆盖；对 `kb_qr3f8lfpx1` 以 `use_reranker=True, reranker_model=""` 真实检索，日志 `Reranking completed ... with model w1:BAAI/bge-reranker-v2-m3`，返回 3 条含 `rerank_score` 的结果，未触发报错。
- 冒烟发现并修复：既有面板保存把空串写入 `query_options`，首版注入条件 `key in config.query_options` 会把空串当显式保存值而跳过注入；已改为 `saved_value not in (None, "")`（空串与未保存等价），复验通过。
- 2026-12-18 面板"沿用系统默认"改造冒烟 Passed（api 容器真实链路）：空串库 `kb_6i3rkw2kf3` 的 `reranker_model` default 为空串且选项首位为"沿用系统默认（siliconflow-cn:BAAI/bge-reranker-v2-m3）"（实时带当前默认名），共 4 项无重复；显式库 `kb_qr3f8lfpx1`（siliconflow）与 `kb_blpy9mgqet`（w1）default 保持各自保存值且同样拥有沿用选项作为恢复跟随入口；期间系统默认由 w1 变更为 siliconflow（界面真实操作），选项括号值同步反映。
- 2026-12-18 静态检查 Passed：本地 `.venv` 导入 `yuxi.knowledge.manager`/`implementations.milvus` 成功；ruff 0.16.4 改动文件 All checks passed；`git diff --check` 干净。
- 2026-12-18 契约脚本 Not run（存在既有基线失败）：`verify_engineering_contracts.py` 报 76 个与本变更无关的既有问题（旧决策记录格式、`web/src/utils` /api 路径等）；本次新增记录的 Owner 格式错误已修复并确认不再出现。`python -m unittest scripts.test_verify_engineering_contracts` 因该模块在当前工作区不存在无法执行。
- 浏览器端面板显示 Not run：HTTP 层路由为薄壳，面板逻辑已由容器内直调 `get_kb_query_params_config` 覆盖；如需可视确认可在部署后打开任一未启用重排序库的检索配置查看。项目自动化测试套件已按 [移除决定](2026-11-04-remove-project-test-suites.md) 清理，本次不新增。
