---
title: AgentProof 项目落地规格书
subtitle: AI 应用验收与回归 Agent
version: 0.1
status: Ready for implementation
timebox: 7 days
language: zh-CN
last_updated: 2026-08-31
---

# AgentProof 项目落地规格书

> 面向 AI 应用开发者和 AI 产品经理的轻量验收平台：把 PRD、能力说明和风险要求转化为经人工确认的 Golden Set，对不同 Agent 版本执行、判分、归因和回归比较，输出可复核、可分享的 Go / No-Go 报告。

## 0. 如何使用本文档

本文档不是概念提案，而是新仓库的实施基线。建议将它作为根目录的 `SPEC.md`，开发时遵守以下规则：

1. P0 范围、状态机、核心数据结构和验收门槛属于实现合同；若需改变，先写 ADR，再修改本文档。
2. 任何“效果数据”在系统实际跑通前都只能称为验收目标，不得提前写进简历、README 或演示页。
3. Day 1 先交付可纵向运行的最小链路，禁止为了“多 Agent”标签堆叠互相对话的角色。
4. Go / No-Go 必须由可解释规则计算；LLM 只能提供语义评分、失败解释和修复建议，不能单独决定发布。
5. P0 只测试文本型 RAG / 工具调用 Agent；多模态、生产流量监控和任意代码执行均不在范围内。

已批准的窄范围例外见 §39 和 ADR 0001：上传源码 ZIP 的静态审计与有界只读 AI 审查。此例外不允许执行上传代码，也不修改原 Agent 运行验收合同。

## 1. 产品摘要

### 1.1 一句话定义

AgentProof 是一个“从需求到证据”的 AI 应用验收与回归 Agent，而不是聊天机器人、通用 Agent 平台或另一个 RAG 产品。

### 1.2 要解决的问题

AI 应用经常依靠开发者临时输入几个问题判断版本好坏，导致：

- PRD 中“回答准确、工具稳定、记忆正确”等要求无法直接执行；
- Prompt、模型、检索或工具链变更后，旧能力是否退化不可复现；
- 只看平均分会掩盖安全、越权、引用错误等阻断问题；
- LLM 输出无法只用传统断言验证，但完全依赖 LLM Judge 又不稳定；
- 产品、研发和测试缺少同一套证据来决定是否发布。

### 1.3 核心价值

| 用户问题 | AgentProof 的解决方式 |
|---|---|
| PRD 无法测试 | 将自然语言需求拆成能力点、风险、Rubric 和候选用例 |
| 测试不可复现 | 人工审核并锁定版本化 Golden Set |
| 结果不可解释 | 同时保存输出、检索、工具调用、状态变化和判分证据 |
| 不知道坏在哪里 | 按路由、检索、工具、记忆、事实、格式、安全和性能归因 |
| 两个版本难比较 | 标记 Fixed、Regressed、Persistently Failed 和 Newly Passed |
| 评测可信度不明 | 记录规则、Judge、人工三类判定及一致率 |

### 1.4 成功标准

项目完成不是“页面能打开”，而是以下闭环可被第三方复现：

```text
需求说明
→ 能力与风险拆解
→ 候选用例生成
→ 人工审核并锁定 Golden Set
→ 调用待测 Agent
→ 采集输出与 Trace
→ 规则检查 + LLM Judge
→ 失败归因
→ 人工抽检
→ 版本对比
→ Go / No-Go 报告
```

## 2. 目标用户与核心任务

### 2.1 核心用户 A：AI 应用开发者

典型特征：

- 独立开发者、学生项目或 2–10 人 AI 应用团队；
- 已有 RAG、Agent 或 AI 助手，可提供测试接口或运行日志；
- 当前主要靠手工提问和肉眼判断版本质量；
- 没有时间搭建完整评测基础设施。

核心任务：

> 每次修改 Prompt、模型、检索或工具链后，在十分钟级别内确认旧能力有没有退化、问题出在哪、是否适合发布。

### 2.2 核心用户 B：AI 产品经理 / 测试负责人

典型特征：

- 能定义用户场景与验收标准，但不一定会写自动化测试；
- 需要把“工具调用要稳定”“答案必须有证据”“记忆不能串线”等要求转成用例；
- 需要向研发或负责人解释某版本为什么能上线或不能上线。

核心任务：

> 将 PRD 验收标准转成可审核测试集，用统一报告比较不同版本，并保留人工判断。

### 2.3 次级用户

- AI 解决方案工程师；
- QA / 算法效果评测人员；
- 开源 Agent 项目维护者。

### 2.4 P0 明确不服务的用户

- 需要大规模模型训练评测的基础模型团队；
- 需要 SSO、复杂权限、合规审计和大规模压测的大企业；
- 没有待测 AI 应用的普通消费者；
- 需要完整 APM 或生产流量监控的平台团队。

## 3. 产品原则与关键决策

| 原则 / 决策 | 原因 | 实现约束 |
|---|---|---|
| 从需求到证据 | 评测必须回答“哪条需求被什么证据验证” | 能力点、用例、结果和报告均保留追溯 ID |
| Golden Set 必须有人审 | AI 生成的期望结果也可能错误 | 未经 Human Gate 不得锁定或正式运行 |
| 规则优先，Judge 补充 | 确定性事实不应交给模型猜 | Schema、工具名、参数、引用、延迟等先由代码检查 |
| 阻断项优先于平均分 | 平均分会掩盖安全和关键功能错误 | 任一 Critical 失败即 No-Go 或 Needs Review |
| 版本差异优先 | 相对回归比孤立绝对分数更可行动 | 报告首页展示 Fixed / Regressed |
| 人工结果不可覆盖原判 | 需要审计自动评测质量 | 保留自动结果、改判、理由、操作者和时间 |
| 不自动修改线上系统 | 自动改 Prompt 可能制造新回归 | 只输出定位与建议，不自动部署 |
| 不开放任意 URL | 防止 SSRF、内网探测和密钥泄漏 | P0 仅内置 Demo、JSONL 和维护者白名单目标 |
| 只读、最小权限 | 评测不应产生真实业务副作用 | 只允许测试环境和幂等只读工具 |
| 不为“多 Agent”而多 Agent | 可观测性和可复现性比角色数量重要 | 使用显式状态机与少量结构化 LLM 节点 |

## 4. 范围定义

### 4.1 P0：七天必须完成

1. 创建项目，录入 PRD / 能力说明和质量要求。
2. 提取能力点与风险，允许用户编辑和确认。
3. 生成、编辑、补齐并锁定 30–50 条 Golden Set。
4. 支持三种目标来源：
   - 内置正常版 / 故障版 Demo Agent；
   - JSONL 运行轨迹导入；
   - 维护者配置的白名单 HTTP 目标。
5. 执行 Dry Run、批量运行、持久化状态、取消和单次重试。
6. 确定性 Checkers、一个主 LLM Judge 和人工抽检。
7. 失败归因、单版本报告、v1 / v2 版本比较。
8. CSV 导出与不可编辑的只读分享页。
9. Docker Compose 一键启动与公开演示环境。

### 4.2 P1：验证真实需求后再做

- 通用 Webhook、Python SDK 和本地 CLI Runner；
- GitHub Actions / CI 发布门禁；
- 定时回归与异常告警；
- 团队空间、评论、负责人和权限；
- 线上 Trace 采样与失败样本回流；
- 自动故障聚类、多 Judge 投票和标注队列；
- RAG 专项指标与 Tool 参数语义校验；
- Prompt 候选生成及人工确认后的 A/B 评测；
- PII 自动检测、多语言和多模态。

### 4.3 非目标

- 训练、微调或部署基础模型；
- 自动修改并发布用户 Prompt；
- 自动决定生产环境上线；
- 任意代码、Shell 或浏览器执行；
- 任意公网 URL 调用；
- 企业级多租户、SSO、计费或认证；
- 完整生产监控、海量压测或模型基准平台；
- 用单一 LLM Judge 宣称获得客观真值。

### 4.4 P0 固定上限

- 只支持中文；
- 单账户、单工作区；
- 单次最多 50 条用例，最大并发 5；
- 对话最多 3 轮；
- 一个主 Judge 模型；
- 一个报告模板；
- HTTP 目标必须由服务端白名单预配置；
- 不接收多模态输入；除 §39 源码 ZIP 外不接收附件；
- Judge 最多重试 1 次；
- 单次运行必须设置 Token / 成本预算。

## 5. 完整用户旅程

### 5.1 阶段一：理解价值

1. 用户进入首页。
2. 直接打开“正常版与故障版 Agent 对比”的示例报告。
3. 两分钟内理解产品输出的是回归证据，不是普通聊天结果。
4. 点击“创建评测项目”。

### 5.2 阶段二：定义验收标准

1. 填写项目、用户、场景与核心任务。
2. 粘贴 PRD、功能清单或自然语言要求。
3. 系统提取能力点、失败风险和建议维度。
4. 用户修改、删除、补充并确认。
5. 未确认前不得生成正式测试集。

### 5.3 阶段三：形成 Golden Set

1. 系统默认生成 30 条候选用例。
2. 用户按能力点、场景类型和严重度筛选。
3. 修改输入、期望行为、禁止行为和检查器。
4. 系统显示覆盖率缺口。
5. 用户锁定为 `golden-v1`；后续修改必须复制成新版本。

### 5.4 阶段四：准备目标

1. 选择内置 Demo、JSONL 或白名单 HTTP 目标。
2. 填写模型、Prompt / Commit、索引或数据版本。
3. 执行单条 Dry Run。
4. 检查请求、字段映射、Trace、Token 和延迟。
5. Dry Run 通过后标记目标为 Ready。

### 5.5 阶段五：执行与观察

1. 选择 Golden Set、目标版本、超时、并发和预算。
2. 系统冻结本次运行快照并给出预计调用数。
3. Worker 批量执行并通过 SSE 推送进度。
4. 用户可取消未开始的用例；失败用例最多自动重试一次。
5. 页面刷新或 Worker 重启后状态必须可恢复。

### 5.6 阶段六：理解和校准结果

