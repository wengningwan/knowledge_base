# 工程信任系统

Yuxi 把 Agent 或开发者提交的实现视为待证伪候选。完成状态需要明确 Owner、真实系统事实、与风险匹配的 oracle、只读 gate 和可问责语义 Review 共同证明。提交者自述、测试数量和一次手工演示不能单独形成完成证据。

从请求、提案、实现、证据到收敛的日常顺序由 [Yuxi Spec Loop](./spec-loop.md) 维护；本页只拥有信任闭环与证据等级。

## 权威模型：主张在语义 Owner 处闭合

Yuxi 不维护可独立编辑的中央 risk/claim inventory，也不要求 claim ID。中央清单会复制源码、数据约束和验证记录已经拥有的事实，最终形成需要人工同步的第二真相。

一个重要工程主张由最接近行为的语义 Owner 拥有，并在该 Owner 周围形成可追踪闭环：

| 闭环部分 | 当前权威 |
|---|---|
| 意图与外部结果 | owning 用户/协议文档、API 契约或决策记录中的问题与决定 |
| 状态与副作用 | 实际写入代码、repository、数据约束及明确的 commit/publication 边界 |
| 独立 oracle | 最接近风险、且有独立预期的人工操作、最终状态回读或真实探针 |
| 负向案例 | 可人工复现目标缺陷或非法状态，并核对实际拒绝原因 |
| 执行后果 | 静态检查报告违规，独立 Reviewer 根据验收证据退回不符合要求的变更 |
| 理由与代价 | 对应的 tracked decision record；当前行为仍以语义 Owner 为准 |

这些材料可以分布在各自正确的位置，但必须能从一次变更追踪到同一个行为。改变持久状态、信任边界、长生命周期、权限、公开兼容或模型体验时，PR 直接用自然语言列出受影响主张及其 Owner、观察边界、oracle、负向案例和未验证范围；不得用中央登记完成来替代真实闭环。

## 派生审计投影

`scripts/verify_engineering_contracts.py` 检查决策记录、复盘模板、分层 AGENTS 指令、文档措辞以及路由、前端 API 和工作区路径边界。可用以下命令查看临时审计报告。

```bash
python3 scripts/verify_engineering_contracts.py --report
```

报告由当前仓库内容生成，无需提交或手工维护。静态检查只覆盖可从文件判断的规则。服务层事务、锁与 lease 语义需要在部署环境操作并回读 PostgreSQL 状态。Reviewer 负责判断变更分类、验收预期和证据独立性。

## 证据等级

| 证据 | 证明什么 | 不能替代什么 |
|---|---|---|
| 静态检查 | 引用、部分架构边界、代码风格和构建配置 | 真实 HTTP、数据库、worker 或浏览器语义 |
| 人工链路验证 | 实际操作、最终状态、文件/对象与页面结果 | 未执行的边界、并发和外部服务场景 |
| 真实 provider 操作 | 模型或外部服务的现实行为 | 所有供应商、配额或故障场景 |
| 独立语义 Review | 目标、取舍、Owner、复杂度和证据可信度 | 程序运行与最终事实回读 |

项目不保留自动化测试套件。每个 guard 记录可人工复现的负向案例和预期拒绝原因。预期结果由 Reviewer 独立核对；缺少运行证据时写 Not run，不把静态审查或一次完成提示当作业务通过。历史测试结果的适用边界见[验证规范](./testing-guidelines.md)。

## 决策记忆

[decisions/](./decisions/README.md) 保存代码和当前文档无法表达的问题、why、替代方案、代价与验证。它不保存 Agent 推理流水账、Review 过程或迁移 checklist。`implemented/` 是当前决定，`proposed/` 与 `rejected/` 不构成运行时权威，`archived/` 是冻结历史。

普通代码注释和正式文档仍只描述当前行为、Owner、失败、时序和安全用法；不要把 decision rationale 复制到多个位置。

## Gate 的运行与维护

```bash
python3 scripts/verify_engineering_contracts.py
```

工程契约检查保持只读，失败时指出具体文件与原因。检查规则和验收预期的变更按生产代码审查。实际业务行为按[验证规范](./testing-guidelines.md)在部署电脑核对。

运行时当前事实属于 `ARCHITECTURE.md`、对应代码 Owner 与真实运行结果；本页不复制 readiness、Run 或 checkpoint 契约。相关非显然取舍保存在 [工程决策记录](./decisions/README.md) 的聚焦 implemented records 中，审计时从这些局部 Owner 派生，不维护另一份手工状态表。

## 事故反馈

只有已经逃逸且达到项目复盘门槛的高影响缺陷才形成正式 [postmortem](./postmortems/README.md)。每个符合门槛的事故有 Owner，说明真实影响、因果链、为什么既有安全网漏过，以及新增或修正的 reproducer、oracle、gate、decision 或 standing order。学习需要主动实现和 Review，不会自动发生；普通缺陷仍保留与风险相称的回归证据，但不强制制造事故文档。
