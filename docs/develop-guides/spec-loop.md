# Yuxi Spec Loop

Yuxi Spec Loop 把非平凡工程请求从“实现建议”收敛为“可以被反证、审查和长期维护的仓库事实”。它复用现有语义 Owner、decision、验证证据和独立 Review，不建立平行 notes、中央 claim ID 或手工状态清单。

## 适用范围

开始工作时把请求压缩为：可验证目标、非目标、显式假设、任务类型和风险层级。任务类型只使用 `feature`、`bug-fix`、`simplification`、`architecture`、`process`、`testing`。

满足任一条件即为非平凡（substantial）：改变持久状态或事务发布点；改变权限、隔离、外部副作用或公开兼容；改变 Run/worker/队列/恢复等长生命周期；改变模型可见输入；引入抽象、依赖、配置、fallback、状态机或长期维护表面；接受未来可能重开的非显然取舍。非平凡工作必须在实现前创建 tracked `proposed` decision。

局部文案、机械重命名和不改变行为的等价清理可视为 trivial。小而完整、在同一变更中已经生效且没有未来提案阶段的修复，可以直接写 `implemented`，但 PR 必须说明为什么没有需要先裁决的替代方案或风险。是否 trivial 属于语义 Review；不得用 diff 大小、文件数量或静态 heuristic 代替判断。

## 八阶段闭环

### 1. Scope / classify

先写 solution-independent problem：描述失败的外部结果、观察边界和约束，不预设类名、表名或框架。明确 goal、non-goal、assumption、task class、受影响 Owner 与最低证据等级。

### 2. Reconstruct authority

按以下顺序重建当前权威，发现冲突时先确认哪个材料拥有当前事实：

1. 根与子树 `AGENTS.md`、`ARCHITECTURE.md` 和安全不变量；
2. 当前公开契约、真实 provider/registration/composition、持久化与用户入口；
3. 实际验证记录、构建产物和运行时观察；
4. active decision；
5. history、archive、changelog 与 `docs/vibe/` 临时材料。

后序材料不能静默覆盖前序当前事实；history 只解释来源，不证明现在仍成立。

### 3. Propose

调整架构或开发复杂功能（跨多个职责边界或存在关键方案取舍）时，必须在选定方案前进行独立方案评审。同一问题反复修复仍未达标时，先回到这一步再继续修改。其他任务无需额外的方案评审。

1. 由未参与设计的全新 Agent 先只看用户原始需求、后续补充、约束和仓库事实，独立提出可行替代方案。反复失败时，从失败样例重新核查根因和验收方式。
2. 再向评审者提供推荐方案。按同一验收标准比较各方案的根因覆盖、用户效果、风险和维护成本，指出最可能导致验收失败的具体反例。若约束只允许一种做法，说明排除其他方案的依据。
3. 负责人根据评审结果选定方案，将取舍和反例纳入现有决策记录或验收项。反例暴露未满足的要求时，先修订方案并复核，再实现。

非平凡变更先在 [decisions/proposed/](./decisions/README.md) 写问题、类型、Owner、真实替代、验收与证据矩阵和风险。提案不保存推理流水账，也不成为运行时事实源。

每条验收主张使用同一结构：

| 验收主张 | 失败面 | 语义 Owner | 直接证据 / 命令 | 负向案例 | 当前结果 |
|---|---|---|---|---|---|
| 用户可观察结果或工程不变量 | 它可能怎样错误地通过 | 最接近行为的代码、数据或契约 | 可复现 oracle 与准确命令 | 恢复目标缺陷后如何变红 | `Passed` / `Inspected` / `Not run` / `Inferred` |

结果词的含义固定：`Passed` 是命令实际成功且结果已核对；`Inspected` 是只读检查了事实；`Not run` 是未执行并说明原因/风险；`Inferred` 是根据间接证据推断。后三者都不能写成测试通过。

### 4. Implement assembled path

只实现验收所需的最小线性方案，并沿真实装配路径追踪 producer → registration → consumer → persistence/publication → user/model-visible result。同步更新真正拥有当前行为的文档、验收步骤、必要的派生产物和 decision；不得以孤立 helper、mock 调用次数或未被 shipping composition 使用的实现宣告完成。