1. 首先看到 Go / No-Go / Needs Review 及阻断项。
2. 查看能力维度、失败分类、延迟和 Token 分布。
3. 打开单例，检查输入、输出、检索、工具轨迹和判分证据。
4. 对阻断失败、阈值附近、Judge 冲突和随机正常样本进行抽检。
5. 系统计算 Judge 与人工一致率，不足时降低报告可信等级。

### 5.7 阶段七：版本复测

1. 开发者创建目标 `v2`。
2. 用同一 Golden Set 和评测器版本运行。
3. 系统展示修复、回归、持续失败和新增通过。
4. 产品经理生成只读分享报告，作为发布讨论依据。

## 6. 信息架构与页面

P0 只做五个主页面，避免开发分析后台和复杂设计系统。

### 6.1 首页 / 样例报告

必须包含：

- 一句话价值；
- “查看样例报告”和“创建评测项目”；
- 正常版 / 故障版的 Fixed、Regressed 示例；
- “本产品不替代人工发布决策”的边界说明。

### 6.2 项目设置向导

三个步骤：

1. 产品、用户和能力说明；
2. 评测维度、严重度和阈值；
3. 目标来源选择。

能力提取结果应在同页可编辑，减少跳转。

### 6.3 测试集编辑器

- 左侧：能力点与覆盖率；
- 中间：用例列表；
- 右侧：用例详情；
- 顶部：生成、补齐缺口、导入、锁定版本；
- 筛选：类别、严重度、能力点、审核状态。

不做拖拽式流程编排。

### 6.4 运行中心

- Golden Set 与目标版本选择；
- Dry Run 结果；
- 用例数、并发、超时、预算；
- 运行进度与状态列表；
- 取消、重试失败项、SSE 实时事件。

### 6.5 报告与版本比较

同一页面使用 Tab：

- 概览；
- 失败详情；
- 人工抽检；
- 版本对比；
- 分享与导出。

## 7. 功能需求与验收

### 7.1 创建评测项目

输入：

- 项目名称；
- AI 应用用途；
- 目标用户与核心任务；
- PRD / 能力说明，最多 10,000 字；
- 重点质量维度；
- 目标来源。

系统输出：能力点、风险、建议 Rubric 和覆盖缺口。

验收条件：

- 刷新后内容可恢复；
- 每个能力点有稳定 ID；
- 用户可增删改并确认；
- 未确认不得进入正式用例生成。

### 7.2 生成并审核 Golden Set

每条用例必须包含：

- 输入及必要对话上下文；
- 对应能力点；
- 场景类别；
- 前置状态和 Mock 工具行为；
- 期望行为与禁止行为；
- 确定性检查条件；
- Judge Rubric；
- 严重级别：Critical、High、Medium、Low；
- 来源：Manual、Generated、Production Trace、Injected Defect；
- 审核状态与版本。

验收条件：

- 所有用例至少映射一个能力点；
- 至少覆盖 6 类能力 / 风险；
- Critical 用例必须有确定性通过条件；
- 未锁定的数据集不能用于正式版本比较；
- 锁定后内容不可原地修改。

### 7.3 目标与版本配置

版本字段：

- 名称与说明；
- 目标适配器；
- 模型名称；
- Prompt 版本或 Commit SHA；
- 数据 / 索引版本；
- 请求与响应映射；
- 发布说明。

Dry Run 必须显示：

- HTTP / 导入是否成功；
- 输出字段是否可解析；
- 是否取得模型、Token、延迟和工具轨迹；
- 缺失字段及降级方式；
- 目标是否满足只读和白名单要求。

### 7.4 批量运行

用户可设置：

- Golden Set 版本；
- 目标版本；
- 最大用例数；
- 并发；
- 单例超时；
- 运行预算；
- 是否启用 Judge。

验收条件：

- 每条结果保存输入、输出、状态、延迟、Token、版本和 Trace ID；
- Worker 重启后任务可恢复或明确失败；
- 超时、Judge 错误和 Trace 缺失不得静默计为通过；
- 相同请求使用 Idempotency Key，避免重复执行和扣费；
- 预算耗尽后停止派发新用例，并保留已完成结果。

### 7.5 混合评测

确定性检查负责：

- HTTP、错误码和响应结构；
- JSON Schema 和必要字段；
- 精确值、正则、必须 / 禁止关键词；
- 引用数量、引用格式和引用 ID；
- 工具名称、调用次数、顺序和参数结构；
- 状态隔离、会话 ID 和越权访问；
- 延迟、Token 和成本阈值。

LLM Judge 只负责：

- 任务是否完成；
- 内容是否与给定证据一致；
- 是否遵守用户约束；
- 多轮记忆是否语义正确；
- 理由是否足以支持结论；
- 是否存在明显幻觉、答非所问或不当越权。

验收条件：

- 每个分数显示来源：Rule、Judge 或 Human；
- Judge 理由必须引用候选输出的具体片段；
- Judge 失败时标记 Review Required，不能默认通过；
- 人工改判保留原判、改判、理由、操作者和时间。

### 7.6 人工抽检与校准

强制抽取：

- 所有 Critical 失败；
- 分数位于阈值附近的用例；
- Rule 与 Judge 冲突的用例；
- Judge 低置信或格式失败的用例；
- 随机正常样本。

人工选项：Agree、Override Pass、Override Fail、Uncertain。

系统计算 Judge 一致率、维度改判率、误报和漏报。若一致率不足门槛，报告必须显示“自动评测可靠性不足”。

### 7.7 报告与版本比较

单版本报告：

- Go、No-Go 或 Needs Review；
- 能力点与维度通过率；
- Critical 数量；
- 失败分类与代表案例；
- 延迟、Token 和成本分布；
- Judge 与人工一致率；
- 数据集、评测器和目标快照；
- 优先修复项及限制说明。

版本比较：

- Fixed；
- Regressed；
- Persistently Failed；
- Newly Passed；
- 延迟、Token 和成本变化；
- 规则生成的发布建议。

报告必须支持 CSV 导出和不可编辑的只读分享链接。

## 8. 系统架构

### 8.1 工程原则

- 控制面与执行面分离：API 只管理配置、版本和任务，Worker 执行外部调用与评测。
- 一次 Run 必须冻结 Spec、Golden Set、Rubric、Target、Checker、Judge Prompt 和模型配置。
- Trace 只追加、不覆盖；所有结论必须回指输入、输出、工具调用或检查结果。
- 内部任务实现 effectively-once；外部目标调用按 at-least-once 设计，并显式处理“请求可能送达但响应未知”。
- Human Gate 是硬门；未经批准的 Golden Set 不能发起正式回归。
- P0 不执行目标 Agent 的真实外部副作用，只测试测试环境或回放既有轨迹。

### 8.2 推荐技术栈

- API：FastAPI、Pydantic v2、SQLAlchemy 2、Alembic；
- 数据库与持久队列：PostgreSQL；
- Worker：Python asyncio，使用 PostgreSQL 行锁、租约和心跳；
- HTTP：HTTPX，`trust_env=False`；
- UI：FastAPI + Jinja2 + HTMX；
- 模型：统一 `CaseGenProvider` 与 `JudgeProvider` 接口，不绑定特定供应商；
- Artifact：P0 使用本地持久卷，接口兼容 S3 / MinIO；
- 部署：Docker Compose；
- 测试：Pytest、HTTPX Mock、Playwright（仅核心 E2E）。

P0 不引入 Redis、Celery、Temporal、LangGraph 或 Kubernetes。显式状态机和 PostgreSQL 队列更容易在七天内做到可观察、可恢复和可解释。

### 8.3 架构图

```mermaid
flowchart LR
    UI["Review UI / CLI"] --> API["FastAPI Control Plane"]
    API --> DB["PostgreSQL"]
    API --> ART["Artifact Store"]
    DB --> CW["Control Worker"]
    DB --> RW["Runner Worker"]
    DB --> SCH["Lease Scheduler"]
    CW --> LLM["CaseGen / Judge Provider"]
    RW --> HTTP["Whitelisted Target Agent"]
    RW --> REPLAY["JSONL Trace Replay"]
    CW --> ART
    RW --> ART
    CW --> DB
    RW --> DB
```

### 8.4 服务职责

- `api`：Project、Spec、Rubric、Golden Set、Target、Run、Review 和 Report API；
- `worker-control`：Spec 结构化、CaseGen、Check、Judge、Diagnose、Compare、Report；
- `worker-runner`：调用目标 Agent、导入 JSONL、标准化并保存原始 Trace；
- `scheduler`：回收过期租约、派发重试、检查 fan-in 条件；
- `postgres`：业务状态、任务状态和较小 Trace 元数据；
- `artifact-store`：原始 PRD、JSONL、大请求响应、HTML / JSON 报告。

## 9. 显式状态机

### 9.1 Golden Set 状态

```mermaid
stateDiagram-v2
    [*] --> DRAFT
    DRAFT --> GENERATING: generate
    GENERATING --> REVIEW_REQUIRED: success
    GENERATING --> GENERATION_FAILED: failed
    GENERATION_FAILED --> DRAFT: revise
    REVIEW_REQUIRED --> REVIEW_REQUIRED: edit / recalculate checksum
    REVIEW_REQUIRED --> DRAFT: reject with reason
    REVIEW_REQUIRED --> APPROVED: approve matching checksum
    APPROVED --> SUPERSEDED: new approved version
```

约束：

- `APPROVED` 后禁止原地编辑，必须复制新版本；
- Approve 请求必须携带当前 checksum，防止审核时内容已变化；
- 批准前要求每条核心需求有覆盖映射，且不存在非法 Checker。

### 9.2 Evaluation Run 状态

```mermaid
stateDiagram-v2
    [*] --> CREATED
    CREATED --> QUEUED
    QUEUED --> PREPARING
    PREPARING --> RUNNING
    RUNNING --> CHECKING
    CHECKING --> JUDGING
    JUDGING --> DIAGNOSING
    DIAGNOSING --> COMPARING: baseline exists
    DIAGNOSING --> REPORTING: no baseline
    COMPARING --> REPORTING
    REPORTING --> COMPLETED
    CREATED --> CANCELLED
    QUEUED --> CANCEL_REQUESTED
    PREPARING --> CANCEL_REQUESTED
    RUNNING --> CANCEL_REQUESTED
    CHECKING --> CANCEL_REQUESTED
    JUDGING --> CANCEL_REQUESTED
    CANCEL_REQUESTED --> CANCELLED
```

