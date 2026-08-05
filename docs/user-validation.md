# External user validation protocol

当前状态：`NOT_MEASURED`。仓库没有 3–5 名真实外部用户记录，不会把开发者或自动化测试冒充用户。

## 参与者与伦理

- 招募 3–5 名未参与实现的 AI 应用开发者、测试或产品人员；
- 只使用内置合成 SupportDesk Demo；不得粘贴生产 PRD、真实用户数据、Token 或生产 Trace；
- 告知记录的字段、用途、保留期并取得同意；参与者 ID 使用不含邮箱/姓名的随机码；
- 原始访谈记录放在受控存储，Git 只保存脱敏聚合与证据 hash。

## 指定任务

1. 在无口头指导下解释首页中 AgentProof 的用途和 Human/Rule/Judge 边界。
2. 创建一个合成 Project，粘贴提供的虚构 PRD，确认能力点。
3. 检查并审核候选用例，说明为什么未审核不能正式运行。
4. 运行或查看 Faulty → Good 比较，指出一个 Fixed、一个风险/Needs Review 原因和证据位置。
5. 找到样例报告并解释它是否授权发布。

若参与者卡住，可在记录阻塞点和时间后提供固定提示；提示后的完成不算“无指导首次完成”。

## 原始记录字段

```json
{
  "participant_id": "random-opaque-id",
  "consented_at": "ISO-8601",
  "git_sha": "40 hex",
  "started_at": "ISO-8601",
  "first_valid_report_at": "ISO-8601 or null",
  "task_results": [{"task": "T1", "status": "PASS|FAIL|ASSISTED", "blocker_codes": []}],
  "usefulness_score_1_to_5": null,
  "notes_redacted": "..."
}
```

`usefulness_score_1_to_5` 只有在参与者实际给出 1–5 分后才写数字；未评分时保持
`null`，不能用 0 充当缺失值。

计时从参与者首次打开任务说明开始，到其能正确解释第一份有效报告并找到证据结束。只报告真实样本的原始时长列表、中位数、完成计数和评分分布；小样本不推断总体成功率。

## 完成门槛与发布

- 至少 3 名外部参与者独立完成首次报告；
- 首次有效报告中位耗时目标不超过 10 分钟；
- 实用性评分目标至少 4/5；
- 所有阻塞点有可追踪 issue/修复/不修理由；
- 发布聚合前由维护者复核同意、脱敏和 hash。

机器可读状态在 `docs/evidence/user-validation.json`。只有实际收集并复核后才更新参与者数与指标。
