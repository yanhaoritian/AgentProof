# Architecture

AgentProof 的控制面由同一个 Python 镜像运行 API、Control Worker、Runner Worker 与 Scheduler。PostgreSQL 同时保存领域数据、审计记录和租约队列；Artifact volume 保存不可变、按内容寻址的输入、Trace、输出与报告。

```mermaid
flowchart LR
    U["用户 / 维护者"] --> C["Caddy TLS / Basic Auth"]
    C --> A["FastAPI + Jinja2/HTMX"]
    A --> P[("PostgreSQL\n领域表 + Audit + Lease Jobs")]
    A --> V[("Artifact volume\ncontent-addressed")]
    WC["Control Worker\nCaseGen / Check / Judge / Diagnose / Report"] --> P
    WC --> V
    WC --> L["受配置 Provider\n仅 Control Worker egress"]
    WR["Runner Worker\nDemo / JSONL / Generic HTTP"] --> P
    WR --> V
    WR --> T["白名单测试 Target"]
    S["Scheduler\nlease recovery + retention"] --> P
    S --> V
```

本地 Compose 把数据库、控制面和内置 Demo 网络设为 internal，并拆出三条互不共享的公网路径：Gateway egress 仅用于 TLS/外部入口，Control Worker provider egress 仅用于 CaseGen/Judge provider，Runner egress 仅用于维护者白名单测试 Target。Secret 也按职责分配：Share Signing Key 只给 API，CaseGen/Judge/OpenAI 配置只给 Control Worker，Target runtime secret 只给 Runner。

Public overlay 是只读合成演示：Caddy 经独立 Gateway egress 提供 TLS/Basic Auth，但只转发 GET/HEAD；Control Worker 和 Runner 都被覆盖为仅 internal 网络，Generic HTTP 的 HTTP/private 例外保持关闭，Bundled Demo 使用进程内确定性 Demo adapter 与 `template` Judge。公开栈不承载项目创建、人工审核或外部 Target 调用。

## 从 Spec 到 Report

```mermaid
sequenceDiagram
    participant H as Human
    participant API as API
    participant DB as PostgreSQL queue
    participant R as Runner
    participant E as Evaluator
    H->>API: 录入 PRD / 确认 Spec
    API->>DB: 审计写入 + CaseGen Job
    E->>DB: 生成候选用例
    H->>API: 编辑、逐条审核、checksum 批准 Golden Set
    H->>API: 创建 Run（冻结版本与 Gate）
    API->>DB: Run Job
    R->>DB: 租约领取并写 Canonical Result / Trace
    E->>DB: Rule → Judge → Diagnose → Compare → Report
    API-->>H: JSON / HTML / CSV 与只读分享
```

每个 Job 通过 `SELECT ... FOR UPDATE SKIP LOCKED` 领取，持有 owner、lease expiry、attempt、dedupe key。结果、状态迁移、审计和下游 Job 在同一数据库事务提交；租约过期后 Scheduler 恢复或明确失败。

## 显式状态机

- Spec：`DRAFT → NORMALIZING → REVIEW_REQUIRED → CONFIRMED`，失败进入 `NORMALIZATION_FAILED`。
- Golden Set：`DRAFT → GENERATING → REVIEW_REQUIRED → APPROVED`，失败进入 `GENERATION_FAILED`。
- Target Version：`DRAFT → VALIDATING → READY | VALIDATION_FAILED`。
- Run：`CREATED → QUEUED → PREPARING → RUNNING → CHECKING → JUDGING → DIAGNOSING → COMPARING → REPORTING → COMPLETED`；允许的取消和失败边严格定义。
- Job：`QUEUED → LEASED → SUCCEEDED`，或显式 retry/dead 路径；没有虚构的 `CANCELLED` Job 状态。

非法边由 `src/agentproof/domain/state_machines.py` 拒绝，数据库 Check Constraint 提供第二道防线。

## 数据与证据

核心链路：

```text
Project → SpecVersion → Capability → GoldenSetVersion → TestCase
        → Target/TargetVersion → EvaluationRun → CaseExecution
        → TraceEvent + CheckerResult + JudgeResult + HumanReview
        → Diagnosis → Comparison → Report → ReportShare
```

版本实体创建后不原位覆盖。Run 冻结 Golden checksum、目标 build/config、Rule/Prompt/Judge fingerprint、随机种子、限制和校准快照。Artifact 行保存 URI、SHA-256、大小、MIME 与到期时间；内容到期删除后保留完整审计墓碑。

## 关键取舍

- PostgreSQL 租约队列避免引入 Redis/Celery，并让状态与任务事务一致。
- 规则优先于 Judge；Judge 只能补充语义判断并引用 Evidence ID。
- Demo、JSONL、HTTP 共用 Canonical Result 与 Trace，报告不依赖目标私有格式。
- Jinja2/HTMX 保持 P0 UI 简单；没有 React、Kubernetes、LangGraph 或目标代码执行。