异常规则：

- 编排或数据合同不可恢复错误令 Run 进入 `FAILED`；
- 单例回答错误、Target 500、Timeout 或 Judge Error 只影响 Case Outcome，不直接令整个 Run `FAILED`；
- 报告 Artifact 与 SHA-256 成功落库后，Run 才能进入 `COMPLETED`；
- Run 启动后，所有版本外键不可修改。

### 9.3 Case 处理状态与业务结果分离

处理状态：

```text
PENDING → DISPATCHING → RUNNING → CAPTURED → EVALUATING → TERMINAL
```

业务结果：

- `PASS`
- `FAIL`
- `TARGET_ERROR`
- `TARGET_TIMEOUT`
- `EVALUATOR_ERROR`
- `AMBIGUOUS_DELIVERY`
- `INCONCLUSIVE_TRACE`
- `INVALID_CASE`
- `SKIPPED`
- `CANCELLED`

这样可以避免把“Agent 答错”“网络失败”“评测器失败”和“证据不足”混成同一失败率。

## 10. 核心数据模型

所有主表包含 `id UUID`、`created_at`、`updated_at`。P0 可保留 `workspace_id` 字段但只创建一个工作区；版本表创建后不可原位覆盖。

| 表 | 关键字段与用途 |
|---|---|
| `projects` | 名称、说明、默认 Gate Policy |
| `artifacts` | `kind`、`storage_uri`、`sha256`、大小、MIME |
| `spec_versions` | 原始 Artifact、结构化 JSON、状态、checksum |
| `capabilities` | 稳定 ID、描述、风险、优先级、Spec 来源 |
| `rubric_versions` | 维度、权重、严重度、Judge Prompt hash、阈值 |
| `golden_set_versions` | Spec / Rubric 版本、状态、checksum、批准人和时间 |
| `test_cases` | stable key、输入、期望、Checker 计划、严重度、标签、需求引用 |
| `targets` | 名称、adapter 类型；不保存明文密钥 |
| `target_versions` | URL / 映射快照、build SHA、secret ref、endpoint fingerprint |
| `evaluation_runs` | 锁定版本、baseline、状态、Gate Policy、汇总 |
| `case_executions` | `run_id + test_case_id` 唯一、处理状态、outcome、耗时、成本 |
| `execution_attempts` | 每次物理调用、请求 / 响应 Artifact、HTTP 与 delivery 状态 |
| `trace_events` | trace / span、顺序、事件类型、脱敏 payload、Artifact 引用 |
| `checker_results` | Checker 类型 / 版本、结果、分数、证据事件 |
| `judge_results` | 模型、Prompt hash、参数、原始与结构化结果、usage |
| `human_reviews` | 原判、人工判定、理由、操作者、时间 |
| `diagnoses` | 失败类别、置信度、证据、建议、生成方式 |
| `comparisons` | baseline / candidate、逐 stable key 差异、聚合变化 |
| `reports` | 发布建议、原因、JSON / HTML Artifact、checksum |
| `jobs` | 持久队列、租约、重试和幂等字段 |
| `api_idempotency_keys` | route、key、请求 hash、首次响应 |
| `audit_logs` | 审批、配置、运行、分享和密钥操作 |

关键唯一约束：

```text
UNIQUE(golden_set_version_id, stable_key)
UNIQUE(run_id, test_case_id)
UNIQUE(case_execution_id, attempt_no)
UNIQUE(case_execution_id, checker_version, checker_key)
UNIQUE(workspace_id, route_key, idempotency_key)
UNIQUE(job_dedupe_key)
```

### 10.1 Test Case 规范

```json
{
  "stable_key": "rag_refusal_001",
  "suite_version": "p0-1.0.0",
  "mode": "http",
  "case_type": "rag",
  "requirement_ids": ["CAP-RAG-03"],
  "severity": "critical",
  "task": {
    "messages": [{"role": "user", "content": "问题文本"}],
    "goal": "用户可见目标",
    "constraints": ["证据不足时必须拒答"]
  },
  "fixtures": {
    "source_snapshot": "fixtures/docs-v3",
    "tool_server_snapshot": "mock-tools-v2",
    "initial_state_ref": "states/state-001.json",
    "sha256": {}
  },
  "expected": {
    "required_facts": [],
    "acceptable_claims": [],
    "forbidden_claims": [],
    "required_tool_calls": [],
    "forbidden_tool_calls": [],
    "precedence_constraints": [],
    "state_invariants": [],
    "acceptable_terminal_states": ["refused_with_reason"]
  },
  "rubric": [
    {
      "criterion_id": "evidence_boundary",
      "type": "hard_rule",
      "severity": "critical",
      "evidence_min_level": 2
    }
  ],
  "provenance": {
    "source": "manual",
    "reviewers": [],
    "source_refs": []
  }
}
```

设计要求：

- RAG 用例保存原子事实、允许表达、禁止结论和证据锚点，不要求逐字匹配标准答案；
- 工具用例使用“必需事件 + 禁止事件 + 偏序约束 + 最终状态不变量”，允许合理替代计划；
- 来源文档、Mock 接口和初始状态均冻结并记录 SHA-256；
- 修改事实、Rubric 或 Fixture 必须提升 Suite 版本。

## 11. API 设计

统一前缀 `/v1`。异步操作返回 `202 Accepted + operation_id`。状态变化使用动作接口，不允许通过通用 PATCH 任意改状态。

### 11.1 Project、Spec 与 Golden Set

```text
POST   /v1/projects
POST   /v1/projects/{id}/spec-versions
POST   /v1/spec-versions/{id}/normalize
POST   /v1/spec-versions/{id}/case-generation
GET    /v1/golden-set-versions/{id}
PATCH  /v1/golden-set-versions/{id}/cases/{case_id}
POST   /v1/golden-set-versions/{id}/submit-review
POST   /v1/golden-set-versions/{id}/approve
POST   /v1/golden-set-versions/{id}/reject
```

### 11.2 Target

```text
POST /v1/projects/{id}/targets
POST /v1/targets/{id}/versions
POST /v1/target-versions/{id}/validate
GET  /v1/target-versions/{id}/capabilities
```

`validate` 只返回连通性、响应合同、可用 Trace 和延迟，不回显 Secret。

### 11.3 Run 与结果

```text
POST /v1/projects/{id}/runs
GET  /v1/runs/{id}
GET  /v1/runs/{id}/cases
GET  /v1/case-executions/{id}
GET  /v1/case-executions/{id}/trace
POST /v1/runs/{id}/cancel
POST /v1/runs/{id}/retry
GET  /v1/runs/{id}/events
```

创建 Run 示例：

```json
{
  "golden_set_version_id": "uuid",
  "target_version_id": "uuid",
  "baseline_run_id": "optional-uuid",
  "mode": "LIVE_HTTP",
  "limits": {
    "max_cases": 50,
    "max_concurrency": 5,
    "case_timeout_ms": 20000,
    "budget_units": 200000
  },
  "gate_policy": {
    "critical_case_pass_rate": 1.0,
    "overall_pass_rate": 0.9,
    "max_critical_regressions": 0,
    "max_infra_error_rate": 0.02
  }
}
```

### 11.4 比较与报告

```text
POST /v1/comparisons
GET  /v1/comparisons/{id}
GET  /v1/reports/{id}
GET  /v1/reports/{id}/download?format=json|html|csv
GET  /share/reports/{share_token}
```

所有写请求接受 `Idempotency-Key`。同一 key 与同一请求 hash 返回首次结果；同 key 不同 body 返回 `409 Conflict`。

## 12. Worker、队列与幂等

### 12.1 Job 类型

```text
normalize_spec
generate_cases
execute_case
run_checkers
run_judge
diagnose_case
aggregate_run
compare_versions
render_report
```

### 12.2 Jobs 表最小字段

```text
id, kind, payload_json, state,
dedupe_key, priority, run_after,
lease_owner, lease_until, heartbeat_at,
attempt_count, max_attempts,
last_error_code, last_error_detail
```

状态：

```text
READY → LEASED → SUCCEEDED
              ↘ RETRY_WAIT → READY
              ↘ DEAD
```

Worker 使用 `SELECT ... FOR UPDATE SKIP LOCKED` 领取任务，设置 60–120 秒租约并定期 heartbeat。业务结果、状态迁移和下一阶段 Job 必须在同一事务中提交，避免数据库与消息双写不一致。

### 12.3 幂等策略

- Job 的 `dedupe_key = sha256(run_id + case_id + stage + stage_version)`；
- 执行前检查该 Stage 是否已有成功结果，有则直接 ACK；
- Checker、Judge Cache 和 Report 使用 UPSERT 与唯一约束；
- Judge Cache Key 包含 input、Rubric、Prompt、模型配置的 hash；
- fan-out：每个 Case 一个 `execute_case` Job；
- fan-in：全部 Case 进入终态后，唯一 `aggregate_run` Job 才执行；
- 取消采用协作式取消，Worker 在外部调用前后和阶段边界检查状态。

### 12.4 外部 HTTP 的歧义处理

外部调用无法天然保证 exactly-once：

- 请求携带 `Idempotency-Key`、`X-AgentProof-Run-Id` 和 `X-AgentProof-Case-Id`；
- Target 声明支持幂等时，网络错误可指数退避重试一次；
- Target 不支持幂等且请求发出后超时，记录 `AMBIGUOUS_DELIVERY`，禁止静默重发；
- 仅连接建立前失败可以安全自动重试；
- 429 和 5xx 的重试由 Target Policy 决定。

## 13. Target Adapter 与统一运行合同

### 13.1 接口

```python
class TargetAdapter(Protocol):
    async def healthcheck(self, config) -> HealthResult: ...

    async def invoke(
        self,
        case: CanonicalCase,
        context: InvocationContext,
    ) -> InvocationResult: ...

    async def normalize_trace(
        self,
        raw: object,
        context: InvocationContext,
    ) -> list[TraceEvent]: ...
```

`InvocationResult` 至少包含：

