# AgentProof

AgentProof 是面向文本型 RAG / 工具调用 Agent 的验收与回归系统：把 PRD 变成可人工审核的 Golden Set，在冻结配置上运行目标版本，用规则、Judge 与人工复核形成证据化报告，并比较 Fixed / Regressed。它不替代人工发布决策，也不会自动修改或部署被测系统。

当前 P0 内置完全合成的 SupportDesk Demo，并支持维护者白名单 Generic HTTP 与仅标记为 `fully_synthetic` 的 JSONL Replay。默认不连接生产系统、不读取真实用户数据、不保存明文密钥，也不执行目标提供的任意代码。

## 一分钟理解

1. **解决什么问题？** Prompt、模型、检索或工具改变后，用同一冻结测试集回答“版本是否真的改善、出现了什么回归、证据在哪里”。
2. **为什么不是普通测试脚本或聊天机器人？** 核心产物是版本化 Spec/Golden Set、可恢复批量 Run、Trace、混合判定、失败归因和成对比较，不是一次对话或一组散落断言。
3. **Agent 部分在哪里？** CaseGen、Runner、Checker、Judge、Diagnose 是受 Schema、状态机、预算和证据 ID 约束的节点；编排由 PostgreSQL 租约 Job 驱动，不采用黑盒 Agent 框架。
4. **谁做判断？** Schema、引用、工具参数、审批、状态、预算等由确定性规则判断；难以规则化的语义维度由可弃权 Judge 补充；Golden Set 批准、冲突和发布决定保留给人。
5. **怎样跑内置 Demo？** 见下方 Quick start。完整演示只能在一名真实维护者逐条检查合成 Fixture 与 checksum 后显式确认；该确认不是 Judge-human 校准标签，自动化或 Agent 不得代替人确认。
6. **怎样接自己的 Target？** 使用维护者白名单 HTTPS Generic HTTP Target，或导入明确标记为 `fully_synthetic` 的 JSONL。见 [API 与 Target 合同](docs/api.md)。
7. **当前真实指标和限制？** 见 [评测报告](docs/evaluation-report-v0.1.md)。评测器自测与目标 Agent 质量分开报告；真实 Judge-human 校准和外部用户验证在未采集前保持 `NOT_MEASURED`。
8. **怎样复现样例报告？** 固定 Git SHA 后运行 `scripts/self-test.ps1` 与 `scripts/demo.ps1`；报告记录 Golden Set、Fixture、规则、Judge、目标版本及代码 hash。详见 [评测方法](docs/evaluation-methodology.md)。

## Quick start

需要 Docker Desktop / Docker Compose v2 与 PowerShell：

```powershell
Copy-Item .env.example .env
docker compose -p agentproof -f docker-compose.yml up --build -d --wait
.\scripts\self-test.ps1
# 先打开 Fixture，并打印与正式证据完全一致的 canonical checksum 和 10 个 stable key：
docker compose -p agentproof -f docker-compose.yml run --rm --no-deps api `
  python -m agentproof.day7_demo --show-fixture-review-material
# 仅在真实维护者逐条检查上述文件、10 条源用例和 checksum 后执行下一行：
.\scripts\demo.ps1 -AcknowledgeSyntheticFixtureReview `
  -FixtureReviewerActorId maintainer-opaque-id
```

打开：

- 首页：<http://127.0.0.1:8000/>
- 样例报告：<http://127.0.0.1:8000/sample-report>
- API 文档：<http://127.0.0.1:8000/docs>
- 健康检查：<http://127.0.0.1:8000/health/live>、<http://127.0.0.1:8000/health/ready>

浏览器纵向回归使用独立的显式选择加入入口；安装、合成数据边界和失败语义见 [Local browser E2E](docs/e2e.md)。

也可使用 Make：

```text
make up
make self-test
make eval-demo ACK_SYNTHETIC_FIXTURE_REVIEW=yes FIXTURE_REVIEWER_ACTOR_ID=maintainer-opaque-id
```

Demo 会创建一个由 10 条人工编写合成用例确定性派生的批次，运行 Faulty baseline 与 Good candidate，生成 JSON / HTML / CSV 报告和可撤销分享链接。Bundled Demo 使用确定性的 `template` Judge，而不是外部 LLM；派生样本相关，也不应解释成独立的产品成功率或 Judge-human 校准。

## 判定边界

| 来源 | P0 负责内容 | 不能做什么 |
|---|---|---|
| Rule | Schema、事实/数值、引用、工具/参数、审批、状态、延迟、预算、Trace 硬证据 | Critical 失败不能被平均分覆盖 |
| Judge | 语义正确性、相关性、完整性等难以完全规则化的 Rubric | 不能决定 Critical Gate；错误或证据不足必须弃权/转人工 |
| Human | Spec/Golden Set 确认、冲突改判、校准和最终发布决策 | 改判不能覆盖或删除原自动结果 |

当真实 Judge 校准不足时，自动 GO 会失败关闭为 `NEEDS_REVIEW`。合成边界测试不会被包装成真实人工一致率。

## Target 接入

- **Demo**：仓库内置、确定性、完全合成；Good/Faulty 共用合同，仅打开明确 Fault Flag。
- **Generic HTTP**：只允许维护者配置的 host/port；统一 SSRF 校验会拒绝 loopback、私网、metadata、重绑定和所有 redirect。Secret 仅保存 `env:` 引用，并只注入 Runner；见 [运行时 Secret overlay](ops/examples/runner-secret.override.example.yml)。
- **JSONL Replay**：离线导入；当前 Schema 只接受 `data_classification=fully_synthetic`，并校验大小、行号、字段、顺序与恶意 HTML。

Canonical 请求/响应、创建流程和幂等请求头见 [docs/api.md](docs/api.md)。

## 运维与安全

- 架构：[docs/architecture.md](docs/architecture.md)
- 操作、备份/恢复与公网部署：[docs/operations.md](docs/operations.md)
- 威胁模型：[docs/threat-model.md](docs/threat-model.md)
- 三分钟演示脚本：[docs/demo-script.md](docs/demo-script.md)
- 外部用户验证协议：[docs/user-validation.md](docs/user-validation.md)

备份和恢复脚本默认拒绝覆盖：恢复只能写入本地/隔离 staging 中新建的 `agentproof_restore_*` 数据库和空 Artifact volume，不会就地恢复公网栈。公网 Overlay 要求 TLS、Basic Auth、独立数据库密码和随机 Share Signing Key；Gateway 只转发 GET/HEAD，所有写操作返回 405。仓库不声称当前已有公网地址。

## 开发与验证

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests\unit
$env:DATABASE_URL = "postgresql+psycopg://agentproof:agentproof@127.0.0.1:55432/agentproof_test_local?connect_timeout=5"
.\.venv\Scripts\python.exe -m pytest -q tests\integration
.\.venv\Scripts\alembic.exe check
```

集成测试会拒绝非 `agentproof_test*` 数据库。所有领域状态只能通过显式状态机迁移；版本化实体不可原位覆盖；写操作带审计，异步任务使用 PostgreSQL 租约、Heartbeat、重试和恢复。

## 范围与诚实声明

P0 只面向文本 RAG / 工具调用 Agent 和测试环境。它不声称支持任意 Agent、任意 URL、多模态、生产流量、零人工评测或生产级成熟度。公网地址、3–5 名外部用户、真实 40 条人工 Judge 校准和演示视频只有在实际完成并保存原始证据后才会标为完成。
