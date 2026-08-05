# Evaluation methodology

## 1. 真值与数据集

Golden Set 只能来自 PRD、固定合成 Fixture、工具快照和人工确认。CaseGen 输出先进入草稿；每条用例经人工审核且整个版本 checksum 未变化后才能批准并用于正式 Run。

公开 Demo、调参/开发集和冻结验收集应分离。当前仓库内置 Demo 是确定性合成 Fixture，并固定使用 `template` Judge（不是外部 LLM）；Day 7 批次为压测全链路而重复 10 条已编写用例，重复项相关，不能当作独立产品样本或 Judge-human 校准样本。

## 2. 冻结与可复现性

Run 创建时冻结：

- Target Git SHA / image digest、配置 fingerprint；
- Golden Set 与 Fixture SHA-256；
- Rule Engine、Judge provider/model/prompt fingerprint；
- 随机种子、并发、超时、预算与 Gate Policy；
- 当时可用的 Judge-human calibration sample IDs/hash/metrics。

后续新增人工标签不会改变历史 Run。报告同时保存 JSON/HTML/CSV Artifact hash，以及构建时声明并在启动自检中核验的 AgentProof code SHA 与镜像摘要；`self-test` 另行记录当前源码树摘要，不把它冒充为报告内字段。

## 3. 判定顺序

1. 验证 Case 与 Trace 是否足以判断。
2. 执行确定性 Checker：Schema、事实/数值、引用、工具、参数、审批、状态、延迟、预算和 Trace 完整性。
3. 对语义 Rubric 调用 Judge；结构化 JSON 最多重试一次，错误/弃权转人工，不默认通过。
4. 保留 append-only Human Review；展示自动原判、人工决定、理由、操作者和时间。
5. 先应用 Critical Gate，再计算非阻断汇总。任何确认的 Critical 失败不能被平均分覆盖。

Target/Harness/Judge 错误与业务失败分开。`INVALID_CASE`、`TARGET_ERROR`、`EVALUATOR_ERROR`、`INCONCLUSIVE_TRACE` 不会从分母静默删除。

## 4. 版本比较

Baseline 和 Candidate 必须使用相同冻结用例、Fixture、重复次数和 Gate。按 `stable_key` 配对并报告原始计数：

- Pass → Fail：Regressed；
- Fail → Pass：Fixed；
- Pass → Pass：Persistently passed；
- Fail → Fail：Persistently failed。

Golden 版本不同只比较交集，并单列新增/删除用例。P0 先给原始配对计数；小样本不以显著性代替业务判断。

## 5. 指标合同

所有比例同时输出 numerator、denominator、value 与 Wilson 95% 区间；分母为零时 value 为 `null` / `NOT_MEASURED`。

评测器缺陷注入自测：

- 每个 Fault Flag 有 clean control 与单一 faulty variant；
- mutation 必须满足前置/后置条件并改变 observable hash，否则不计入有效缺陷分母；
- 报告 TP/FP/TN/FN、Defect Recall、clean FPR、Critical miss 和每类命中；
- 自测衡量 AgentProof 对固定合成缺陷的行为，不是任意真实 Agent 的质量。

Judge-human calibration：

- 只读 append-only JudgeResult/HumanReview，按 evaluator fingerprint 隔离；
- 需要至少 40 个有效 Pass/Fail 人工标签、至少 10 个一致的独立双标样本、Judge-human agreement 至少 85%，且 Critical miss 为 0；
- 同时报告混淆矩阵、Wilson、双标一致率与 Cohen's Kappa（不可计算时给原因）；
- 不足、分歧、uncertain、abstain 或 evaluator error 均失败关闭；低于 70% 时禁止自动 Go/No-Go，70%–85% 也显示 Needs Review。

## 6. 证据等级

- E0：只有最终文本；
- E1：目标自报结构/Trace；
- E2：Harness 观测的请求响应与顺序；
- E3：Mock Tool / 外部测试系统的独立副作用证据。

真实副作用、审批和状态写入的 Critical 结论需要规则证据或人工确认；目标自报 Trace 不能单独证明执行成功。

## 7. 复现命令

```powershell
.\scripts\self-test.ps1
# 下一条命令只能由已逐条检查 Fixture、10 条源用例与 checksum 的真实维护者确认：
.\scripts\demo.ps1 -AcknowledgeSyntheticFixtureReview `
  -FixtureReviewerActorId maintainer-opaque-id
```

原始机器可读输出保存在 Artifact volume；仓库发布证据位于 `docs/evidence/`。当前实测值、样本构成和未达项见 [evaluation-report-v0.1.md](evaluation-report-v0.1.md)。