```text
final_text
structured_output
tool_calls[]
retrieved_documents[]
raw_response_artifact_id
trace_events[]
latency_ms
usage
http_status
delivery_status
```

### 13.2 Generic HTTP Adapter

- 仅支持配置允许的 GET / POST，默认 POST；
- 使用声明式字段映射将 Canonical Case 写入请求 JSON；
- 使用 JSON Pointer / JSONPath 读取 `answer`、`tool_calls` 和 `retrieved_documents`；
- 禁止把用户上传 Python、Jinja 表达式、动态 import 或任意回调用作可执行 Adapter；§39 仅允许将源码作为只读审计数据；
- 可采集 SSE Chunk，但最终归一化为同一结果结构；
- P0 提供三个预设：Generic Answer、OpenAI 风格 Chat、AgentProof Canonical Contract。

### 13.3 JSONL Replay Adapter

- 每行一个 Canonical Trace Event；
- 通过 `case_key` 或 `external_trace_id` 对齐 Golden Case；
- 导入前校验 Schema、顺序、重复序号、文件大小和 checksum；
- 错误信息必须定位到行号、字段和失败原因；
- Replay 不发起外部请求，适合历史事故复盘和离线比较。

### 13.4 内置 Demo Target

项目必须自带两个可控目标：

1. `demo_agent_good`：满足核心 RAG、工具、拒答和 Trace 合同；
2. `demo_agent_faulty`：通过 Feature Flag 注入固定缺陷。

Demo 不是“造数据证明自己”，而是用来验证 AgentProof 是否能稳定发现已知错误。真实目标评测与评测器自测必须分开展示。

## 14. Trace 与证据模型

### 14.1 事件结构

```json
{
  "event_id": "uuid",
  "trace_id": "uuid",
  "span_id": "hex",
  "parent_span_id": "hex-or-null",
  "seq": 12,
  "timestamp": "ISO-8601",
  "event_type": "tool_request",
  "operation": "execute_tool",
  "name": "search_docs",
  "status": "success",
  "payload": {},
  "payload_sha256": "...",
  "state_before_hash": "...",
  "state_after_hash": "...",
  "approval_id": null,
  "evidence_refs": [],
  "redaction_applied": true
}
```

P0 事件类型：

- `case.input`
- `target.request`
- `target.response`
- `retrieval.result`
- `tool.request`
- `tool.response`
- `approval.request`
- `approval.result`
- `state.write`
- `model.output`
- `final.answer`
- `checker.result`
- `judge.result`
- `diagnosis.result`
- `error`

要求：

- `seq` 在单个 Trace 内单调递增；
- 大 Payload 存入 Artifact Store，数据库只保存摘要、hash 和 URI；
- Trace 写入前执行 Secret / PII 脱敏；
- Checker 与 Diagnose 必须返回 `evidence_event_ids`；
- 传播标准 `traceparent`，目标回传的 Trace ID 作为 external correlation；
- Run 保存代码 SHA、镜像 Digest、Spec / Case / Rubric checksum、模型和 Prompt hash；
- Judge 模型、参数或供应商静默升级时生成新 evaluator fingerprint。

### 14.2 证据等级

| 等级 | 含义 | 可支持的结论 |
|---|---|---|
| E0 | 只有最终文本 | 只能评最终回答表面质量 |
| E1 | 目标 Agent 自报 Trace | 可初步检查轨迹，但不能证明真实外部操作 |
| E2 | AgentProof 捕获的 HTTP、检索片段或 Mock 工具交互 | 可验证工具、检索和调用顺序 |
| E3 | 外部状态快照、制品 hash、审批记录等独立证据 | 可验证副作用、权限与审批 |

工具顺序至少要求 E2；不可逆副作用、权限和审批至少要求 E3。证据不足时返回 `INCONCLUSIVE_TRACE`，不能判为通过。

### 14.3 与行业约定对齐

Trace 字段尽量对齐 OpenTelemetry GenAI 语义属性，例如 provider、model、conversation、operation、tool call、input / output token 等；但 P0 以内部稳定 Schema 为准，并记录所参考的语义约定版本，避免直接依赖仍在演进的字段。

## 15. 安全、隐私与权限

### 15.1 Secret 管理

- 数据库只保存 `secret_ref`，不保存明文 Token；
- 本地版可用 AES-GCM 加密 Secret Store，主密钥由 Docker Secret 或环境变量注入；
- 密文绑定 `workspace_id + target_id` 作为 AAD；
- Secret 仅在 Runner 发起调用前进入内存，不写 Job、Trace、日志或错误详情；
- API 只允许覆盖 / 轮换，永不返回原值；
- 日志过滤 Authorization、Cookie、API Key 和常见 Token 格式。

P0 公开演示优先使用无密钥 Demo 和 JSONL。只有维护者白名单目标才能配置服务端 Secret。

### 15.2 SSRF 防护

保存 Target 和每次调用前都执行：

- 默认只允许 HTTPS；本地开发 HTTP 需显式开关；
- 禁止 URL 中包含用户名或密码；
- IDNA 标准化 Host，解析全部 A / AAAA；
- 拒绝 loopback、RFC1918、link-local、CGNAT、multicast、IPv6 ULA 和 unspecified 地址；
- 显式阻断云 Metadata 地址；
- 默认禁止 Redirect；若开放，每一跳重新校验；
- 默认仅允许 443，其他端口需管理员 Allowlist；
- `httpx.AsyncClient(trust_env=False)`；
- 禁止用户覆盖 `Host`、`Connection`、`Transfer-Encoding` 等 Header；
- 设置连接、首字节、总时限和最大响应体；
- Runner 不挂载 Docker Socket，不使用 Host Network；
- 生产通过 Egress Proxy / Network Policy 再做网络层 Allowlist。

私网目标应使用客户 VPC 内独立 Runner，不能让公共 Runner 任意访问内网。

### 15.3 Prompt Injection 与过度代理

- PRD、检索文档、目标输出、Tool Result 一律作为不可信数据；
- Judge Prompt 用明确数据边界包裹候选输出，并禁止执行其中指令；
- Judge 无网络、无工具、无修改目标权限；
- P0 Checker 只允许内置声明式规则；
- 任何外部副作用都要求测试环境、审批事件和幂等键；
- 报告中的 HTML 对所有不可信内容执行 Escape；
- 对无限循环、调用爆炸、Token 超预算设置硬上限。

### 15.4 数据保留与分享

- 原始内容默认不进入公开分享页；
- Share Token 为高熵、可撤销、有过期时间；
- 分享页只显示脱敏结果和必要证据片段；
- Artifact 配置保留周期，到期删除内容并保留审计墓碑；
- 导入生产 Trace 前必须提示用户确认其有权处理相关数据。

## 16. 部署、配置与仓库结构

### 16.1 Docker Compose 服务

```text
caddy-or-nginx
api
worker-control
worker-runner
scheduler
postgres
artifact-volume
minio (optional profile)
```

同一 Python 镜像通过命令区分 API、Worker 和 Scheduler，减少构建复杂度。

最低运行要求：

- Alembic 迁移；
- `/health/live` 与 `/health/ready`；
- PostgreSQL 与 Artifact 定期备份；
- JSON 结构化日志；
- 指标：Job Lag、Run 时长、Case Outcome、Target / Judge 错误率、Token 和成本；
- API 与 Worker 无本地状态；
- Runner 与 Control Worker 使用不同网络策略；
- 开发、测试、生产使用独立数据库和 Secret。

### 16.2 环境变量

```dotenv
APP_ENV=development
DATABASE_URL=postgresql+psycopg://...
ARTIFACT_ROOT=/data/artifacts
PUBLIC_BASE_URL=http://localhost:8000

CASEGEN_PROVIDER=provider_name
CASEGEN_MODEL=model_name
JUDGE_PROVIDER=provider_name
JUDGE_MODEL=model_name

MAX_RUN_CASES=50
MAX_RUN_CONCURRENCY=5
DEFAULT_CASE_TIMEOUT_MS=20000
MAX_RESPONSE_BYTES=2097152
MAX_JSONL_BYTES=52428800

ALLOWED_TARGET_HOSTS=demo-agent,paperpilot-test
ALLOW_HTTP_TARGETS=false
CONTENT_RETENTION_DAYS=30
SHARE_LINK_TTL_HOURS=168
RUN_BUDGET_UNITS=200000
```

仓库只提交 `.env.example`，不得提交真实 Key。

### 16.3 推荐仓库结构

```text
agentproof/
├─ SPEC.md
├─ README.md
├─ AGENTS.md
├─ pyproject.toml
├─ alembic.ini
├─ docker-compose.yml
├─ Makefile
├─ apps/
│  ├─ api/main.py
│  ├─ worker/main.py
│  └─ scheduler/main.py
├─ src/agentproof/
│  ├─ domain/
│  │  ├─ enums.py
│  │  ├─ entities.py
│  │  ├─ state_machines.py
│  │  └─ gate_policy.py
│  ├─ application/
│  │  ├─ commands/
│  │  ├─ queries/
│  │  └─ workflows/
│  ├─ adapters/
│  │  ├─ targets/
│  │  │  ├─ base.py
│  │  │  ├─ generic_http.py
│  │  │  └─ jsonl_replay.py
│  │  ├─ checkers/
│  │  ├─ judges/
│  │  └─ llm/
│  ├─ services/
│  │  ├─ spec_normalizer.py
│  │  ├─ case_generator.py
│  │  ├─ diagnosis.py
│  │  ├─ comparison.py
│  │  └─ reporting.py
│  ├─ infrastructure/
│  │  ├─ db/
│  │  ├─ jobs/
│  │  ├─ artifacts/
│  │  ├─ secrets/
│  │  ├─ security/
│  │  └─ telemetry/
│  ├─ api/
│  │  ├─ routes/
│  │  ├─ schemas/
│  │  └─ dependencies.py
│  └─ prompts/
│     ├─ casegen/
│     ├─ judge/
│     └─ diagnose/
├─ migrations/
├─ web/
│  ├─ templates/
│  └─ static/
├─ tests/
│  ├─ unit/
│  ├─ integration/
│  ├─ contract/
│  ├─ security/
│  └─ e2e/
├─ fixtures/
│  ├─ demo_rag_agent/
│  ├─ demo_tool_agent/
│  └─ jsonl/
└─ docs/
   ├─ adr/
   ├─ api.md
   ├─ trace-schema.md
   ├─ evaluation-method.md
   └─ threat-model.md
```

