# 候选发布验证与 CLI 独立发布

状态：implemented
类型：process
Owner：docs/develop-guides/contributing.md

## 问题

候选版本的验证结果只覆盖对应提交。应用和 CLI 的版本独立，随应用发布重复上传未升版的 CLI 会导致发布失败。

## 决策

### 实现方案

维护者按[贡献指南](../../contributing.md#候选版本与正式发布)核对候选 tag 的实际验证结果，正式 tag 指向通过验证的同一提交。CLI 依据包版本独立发布。已退役的自动检查见[工作流清理决定](2026-12-25-remove-workflow-contracts.md)。

## 替代方案

复用其他提交的检查结果无法覆盖候选版本的改动。上传时跳过 PyPI 上的同名文件会掩盖忘记升版的问题。

## 后果

修复产生新提交时需要新的候选 tag。维护者单独确认 CLI 是否需要发布。

## 验证

`Inspected`。贡献指南明确候选版本与正式版本的提交关系，CLI 版本由 `packages/yuxi-cli/pyproject.toml` 管理。历史环境中，Run 持久化归属、API Key 生命周期与撤权后的 Skill 产物访问共 18 项检查通过，零跳过。`Not run`。本次未执行发布或上传。