### 5. Verify

先运行最小相关人工流程，再按风险扩大到真实 PostgreSQL、HTTP、worker、SSE、对象/文件、浏览器或外部 provider。每个新 guard 必须有能恢复目标缺陷的负向案例；预期结果必须显式记录并 Review。完成结论需要回读数据库、文件、对象、DOM 或协议结果，不能只看 Agent 自述、HTTP 200、日志关键词或静态检查结果。

项目不保留自动化测试或专用探针套件。运行验证由用户在部署电脑操作；本机只修改代码文档与静态审阅。缺少环境或实际结果时写 `Not run`，不得生成未运行的测试来代替证据。

### 6. Independent review

所有代码和文档变更在向用户宣告实现完成前、commit 前均须通过独立 Review，以先到者为首次审查时点。由未参与设计、方案评审或实现且不继承开发上下文的全新 Reviewer Agent 读取原始需求及补充、采纳的方案、适用规范、本任务完整变更（含新增文件）、相关源码和验证证据，分别给出两项结论。

- 审查**需求符合性**时，从每条要求和方案承诺追到实际入口、处理分支与最终结果，给出可定位的源码或文档依据。检查重试、恢复、替代入口及旧逻辑是否仍可绕过新行为，指出遗漏、部分实现、未经确认的偏离和越界改动。不能只看作者摘要或 diff 中出现的路径。
- 审查**工程质量**时，按影响范围核对分层职责、权限与隔离、事务、Run 执行权、外部副作用、异常处理、复杂度及文档一致性。检查验收预期是否独立于实现，负向案例能否暴露目标缺陷，明确未验证范围。

有需求缺口或影响功能、边界、证据可信度或认知负担的问题时，退回修正并复审。缺少独立审查或仍有阻断项时，只报告进展和缺口，不得宣告完成或提交。运行证据不足时，按[验证规范](./testing-guidelines.md)区分静态结论与待验证行为。

只有需求、方案、完整变更和证据均未改变时，交付与提交才能直接复用同一次审查。审后有变化（含第 7 步改写的决策记录）时必须复审，可由原 Reviewer 补审变化及其影响，确认结论覆盖最终版本。

### 7. Converge

证据一致后，把 proposed 移到 `implemented/` 并改写为现在时的问题、决定、替代、后果和验证；拒绝则进入 `rejected/`。部分取代用新旧记录交叉链接，失去当前价值才归档。`docs/vibe/` 继续只做本地临时计划，不迁移旧计划冒充组织记忆。

### 8. Learn

达到 [postmortem 门槛](./postmortems/README.md) 的高影响逃逸缺陷，必须留下 reproducer、因果链、安全网漏过原因和更早的拒绝机制。普通缺陷仍需要风险相称的人工复现与验证证据，但不制造事故文档。

## Simplification / deletion 闭环

`simplification` 不是“添加另一套更抽象的实现”。决策必须真实比较 keep、narrow、replace、remove，并回答删除会破坏哪个当前 consumer 或承诺。

删除验收至少检查：

- runtime consumer、provider registration、export/import 与调用入口；
- 配置、环境变量、manifest、generated catalog 和 capability discovery；
- durable/wire schema、migration、兼容承诺和部署脚本；
- 历史验证材料、示例、正式文档和依赖声明。

提案的验收矩阵必须包含“旧能力不存在”的负向搜索，并明确重新引入条件。若以依赖为“简化”理由，结果必须净删除 Yuxi 自有实现或维护表面；若依赖实际新增能力，应改为独立 `feature` 决策。公开 API、持久数据、部署脚本和真实用户都算 consumer，不能因代码搜索为空就假设可删除。

## 各材料的职责

- [工程信任系统](./engineering-trust.md) 定义 Owner、oracle、gate 与证据等级。
- [验证规范](./testing-guidelines.md) 拥有人工验证职责、保留的检查命令与证据规则。
- [工程决策记录](./decisions/README.md) 保存问题、决定、替代、后果与验证。
- [事故复盘](./postmortems/README.md) 只保存达到门槛的逃逸事故及其防复发机制。
- PR 描述记录本次变更实际执行的命令、结果、Reviewer 结论与未验证范围。