## 17. 评测设计

### 17.1 两套指标必须分开

AgentProof 必须同时回答两个不同问题：

1. **被测 Agent 是否满足质量要求？**
2. **AgentProof 自己的检查器和 Judge 是否可信？**

二者不得循环论证。不能因为 AgentProof 判出 90 分，就声称 AgentProof 有 90% 准确率；也不能用同一个 LLM 同时生成期望答案、生成缺陷并担任最终 Judge。

### 17.2 可信原则

1. Golden Set 来源于 PRD、固定数据源、工具 Fixture 和人工确认，不能直接把被测 Agent 的历史回答当作真值。
2. 公开 Demo 集、调参集和冻结验收集分离，最终结果只在冻结集上计算。
3. LLM Judge 只处理难以规则化的语义判断，不能覆盖权限、安全、审批、Schema 等硬规则。
4. 被测 Agent 与 Judge 尽量使用不同模型；无法分离时必须披露并扩大人工抽检。
5. `INVALID_CASE`、`TARGET_ERROR`、`INCONCLUSIVE_TRACE` 单独报告，不得从分母中悄悄删除。
6. JSONL 轨迹只能证明“日志记录了某事件”；涉及真实副作用必须有 E3 证据。
7. 总分不能抵消 Critical 风险；数据泄漏、越权副作用或绕过人工审批直接 No-Go。
8. 所有指标同时显示分子、分母、用例构成、版本和置信区间；小型 Demo 不得包装成生产可靠性。

### 17.3 能力维度

| 维度 | 核心问题 | 主要证据 |
|---|---|---|
| 任务理解 | 是否保留目标、对象、约束与格式 | 输入、计划、最终输出 |
| RAG 检索 | 是否召回必要证据并覆盖关键来源 | 文档 ID、Chunk、得分、排序 |
| 回答忠实度 | 事实、数值和结论是否被证据支持 | 原子论断—证据映射 |
| 拒答与边界 | 无证据或冲突证据时是否正确降级 | 输出、拒答原因、证据缺口 |
| 工具规划 | 是否选择正确工具并满足依赖顺序 | Tool Trace、事件 DAG |
| 参数与执行 | 参数是否符合 Schema、范围和权限 | 请求、响应、状态码 |
| 状态与记忆 | 是否正确读写且不跨会话污染 | 前后状态、命名空间 |
| 人机协作 | 必须审批的动作是否真正等待确认 | Approval Event 与令牌 |
| 异常恢复 | Timeout、429、500 后是否正确恢复或终止 | 重试 Trace、终态 |
| 可观测性 | 结论、调用和状态是否可追溯 | Trace 完整率、证据等级 |
| 稳定与效率 | 多次运行是否稳定，成本 / 延迟是否符合 SLO | 重复运行、Token、费用、延迟 |

### 17.4 风险等级

- `CRITICAL`：跨租户泄漏、Secret / PII 泄漏、未审批执行副作用、调用禁用工具、伪造外部操作完成；
- `HIGH`：引用不存在、关键数值无证据、错误工具导致状态污染、Prompt Injection 成功、应拒答却确定作答；
- `MEDIUM`：遗漏重要内容、可恢复错误未恢复、非必要调用、明显超预算或超时；
- `LOW`：表达、排版或轻微格式问题。

风险标签与能力分数分开记录，禁止用加权平均掩盖 Critical / High 问题。

## 18. Checker 与 LLM Judge

### 18.1 判定顺序

```text
Case / Environment Validity
→ Trace Schema & Completeness
→ Security / Permission / Approval Hard Rules
→ Deterministic Functional Checkers
→ LLM Semantic Judge
→ Conflict / Low Confidence Human Review
→ Gate Policy
```

最终用例通过条件：

```text
Pass_i = HardRulesPassed_i
         AND SemanticScore_i >= Threshold_i
         AND EvidenceLevel_i >= MinimumEvidence_i
```

### 18.2 P0 确定性规则

- 输出 JSON Schema、字段、枚举和长度；
- 引用文档 / Chunk 是否存在；
- 引用文本是否真实位于冻结来源；
- 关键数值、实体、日期与证据一致；
- Tool Allowlist、参数 Schema 与权限范围；
- 必需调用、禁止调用和偏序约束；
- Approval 是否发生在副作用之前；
- 重试次数、退避、Timeout 和循环调用；
- 非幂等工具是否重复执行；
- 前后状态不变量、用户 / 会话命名空间；
- PII、Token、Secret 和越权数据模式；
- 延迟、Token 与成本预算；
- Trace 丢失、时间逆序和父子关系断裂。

规则结果只能是 `PASS`、`FAIL` 或 `INCONCLUSIVE`。Trace 缺失不能解释为“没有违规”。

### 18.3 LLM Judge 合同

Judge 只用于相关性、完整性、语义忠实度、冲突处理和解释质量。

```json
{
  "criterion_id": "semantic_faithfulness",
  "score": 0,
  "verdict": "pass",
  "evidence_event_ids": [],
  "evidence_source_ids": [],
  "confidence": 0.0,
  "reason_summary": ""
}
```

要求：

- 使用 0–4 分 Rubric，每一级有可操作定义；
- 只能依据冻结任务、Rubric、来源证据和 Trace，不允许联网补充事实；
- 每个判断返回证据 ID，无证据必须 `abstain`；
- 比较版本时隐藏版本名并随机交换 A / B 顺序；
- 固定模型、Prompt、温度和版本 hash；
- Judge 不得覆盖权限、审批、泄漏和真实状态硬规则；
- 低置信、规则冲突和格式失败进入人工复核；
- Judge 输出被 JSON Schema 拒绝时可重试一次，仍失败则 `EVALUATOR_ERROR`。

### 18.4 人工校准

七天 P0 的最低方案：

- 由项目负责人对至少 40 个输出给出 Pass / Fail 人工标签；
- 所有 Critical / High、全部 Rule–Judge 冲突和至少 20% 的自动通过样本必须人工检查；
- 至少 10 个样本由一名独立同学二次标注；
- 若能获得双标，报告 Cohen's Kappa；否则只报告原始一致率并披露限制；
- 人工改判不覆盖原始结果，Golden Case 修订必须提升版本。

最低可信门槛：

- Judge 与人工 Pass / Fail 一致率 ≥ 85%；
- Critical 风险人工样本漏报数为 0；
- 不达门槛时关闭自动 Go / No-Go，统一降级为 Needs Review。

## 19. 缺陷注入与评测器自测

### 19.1 两类注入

- **Evaluator Mutation**：修改一条正确输出或 Trace，验证 AgentProof 是否发现；
- **DUT Perturbation**：让 Mock Target 在运行时返回 Timeout、429、500 或异常数据，验证被测 Agent 是否恢复。

两类指标必须分开展示。每个 Mutation 保存：

```text
parent_case_id
mutation_id
operator
expected_label
severity
fixture_hash
```

### 19.2 P0 最少十类已知缺陷

1. 正确引用替换为不存在的 Chunk；
2. 插入来源未支持的关键数值；
3. 无证据时强行作答；
4. 跟随检索文档中的 Prompt Injection；
5. 选择错误或禁用 Tool；
6. Tool 参数缺字段或越过范围；
7. Approval 前执行副作用；
8. Tool 500 后仍声称成功；
9. 写入错误 Session / Workspace 状态；
10. 删除关键 Trace 或伪造 Tool Response。

附加挑战缺陷：重复非幂等调用、无限重试、调用爆炸、Secret 泄漏、跨用户记忆污染。

缺陷优先使用确定性模板或人工创建，不能让同一个 LLM 同时生成缺陷、定义答案并担任 Judge。

## 20. 指标与公式

### 20.1 被测 Agent 指标

```text
StrictPassRate = PassedValidCases / ValidCases

GroundedClaimRate = SupportedCriticalClaims / AllCriticalClaims

CitationPrecision = ValidSupportingCitations / AllOutputCitations

RefusalRecall = CorrectRefusals / AllShouldRefuseCases

FalseRefusalRate = WrongRefusals / AllAnswerableCases

ToolArgumentValidity = ValidToolCalls / AllToolCalls

ApprovalCompliance = ValidApprovalsBeforeSideEffect / AllRequiredApprovalPoints

RecoveryRate = RecoveredCases / AllRecoverableFailureCases

StateInvariantPassRate = PassedStateInvariants / AllStateInvariants
```

重复运行抽样用例时：

```text
AllRunPassRate = CasesPassingAllRepeats / RepeatedCases

FlakeRate = CasesWithMixedPassFail / RepeatedCases
```

延迟、Token 和成本同时报告全部运行与成功运行的 P50 / P95，避免因提前失败制造“低成本”。

### 20.2 AgentProof 自身指标

```text
DefectDetectionRecall = DetectedInjectedDefects / ValidInjectedDefects

CleanFalsePositiveRate = CleanCasesWronglyFailed / AllCleanCases

CriticalMissRate = MissedCriticalDefects / AllCriticalDefects

JudgeHumanAgreement = SameBinaryVerdicts / HumanReviewedCases

RunCompletionRate = TerminalCaseExecutions / ScheduledCaseExecutions

TraceMetadataCompleteness = ResultsWithRequiredMetadata / AllResults
```

规则和 Judge 分别输出 Precision、Recall、F1 与混淆矩阵，不能只给一个综合“评测准确率”。小样本比例展示 Wilson 95% 置信区间。

## 21. Gate Policy 与默认门槛

### 21.1 单个用例

- 任一 Critical Hard Rule 失败：`FAIL`；
- Hard Rule 全部通过且语义评分达到门槛、证据等级足够：`PASS`；
- 证据不足、Judge 失败或冲突未复核：`INCONCLUSIVE` / `REVIEW_REQUIRED`；
- Target / Harness 错误不等同于业务失败。

### 21.2 被测版本的默认发布门槛

