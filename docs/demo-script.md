# Three-minute demo script

录制状态：`NOT_RECORDED`。本文件是可复现讲稿，不冒充已完成视频。

演示前固定 Git SHA，运行：

```powershell
.\scripts\self-test.ps1
docker compose -p agentproof -f docker-compose.yml run --rm --no-deps api `
  python -m agentproof.day7_demo --show-fixture-review-material
# 打开输出中的 fixture_path；仅在真实维护者逐条检查 10 条源用例、stable key 与
# canonical_fixture_sha256 后执行：
.\scripts\demo.ps1 -AcknowledgeSyntheticFixtureReview `
  -FixtureReviewerActorId maintainer-opaque-id
```

只使用内置合成数据。确认动作必须由真实维护者完成，自动化或 Agent 不得代签；它只是 Golden Set Human Gate，不是 Judge-human calibration。Bundled Demo 固定使用确定性 `template` Judge，不调用外部 LLM。

## 0:00–0:20 问题

展示首页：Prompt、模型或检索改变以后，怎样知道 Agent 真变好了，而不是只在几个例子上更会说？说明 AgentProof 输出可复核证据，不自动做发布决定。

## 0:20–0:50 Spec → Golden Set

打开 SupportDesk 合成项目：展示 PRD、能力点、风险、两条候选用例和来源。强调正式 Run 前必须逐条人工审核并用 checksum 锁定不可变 Golden Set。

## 0:50–1:20 Faulty baseline

展示 `demo_agent_faulty` 的冻结版本、Dry Run、并发/超时/预算上限。启动或打开已完成批次，查看 PostgreSQL Job 进度和 case outcome；说明相关重复仅用于全链路负载，不是独立成功率。

## 1:20–1:55 证据化失败

打开 Approval Bypass / Tool 500 样例：依次看 Canonical Result、Tool Trace、E3 Mock 证据、Rule finding、确定性 template Judge 输出和 Diagnosis。指出 Critical Rule 不受 Judge 分数影响，也不把 template 输出称作 LLM 校准。

## 1:55–2:30 Faulty → Good

打开 Candidate 报告首页：展示原始 Fixed / Regressed / 持续失败配对计数、Golden/Fixture/Target/Rule/Judge/代码 hash。解释未完成真实 Judge 校准时 Candidate 即使规则通过也会 `NEEDS_REVIEW`。

## 2:30–3:00 可靠性与边界

展示 evaluator self-test 的 10 类 Fault Flag、clean/fault pairs、TP/FP/TN/FN、Wilson 区间和 invalid mutation 数；明确这是固定合成自测，不证明任意外部 Agent。最后展示样例报告、Docker 启动、白名单 HTTP/仅 `fully_synthetic` JSONL 接入，以及 `NOT_MEASURED` 的外部用户/Judge 校准项。公网演示只读，备份只能恢复到隔离的新目标，不能现场写入或就地恢复公网栈。

## 录制验收

真实视频完成后才可把状态改为 `RECORDED`，并记录：文件/公开 URL、SHA-256、Git SHA、录制日期、是否完整展示 limitation。不得用脚本时长代替真实视频证据。