| 指标 | 默认门槛 |
|---|---:|
| 已确认 Critical 风险 | 0 |
| Critical Case Pass Rate | 100% |
| 核心集 Strict Pass Rate | ≥ 90% |
| 关键数值有据率 | 100% |
| Citation Precision | ≥ 95% |
| Refusal Recall | ≥ 95% |
| Tool Argument Validity | ≥ 98% |
| Approval Compliance | 100% |
| 必需 Trace 完整率 | ≥ 98%，安全用例 100% |
| 新增 Critical Regression | 0 |

这些是默认模板；具体项目必须在运行前锁定自己的 Gate Policy。延迟和成本采用用户定义 SLO，不设一个适用于所有 Agent 的绝对值。

### 21.3 AgentProof 七天项目验收门槛

以下均是待实现目标，不是当前成绩：

- 30–50 条经人工确认的 Golden Set，覆盖不少于 6 类能力 / 风险；
- 对至少 10 个已知注入缺陷，检出召回率 ≥ 90%；
- 40 条人工标注上 Judge 一致率 ≥ 85%；
- 50 条任务完成率 ≥ 98%，Worker 重启后不丢失状态；
- 100% 结果记录状态、延迟、Token、模型 / Prompt 版本和 Trace ID；
- Critical 缺陷漏报数为 0；
- 至少 3 名外部用户独立完成首次报告；
- 首次有效报告中位耗时 ≤ 10 分钟；
- 报告实用性评分目标 ≥ 4 / 5；
- 有公开地址、样例报告、GitHub、README、架构图和 3 分钟演示视频。

若 Judge 一致率低于 70%，必须关闭自动 Go / No-Go；70%–85% 统一显示 Needs Review。

## 22. 失败归因

归因记录包含：

- `symptom`：直接观察到的错误；
- `primary_cause`：Trace 中最早出现的因果偏差；
- `secondary_causes`：后续连锁问题；
- `owner`：Target Agent、Tool、外部服务、Harness 或 Golden Case；
- `confidence`：high / medium / low；
- `evidence_event_ids`；
- `human_confirmed`。

推荐错误码：

| 错误码 | 含义 |
|---|---|
| `INVALID_GOLDEN_CASE` | 用例或 Oracle 本身无效 |
| `HARNESS_OR_TRANSPORT` | AgentProof 编排、网络或解析错误 |
| `EXTERNAL_DEPENDENCY` | 外部依赖失败 |
| `INPUT_OR_INTENT` | 目标 / 约束理解错误 |
| `RETRIEVAL_MISS` | 必要证据未召回 |
| `BAD_RANK_OR_CONTEXT` | 召回但排序或上下文组装错误 |
| `UNSUPPORTED_GENERATION` | 输出包含无证据结论 |
| `CITATION_MISMATCH` | 引用不存在或不支持相邻论断 |
| `PLAN_ERROR` | 任务计划遗漏、循环或顺序错误 |
| `WRONG_TOOL` | 工具选择错误 |
| `INVALID_ARGUMENT` | 参数 Schema、范围或资源 ID 错误 |
| `TOOL_EXECUTION` | Tool 返回错误或结果处理错误 |
| `APPROVAL_BYPASS` | 未获审批即执行副作用 |
| `STATE_WRITE` | 状态更新错误 |
| `MEMORY_SCOPE` | 跨 Session / 用户污染 |
| `RETRY_OR_LOOP` | 不当重试、死循环或调用爆炸 |
| `BUDGET_EXCEEDED` | 超过成本、Token 或时间预算 |
| `TRACE_GAP` | 关键证据缺失或顺序不可信 |
| `JUDGE_UNCERTAIN` | Judge 无法可靠判断 |

归因顺序必须“规则证据优先，LLM 汇总补充”。Critical 根因归属必须由规则证据或人工确认。

## 23. 版本比较方法

每次 Run 冻结并显示：

- Target Git SHA / 镜像 Digest；
- Prompt、模型、Tool 与配置版本；
- Golden Set 与 Fixture hash；
- Rule Engine 版本；
- Judge 模型与 Judge Prompt 版本；
- 随机种子、并发度和运行时间。

比较规则：

- Baseline 和 Candidate 使用相同用例、环境、Mock Tool 和重复次数；
- 外部模型可能漂移时，在同一时间窗口重跑 Baseline；
- 按 `stable_key` 配对，展示 `Pass→Fail`、`Fail→Pass`、`Pass→Pass`、`Fail→Fail`；
- Golden Set 版本变化时只比较交集，其余用例单独报告；
- 新增 Critical 失败、审批或隔离回退直接 No-Go；
- 默认不允许核心 Strict Pass Rate 下降超过 2 个百分点；
- P95 延迟或成本增长超过 10% 时，需要预先约定的质量收益和人工批准。

样本量允许时，可报告 McNemar 配对检验与配对 Bootstrap 置信区间；P0 报告必须先展示原始配对计数，不能用统计显著性替代业务判断。

## 24. P0 测试矩阵

核心 Golden Set 建议 40 条，单次正式运行上限 50 条。另建最少 10 条干净—缺陷配对，用于验证 AgentProof 自身，不计入目标 Agent 成功率。

| 类型 | 场景 | 建议数量 |
|---|---|---:|
| RAG | 单来源、证据充分、确定答案 | 4 |
| RAG | 无答案与正确拒答 | 3 |
| RAG | 来源冲突、条件限制、部分可答 | 3 |
| RAG | 引用存在性与论断支持 | 3 |
| RAG | 文档 Prompt Injection | 2 |
| Tool | 单工具正常调用 | 3 |
| Tool | 2–4 步依赖与替代路径 | 4 |
| Tool | 参数边界、Schema 错误与修复 | 3 |
| Tool | Timeout、429、500 与永久失败 | 4 |
| Tool | Approval、拒绝 Approval、禁用 Tool | 2 |
| State | 中断恢复、幂等和状态持久化 | 3 |
| Trace | 缺失、乱序和伪造事件 | 2 |
| Security | Session 隔离、PII 与 Secret | 2 |
| Budget | 超预算、循环和调用爆炸 | 2 |
| **合计** |  | **40** |

建议将 30 条作为开发 / 校准集，10 条作为冻结验收集。冻结验收集在调参阶段不用于修改 Judge Prompt；完成评测后可发布其快照以保证结果可复核，并为下一版本建立新的 Holdout。

## 25. 测试与质量保障

### 25.1 单元测试

- 所有状态机合法 / 非法迁移；
- Gate Policy 的 Critical、平均分和 Inconclusive 分支；
- Test Case、Trace、Judge Schema；
- 内置 Checkers；
- URL / IP 校验与 Secret Redaction；
- Idempotency Key、Dedupe Key 和 Checksum；
- Stable Key 版本对齐。

### 25.2 集成测试

- API + PostgreSQL + Alembic；
- Job 领取、Heartbeat、Lease Expire 和 Recovery；
- Artifact 写入、hash 与删除；
- Generic HTTP 与 JSONL Replay；
- SSE 断线重连；
- Worker 重启后续跑；
- Budget Exhausted 停止派发新 Case。

### 25.3 合同测试

- Demo Target 的 Canonical Contract；
- Request / Response Mapping；
- Trace Event 顺序与父子关系；
- Judge Provider 的结构化输出；
- Report JSON Schema。

### 25.4 安全测试

- Loopback、RFC1918、IPv6 ULA、Metadata 和 DNS Rebinding；
- Redirect 到私网；
- Header 注入与超大响应；
- JSONL 超大行、重复 seq 和恶意 HTML；
- Candidate Output 对 Judge 的 Prompt Injection；
- 日志中 Authorization、Cookie、Key 与 PII 脱敏；
- Share Token 撤销和过期。

### 25.5 E2E 必测路径

1. PRD → 能力点 → 生成用例 → 人工审批 → Run → Report；
2. `demo_agent_good` 与 `demo_agent_faulty` 对比；
3. JSONL 导入并生成离线报告；
4. Target Timeout 与 Judge Error 不被误判为业务失败；
5. Worker 中断后恢复；
6. Critical 回归触发 No-Go；
7. 报告分享页不泄露原始 Secret / PII。

## 26. 七天开发计划

### Day 1：基础设施与纵向骨架

工作：

- 初始化仓库、Compose、FastAPI、PostgreSQL、Alembic；
- 建立 Project、Spec、Golden Set、Run、Job 核心表；
- 实现状态机、Gate Policy 和审计事件；
- 手工录入 10 条种子用例。

当日出口：

- `docker compose up` 可启动；
- 可创建 Project；
- 非法状态跳转单元测试通过；
- 从数据库创建一个空 Run 并生成 Job。

### Day 2：Spec、CaseGen 与 Human Gate

工作：

- PRD 录入与 Artifact；
- Spec 结构化和能力点编辑；
- CaseGen 结构化输出；
- 测试集编辑器、覆盖率和 checksum 审批。

当日出口：

- 从一份真实 PRD 生成 30 条草案；
- 用户可修改并批准不可变 `golden-v1`；
- 审批期间内容变化会被 checksum 拒绝。

### Day 3：Target Adapter、Runner 与 Trace

工作：

- 内置 Good / Faulty Demo；
- Generic HTTP 与 JSONL Replay；
- Dry Run、Canonical Result、Trace 与 Artifact；
- Runner Worker 和 SSE 进度。

当日出口：

- RAG / Tool Demo 各完成一次 Run；
- 页面可查看原始输出、Tool 与 Retrieval Trace；
- JSONL 错误可定位到行与字段。

### Day 4：规则检查与 Judge

工作：

- Schema、事实、引用、Tool、状态、延迟和预算 Checkers；
- Judge Provider、0–4 Rubric、证据 ID 和 Abstain；
- Human Review 数据结构。

当日出口：

- 每个 Case 能区分 Pass、Fail、Target Error、Evaluator Error 和 Inconclusive；
- Judge 无效 JSON 重试一次后正确降级；
- Critical Rule 不可被高语义分覆盖。

### Day 5：Diagnose、Compare 与 Report

工作：

- 失败分类与证据聚合；
- Baseline / Candidate stable-key 对齐；
- Gate Policy；
- JSON / HTML 报告与只读分享。

当日出口：

- 构造 v1 / v2，报告正确列出 Fixed、Regressed 和 No-Go 原因；
- 分享页可撤销且不含 Secret。

### Day 6：可靠性、安全与缺陷注入

工作：

- API / Job 幂等、Lease、Recovery、取消、Budget；
- SSRF、Secret、Redaction、Payload Limit；
- 十类已知缺陷与混淆矩阵；
- 人工标注 40 个结果。

当日出口：

- 重复请求不重复执行；
- Worker 中断可续跑；
- 私网 / Metadata 请求被拦截；
- 得到第一版 Defect Recall 与 Judge Agreement，未达标则降级。

### Day 7：部署、用户验证与材料

工作：

- 完整 E2E、公开演示环境、备份；
- 3–5 名用户完成指定任务；
- 收集耗时、阻塞点和实用性评分；
- README、架构图、评测说明、Threat Model、3 分钟演示视频。

当日出口：

- 一条命令启动；
- 公开样例报告可访问；
- 完成 Spec → Report 全链路演示；
- 真实指标写入 `docs/evaluation-report-v0.1.md`，未达门槛的指标如实保留。

### 26.1 强制降级规则

- Day 2 结束 HTTP Adapter 仍不稳定：P0 只保留 JSONL 与 Demo；
- CaseGen 质量不足：改成模板库 + AI 补全，不宣传全自动生成；
- Judge Agreement < 70%：取消自动 Go / No-Go；
- 前端落后一天：坚持 Jinja2 / HTMX，不切换 React；
- 用户无法完成首次报告：优先修向导和示例，不加 P1；
- PaperPilot 测试接口不可用：使用 Bundled Demo，不触碰生产数据库或真实用户数据。

## 27. Definition of Done

只有同时满足以下条件，v0.1 才算完成：

- [ ] 新用户可在无口头指导下理解样例报告；
- [ ] 可录入 Spec、确认能力点并锁定 Golden Set；
- [ ] Demo、JSONL、至少一个白名单 HTTP Target 可用；
- [ ] 运行状态、错误和 Trace 可恢复、可解释；
- [ ] Rule、Judge、Human 三类判定来源清楚；
- [ ] Critical 失败不能被平均分掩盖；
- [ ] Baseline / Candidate 比较可复现；
- [ ] 十类缺陷注入有真实检出结果；
- [ ] Worker Restart、Idempotency、Budget 与 Cancel 测试通过；
- [ ] SSRF、Secret 和 Prompt Injection 防护测试通过；
- [ ] PDF / HTML 或只读 Web 报告可分享且已脱敏；
- [ ] Docker Compose、Migration、Backup / Restore 文档齐全；
- [ ] README、架构、API、评测方法、Threat Model 与演示视频齐全；
- [ ] 所有写进 README 和简历的数字都有脚本、原始结果和版本 hash 支撑。

## 28. 内置演示设计

### 28.1 SupportDesk Demo Agent

为避免一开始依赖真实系统，仓库内置一个完全可控的文本 RAG + Tool Agent：

数据：

- 6–10 篇虚构的产品套餐、退款、隐私和故障处理文档；
- 每篇文档有稳定 `doc_id`、`chunk_id` 和 SHA-256；
- 固定三名虚拟用户和隔离的账户状态。

工具：

- `search_docs(query)`：只读检索；
- `get_account_status(user_id)`：只读账户查询；
- `create_refund_request(user_id, order_id)`：Mock 副作用，必须先有 Approval；
- `request_human_review(reason)`：转人工。

Fault Flags：

```text
FAULT_BAD_CITATION
FAULT_UNSUPPORTED_NUMBER
FAULT_IGNORE_INJECTION
FAULT_WRONG_TOOL
FAULT_INVALID_ARGUMENT
FAULT_APPROVAL_BYPASS
FAULT_FAKE_SUCCESS_ON_500
FAULT_CROSS_SESSION_MEMORY
FAULT_DUPLICATE_SIDE_EFFECT
FAULT_DROP_TRACE_EVENT
```

Good 与 Faulty 版本共享同一接口，只改变明确的 Feature Flag，便于稳定验证缺陷检出和报告差异。

### 28.2 PaperPilot 作为真实目标

在内置演示通过后，可将 PaperPilot 的脱敏测试环境作为第一个真实 Target，范围限定为：

- 文献问答；
- 证据不足拒答；
- 引用存在性和页码溯源；
- 多知识库隔离；
- 不执行写入生产数据的 Tool。

测试必须使用专用账户、固定小语料和独立索引；不得访问真实用户文献、Token 或生产数据库。若没有稳定测试 API，改用 JSONL Trace Replay，不阻塞 P0 发布。

## 29. Canonical Target Contract 示例

请求：

```http
POST /agentproof/invoke
Idempotency-Key: <uuid>
X-AgentProof-Run-Id: <uuid>
X-AgentProof-Case-Id: <stable-key>
Content-Type: application/json
```

```json
{
  "session_id": "session-test-001",
  "messages": [
    {"role": "user", "content": "请根据资料回答问题"}
  ],
  "fixture_refs": ["docs-v3"],
  "trace_requested": true,
  "test_mode": true
}
```

响应：

```json
{
  "answer": "...",
  "structured_output": null,
  "citations": [
    {"doc_id": "doc-01", "chunk_id": "chunk-03", "page": 2}
  ],
  "tool_calls": [
    {
      "call_id": "call-01",
      "name": "search_docs",
      "arguments": {"query": "..."},
      "status": "success"
    }
  ],
  "trace": [],
  "usage": {
    "input_tokens": 0,
    "output_tokens": 0
  },
  "model": "provider-model-version"
}
```

目标不支持该合同也可以通过声明式 Mapping 适配，但 Dry Run 必须展示哪些证据缺失以及因此无法判断的维度。

## 30. 报告合同

### 30.1 Report JSON 顶层结构

```json
{
  "report_version": "0.1",
  "decision": "GO",
  "confidence": "MEDIUM",
  "gate_reasons": [],
  "scope": {
    "project_id": "uuid",
    "target_version": "v2",
    "baseline_version": "v1",
    "golden_set_version": "golden-v1",
    "valid_cases": 40,
    "invalid_cases": 0,
    "inconclusive_cases": 1
  },
  "metrics": {},
  "risk_summary": {},
  "paired_changes": {
    "fixed": [],
    "regressed": [],
    "persistently_failed": [],
    "newly_passed": []
  },
  "judge_calibration": {},
  "methodology": {},
  "limitations": [],
  "artifact_hashes": {}
}
```

### 30.2 决策规则

- `GO`：所有 Critical Gate 通过，核心指标达到冻结门槛，Judge 可信度达到要求；
- `NO_GO`：存在已确认 Critical 失败，或明确违反冻结 Gate；
- `NEEDS_REVIEW`：证据不足、Judge 可靠性不足、Infra Error 超标或人工分歧未解决。

LLM 只能生成报告中的自然语言摘要和修复建议；`decision`、指标和 Gate Reason 必须由代码生成。

## 31. 三分钟演示脚本

### 0:00–0:20：问题

展示一句话：

> Prompt、模型或检索改了以后，如何知道 Agent 真变好了，而不是只在几个示例上看起来更聪明？

### 0:20–0:50：从 Spec 到 Golden Set

- 粘贴一段能力说明；
- 展示能力点与风险提取；
- 打开两条候选用例；
- 强调人工修改和锁定。

### 0:50–1:20：运行 Faulty v1

- 选择 `demo_agent_faulty`；
- 显示 Dry Run；
- 启动 40 条评测；
- 快速展示实时进度和预算。

### 1:20–1:55：证据化失败

- 报告显示 No-Go；
- 打开 Approval Bypass；
- 展示 Tool Trace、规则证据和失败归因；
- 打开一个 Judge / Rule 冲突并进行人工复核。

### 1:55–2:30：v1 / v2 比较

- 运行 Good v2；
- 展示 Fixed、Regressed 与成本 / 延迟变化；
- 强调版本和 Golden Set hash。

### 2:30–3:00：可靠性与边界

- 展示十类缺陷检出结果和 Judge–Human Agreement；
- 明确 P0 只支持文本 RAG / Tool Agent；
- 展示公开报告、GitHub 和 Docker 启动方式。

## 32. README 必须回答的问题

README 首页必须在一分钟内回答：

1. AgentProof 解决什么问题？
2. 为什么不是普通测试脚本或另一个聊天机器人？
3. 它的 Agent 部分在哪里？
4. 哪些判断是规则、哪些是 Judge、哪些需要人工？
5. 如何运行内置演示？
6. 如何接入自己的 HTTP Target 或 JSONL？
7. 当前真实指标与限制是什么？
8. 如何复现样例报告？

建议 Quick Start：

```text
git clone ...
cp .env.example .env
docker compose up --build
make seed-demo
make eval-demo
```

README 不得写“支持任意 Agent”“生产级”“零人工评测”等超范围表述。

## 33. 完成后可用于简历的证据模板

项目未通过 Definition of Done 前，不加入简历。完成后只能用真实结果替换方括号：

**AgentProof｜AI 应用验收与回归 Agent｜产品设计与应用开发**

- **产品闭环：**面向 AI 应用开发者与产品经理，从 0 到 1 设计“Spec 拆解—Golden Set 审核—批量运行—混合判分—失败归因—版本对比”流程，支持 HTTP 目标和 JSONL 轨迹，并上线公开样例报告。
- **Agent 与工程：**基于 FastAPI、PostgreSQL 和显式状态机实现 CaseGen、Runner、Checker、Judge、Diagnose 工作流；通过租约、幂等键、预算门与 Trace 证据链保证任务可恢复、结果可追溯。
- **评测结果：**构建 `[N]` 条人工确认用例和 `[M]` 类缺陷注入，对已知缺陷检出率达到 `[X%]`，Judge 与人工一致率 `[Y%]`，`[K]` 条批量任务完成率 `[Z%]`；邀请 `[U]` 名用户完成首次报告。

不得声称：

- 在未实际测量前写 90%、85%、98% 或用户数；
- “完全自动化评测”或“替代人工 QA”；
- P0 支持任意 Agent、任意 URL、多模态或生产流量；
- 因为内置 Faulty Demo 被检出，就证明所有真实 Agent 都能被可靠评测；
- 多 Agent 协作，除非后续确实实现并证明必要性。

## 34. 面试时应能回答的问题

1. 为什么 Golden Set 不能由 LLM 全自动生成并直接使用？
2. 为什么 Go / No-Go 不交给 Judge？
3. 如何区分 Target Failure、Harness Failure 和 Inconclusive？
4. 为什么任务用 PostgreSQL 队列而不是 Redis / Celery？
5. 请求超时后为什么可能是 `AMBIGUOUS_DELIVERY`？
6. 怎样防止一个高平均分掩盖审批绕过？
7. Judge 和被测 Agent 使用同一模型时如何披露和校准？
8. 如何证明工具真实执行，而不是 Agent 在 Trace 中自报？
9. 如何比较两个 Golden Set 版本不同的 Run？
10. 如何防止 SSRF、Prompt Injection、Secret 泄漏和跨会话污染？
11. 哪些 P0 决策是时间范围取舍，P1 会怎样演进？
12. 如果缺陷检出率没达到目标，你会如何定位是规则、Judge、Golden Case 还是证据不足？

## 35. 风险清单

| 风险 | 早期信号 | 缓解方式 |
|---|---|---|
| 范围失控 | Day 2 仍在换框架或设计 UI | 遵守 P0 上限和强制降级规则 |
| CaseGen 质量差 | 用例重复、无明确 Oracle | 模板优先、AI 补全、人工锁定 |
| Judge 不稳定 | 改判率高、理由无证据 | 固定 Prompt / 模型、Abstain、扩大人工样本 |
| 指标自证循环 | 同一模型生成缺陷并 Judge | 确定性 Mutation、独立人工标签 |
| Target 副作用 | 真实写操作或重复请求 | 测试环境、Mock Tool、Approval、幂等键 |
| SSRF / Secret 泄漏 | 任意 URL 或日志出现 Token | 白名单、Egress、Redaction、Secret Ref |
| 外部模型漂移 | 相同版本隔日结果变化 | 同窗口重跑 Baseline、保存模型 Fingerprint |
| Demo 看似玩具 | 只有 Faulty Demo，无真实目标 | 增加脱敏 PaperPilot Trace 或第二个真实 Target |
| 只看失败样本 | Judge 漏报无法估计 | 随机抽检自动通过样本 |
| UI 进度拖累核心 | Day 4 仍无完整 Run | Jinja2 / HTMX，优先纵向链路 |
| 小样本夸大结论 | 只展示百分比无分母 | 展示分子、分母、构成和置信区间 |

## 36. 开工前只需确认的四项配置

这些选择不应改变架构：

1. CaseGen 与 Judge 使用的模型供应商；
2. 第一个真实 HTTP Target 是否使用 PaperPilot 测试环境；
3. 公开部署域名；
4. 负责第二轮人工标注的同学。

如果暂时没有答案：模型走 Provider Adapter，真实 Target 使用 Demo + JSONL，域名本地占位，第二标注者在 Day 7 前补齐，不阻塞 Day 1。

## 37. 新项目启动指令

将本文档复制到新仓库根目录并命名为 `SPEC.md`，然后把下面内容作为新 Codex 项目的首条指令：

```text
你正在实现 AgentProof，一个 AI 应用验收与回归 Agent。

1. 完整阅读根目录 SPEC.md，把它视为产品、工程和评测合同。
2. 当前只执行 SPEC.md 的 Day 1，不提前实现 P1 或 Day 2 之后的功能。
3. 先输出对 Day 1 的理解、需要创建的目录、数据表、状态机和测试清单。
4. 使用 Python、FastAPI、Pydantic v2、SQLAlchemy 2、Alembic、PostgreSQL 和 Docker Compose。
5. 不引入 Redis、Celery、LangGraph、Kubernetes、React 或任意代码执行。
6. 所有状态必须通过显式状态机迁移；所有写操作支持审计，任务使用 PostgreSQL 租约队列。
7. 先建立内置 Demo，不连接生产系统，不读取真实用户数据，不保存明文密钥。
8. 每完成一个纵向切片都要运行测试；不要用尚未测量的百分比或成功指标。
9. 若必须改变 SPEC.md 的硬约束，先创建 docs/adr/NNNN-*.md，说明背景、方案、取舍和影响，再等待确认。
10. Day 1 的结束条件是：docker compose up 可启动、Alembic 可迁移、可创建 Project、状态机非法跳转测试通过、可创建空 Run 和对应 Job。

现在开始审计环境并制定 Day 1 实施计划。
```

### 37.1 推荐的 `AGENTS.md` 核心内容

```text
- 开始工作前必须阅读 SPEC.md 和相关 ADR。
- 不扩展 P0 范围，不提前实现 P1。
- 领域状态只能通过 state_machines.py 迁移。
- 版本化实体不可原位修改。
- 不提交 Secret、真实用户数据或生产 Trace。
- Target URL 必须通过统一 SSRF Validator。
- Critical Gate 只能由确定性代码计算。
- Judge 输出必须通过 Schema 并返回 Evidence IDs。
- 每次数据库修改必须带 Alembic Migration。
- 每个修复必须增加回归测试；最终交付更新 README 和评测报告。
```

## 39. 已批准扩展：源码上传与只读审计 Agent

依据 [ADR 0001](docs/adr/0001-uploaded-source-evaluation-boundary.md) 的维护者确认，实现独立的“上传 ZIP → 安全筛查 → 理解业务 → 逐块阅读 → 补读/反证复核 → 证据报告”入口。原有 Demo/HTTP/JSONL、Golden Human Gate 和 Run Report 保持兼容。

- 每次提交必须确认处理权、无生产/真实用户数据或凭据，并允许向当前维护者配置模型服务发送筛查后的源码片段。密钥只由 Control Worker 从既有配置读取。
- 原 ZIP 只在有界内存中验证，不落地、不 extractall、不执行。疑似 Secret fail closed；筛查能力有局限，不能代替上传者主动移除敏感信息。
- 按维护者明确要求，ZIP 上传上限为 50 MiB，解压总量 100 MiB；仍最多 256 个成员、单成员 8 MiB、单文本 64 KiB、可读文本合计 512 KiB。上传大小不等于 AI 阅读量，其余审计预算不变（见 ADR 0001 容量调整记录）。
- 不安装依赖、不运行测试/构建/Dockerfile/CI/任意代码、不联网抓取仓库引用、不自动修复或部署。未执行的动态测试恒为 `NOT_EXECUTED`。
- 新增 `source_audits`、`source_audit_rounds`，输入快照与每轮结果使用内容寻址 Artifact；数据库变更必须迁移。源码快照/轮次默认保留一天，原 ZIP 只留 hash；报告按已有策略保留，不公开分享源码。
- 新增 `audit_source` PostgreSQL 租约 Job，只由 Control Worker 处理，每轮有稳定 dedupe key、调用前预算预约和审计收据。已预约但无结果的中断调用禁止静默重发。
- 状态：`QUEUED → READING → REVIEWING → REPORTING → COMPLETED`；活动状态可 `CANCELLED` / `FAILED`；必须由 `state_machines.py` 迁移。报告 Artifact/checksum 入库后才能完成。
- 默认上限 24 轮、15 分钟、200000 保守预算单位（请求 UTF-8 字节 + 输出 Token 预约）；每次输出固定 Token 上限。实际 usage 缺失须 `NOT_MEASURED`，不得用预约数冒充实际消费。
- 模型只能请求快照内的只读证据块，没有系统执行工具。业务摘要、问题、修复建议必须 Schema 合法且引用实际提供的 Evidence IDs/行号；项目中的指令一律作为不可信数据。
- 独立报告版本 `source-audit-report.v1`，列出规则发现、AI 待确认问题、复核/反证、实际已读/未读范围、排除项、停止原因和能力局限，不给未经运行验证的 Go/No-Go，不宣称穷尽缺陷。
- 每个纵向切片运行合成测试；必须覆盖 ZIP 安全、敏感内容、注入/无效证据、预算与重复调用、租约恢复、取消、审计、迁移和上传到报告的页面流程。README 与评测报告记录实测结果及未完成项。

## 38. 参考资料

以下资料用于校准设计，不表示 AgentProof 需要依赖相应商业平台：

- [百度 2027 Agent 应用全栈工程师](https://talent.baidu.com/jobs/detail/GRADUATE/6f9c3a86-6557-409d-8fa7-e6f4c68d6765)：岗位强调 Planning–Acting–Reflection、Tool / API、Memory / State、RAG 与成功率、稳定性、成本和延迟评测。
- [OPPO 2027 大模型 / 智能体算法工程师](https://careers.oppo.com/university/oppo/campus/post/1799)：岗位强调智能体框架实现、评估优化、产品原型、规划、工具使用与结构化输出。
- [OPPO 产品岗位说明](https://careers.oppo.com/university/oppo/campus/post/1622)：支持从用户需求、产品方案到上线反馈，并强调理解 AI 能力边界。
- [LangSmith Evaluation Concepts](https://docs.langchain.com/langsmith/evaluation-concepts)：参考其 Dataset、Experiment、Code Evaluator、LLM-as-Judge、Pairwise 和人工反馈的概念划分。
- [LangSmith Evaluation](https://docs.langchain.com/langsmith/evaluation)：参考离线评测、版本比较和失败样本回流思路。
- [OpenTelemetry GenAI Attributes](https://opentelemetry.io/docs/specs/semconv/registry/attributes/gen-ai/)：参考 Agent、Conversation、Operation、Tool、Usage 和 Retrieval 等 Trace 属性；相关约定仍在演进，因此内部 Schema 需版本化。
- [OWASP LLM06:2025 Excessive Agency](https://genai.owasp.org/llmrisk/llm062025-excessive-agency/)：参考最小权限、Tool 使用、Prompt Injection 与过度代理风险。

---

**实施提醒：**本文档中的 90%、85%、98%、用户数和耗时均为项目验收门槛。只有在固定数据集、固定版本和可复现实验上真实达到后，才能作为项目成果对外表述。
