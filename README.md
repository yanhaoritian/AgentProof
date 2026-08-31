# AgentProof

AgentProof 是面向文本型 RAG / 工具调用 Agent 的验收与回归系统：把 PRD 变成可人工审核的 Golden Set，在冻结配置上运行目标版本，用规则、Judge 与人工复核形成证据化报告，并比较 Fixed / Regressed。它不替代人工发布决策，也不会自动修改或部署被测系统。

当前 P0 内置完全合成的 SupportDesk Demo，并支持维护者白名单 Generic HTTP 与仅标记为 `fully_synthetic` 的 JSONL Replay。默认不连接生产系统、不读取真实用户数据、不保存明文密钥，也不执行目标提供的任意代码。

## 新入口：上传项目，自动生成代码审计报告

已按 [ADR 0001](docs/adr/0001-uploaded-source-evaluation-boundary.md) 的批准新增本地源码审计。启动更新后的本地服务，打开 [源码审计](http://127.0.0.1:8000/source-audit)：

1. 选择移除凭据、生产数据和依赖目录后的项目 ZIP。
2. 确认有权处理源码，并同意把筛查后的片段交给当前配置的模型服务。
3. 点击开始；系统理解业务、逐块阅读、补读证据、寻找反证，最后自动展示并提供下载报告。页面可刷新恢复，也可取消。

不用再为源码审计填写被测 Agent 的 Endpoint、创建 Golden Set 或手动启动各阶段。已有模型服务配置直接复用；只有 Control Worker 持有密钥。没有配置模型时只生成有限静态观察，明确显示 AI 尚未审阅，不假装 AI 已完成。

当前限制：ZIP 50 MiB（52,428,800 字节）、解压总量 100 MiB、最多 256 个成员、单成员 8 MiB、可读单文本 64 KiB、可读文本合计 512 KiB。上传 50 MiB 不代表能审阅 50 MiB 源码；超出可读文本限制仍会拒绝，依赖、构建产物和敏感数据应先移除。默认最多 24 次调用、15 分钟、200000 保守预算单位。超出审阅预算会保留部分报告和未读清单。默认只提供 Python 专用静态规则，其他受支持文本由 AI 阅读。

审计是有任务内记忆的只读单 Agent：AI 给出业务理解、疑似问题、下一轮补读请求和复核意见；程序选择实际证据块、校验结果、保存进度并控制预算与停止。它会分轮阅读和反证复核，最后合并静态规则观察与 AI 结果；不是一次性问答，也不是多 Agent 协作。

**这是只读源码审计，不会运行上传代码或测试。** 报告中的 AI 问题需要人工确认，动态测试始终 `NOT_EXECUTED`；不承诺找出全部缺陷。JUnit/Coverage/SARIF 结构化证据导入尚未实现。原 ZIP 不落盘，筛查后源码和逐轮记录默认保留一天，报告按现有保留策略保存。公开环境禁用此入口。详见 [源码审计使用与安全说明](docs/source-audit.md)。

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

需要 Docker Desktop / Docker Compose v2。默认配置使用离线 `template` provider，不需要 API key。

公开源码仓库：[yanhaoritian/AgentProof](https://github.com/yanhaoritian/AgentProof)。首次使用先下载项目并进入目录：

```powershell
git clone https://github.com/yanhaoritian/AgentProof.git
cd AgentProof
```

### 本地启动：一条命令

日常本地使用不再需要先复制 `.env` 或手工组合 Compose 参数：

```powershell
.\scripts\local-up.ps1
```

脚本只生成一个被 Git 忽略、且不含 Secret 的本地 Target policy；应用镜像只构建一次，然后迁移数据库、重建各角色并核对同一镜像 provenance。已有 `agentproof` PostgreSQL 与 Artifact 命名卷会保留。脚本会拒绝继承测试数据库、E2E、Compose、provider、Target Secret 等进程级覆盖，也不会接收、使用、写入或打印 API key/Target Secret。成功后直接打开提示中的 <http://127.0.0.1:8000/ui/test-my-agent> 即可。

启动成功不再只表示 API 端口可访问。`/health/ready` 会同时确认数据库以及 `worker-control`、`worker-runner`、`scheduler` 三个后台角色仍在线，并与当前代码、镜像和非密钥兼容配置一致。启动脚本最多等待 120 秒；若角色缺失、过期或不兼容，会停止并只显示脱敏的角色状态，不会无限等待或输出密钥、Endpoint、PID、主机名和内部指纹。

如果已经知道自己的测试 Endpoint，可让启动脚本同时生成明确的 Host 与 Port 白名单集合：

```powershell
# 经授权的远程 HTTPS 测试环境
.\scripts\local-up.ps1 -TargetEndpoint https://agent-test.example/invoke

# 宿主机上的只读/Mock Agent；HTTP 或命名私网必须显式确认
.\scripts\local-up.ps1 `
  -TargetEndpoint http://host.docker.internal:8080/invoke `
  -AllowPrivateHttp
```

`-TargetEndpoint` 拒绝 userinfo、query、fragment、loopback、Metadata、私网 IP literal、混合 DNS 与非法 Host/Port；保存和每次实际调用前仍会由应用的统一 SSRF Validator 再校验。这个参数只配置连通策略，不会启动、导入或执行你的 Agent 代码。

### 日常体验：一个按钮

如果当前数据库已经有一次通过正式 Human Gate 的内置 Demo 收据，本地启动后打开 <http://127.0.0.1:8000/>，点击“**一键运行内置 Demo**”。系统会自动：

1. 严格复核历史 publication、Fixture/Golden checksum、HUMAN approval audit、Good/Faulty Target 身份和报告 Artifact；
2. 通过既有 PostgreSQL 租约队列运行 Faulty baseline；
3. 仅在 baseline 报告真实落库后创建 Good candidate；
4. 在比较报告通过 checksum 与归属校验后自动打开。

相同 Fixture 内容不会重复要求 reviewer ID；Fixture digest 变化后会安全停止，并要求维护者重新完成 Human Gate。快速体验只生成本地体验报告，不会发布样例、导出正式证据或自动创建分享链接。若运行环境启用了外部 Judge，入口也会安全禁用，避免误用凭据或外呼。

已有项目可从 <http://127.0.0.1:8000/ui/projects> 直接恢复；页面会按持久状态只给出一个下一步。Run 捕获结束后仍会继续跟进 Checker、Judge、归因和报告阶段，无需手工刷新。

### 测试自己的 Agent：一页接入

本地服务启动后打开 <http://127.0.0.1:8000/ui/test-my-agent>。对于已有 APPROVED Golden Set 的项目，日常测试一个新版本只需：

1. 选择已批准的测试标准；
2. 填写版本名称和测试环境 Endpoint；
3. 选择“快速冒烟”或“完整验收”，确认只读测试环境，然后点击“校验配置并开始测试”。

页面关闭不影响执行；PostgreSQL 租约任务会继续完成：

```text
统一 SSRF 校验 → 单例 Dry Run → READY → 冻结 Run/预算/Gate → Checker/Judge/归因 → checksum 校验报告
```

如果项目还没有测试标准，从页面里的“创建测试标准”开始。Spec 能力确认仍由人完成；Golden Set 在一个连续页面展示全部 Case，先提交逐条审核，再用第二个独立操作批准 exact checksum。系统不会代签 Human Gate。批准后会直接进入快速接入页。

#### Endpoint 是什么，去哪里找

Endpoint 是“被测 Agent 后端接收一条测试消息并返回 JSON 回答”的完整调用地址，不是 AgentProof 地址、网页聊天地址或 Judge 模型地址。通常可以在被测项目自己的 `/docs`、OpenAPI 文档或后端 `POST` 路由中找到，例如 `/invoke`、`/chat` 或 `/agentproof/invoke`。页面内置三种真实请求/响应预览：AgentProof Canonical、OpenAI-compatible chat shape 和 Generic JSON answer。

如果现有 Agent 只有前端页面、SDK，或供应商接口要求在请求里传模型和密钥，应先在被测项目中增加一个只读、固定模型、专用于测试的薄路由；不要把供应商密钥粘贴到本页。

Runner 在 Docker 容器中发请求，因此 Endpoint 取决于 Agent 所在位置：

| Agent 所在位置 | Endpoint 例子 | 需要注意 |
|---|---|---|
| 与 Runner 共享 Docker 网络 | `http://my-agent:8080/agentproof/invoke` | 使用 Compose 服务名，不要写 `127.0.0.1`；服务还需接入 Runner 可达网络 |
| Windows / macOS 宿主机 | `http://host.docker.internal:8080/invoke` | 使用 Docker Desktop 的宿主机命名地址；不要写 `localhost` |
| 远程测试环境 | `https://agent-test.example/invoke` | 使用经授权的公网 HTTPS 测试域名，不要填写生产接口 |

这三种 URL 都只是格式示例，不能绕过白名单。远程 HTTPS 或宿主机服务优先使用上方 `scripts/local-up.ps1 -TargetEndpoint ...`，让脚本生成并应用被 Git 忽略的非敏感窄策略；不要用 `docker compose restart`，因为它不会重新读取环境配置。命名的本地 HTTP / 私网服务还必须显式传入 `-AllowPrivateHttp`。`ALLOW_HTTP_TARGETS=true` 是更宽的开发开关，日常接入不需要开启。

若 Agent 在另一个 Docker 网络，除生成 Host/Port 策略外，还需由维护者把**已经运行的测试服务**与 AgentProof 的 API/Runner 接入同一个明确网络；AgentProof 不会构建或执行该服务的代码。公网 HTTPS Host 不应进入 HTTP/private 例外。

保存时和每次调用前都会重新执行统一 SSRF 校验；loopback、Metadata、特殊用途地址、混合/重绑定 DNS、未授权私网、redirect、URL userinfo、query 和 fragment 都会被拒绝。首版只发送 `POST` JSON，不执行 SDK、脚本、模板或任意代码。认证只能选择 `env:AGENTPROOF_TARGET_SECRET_*` 引用，表单不接收或回显明文密钥。Endpoint 必须是已授权、只读或 Mock 的测试环境，不得包含真实用户数据或生产 Trace。

#### Human Gate 什么时候需要再做

- 内置 Demo Fixture：真实维护者只需对一个 exact Fixture digest 完成一次审核；相同 digest 的后续本地演示复用已验证收据。Fixture 内容或 digest 改变后必须重新审核。
- 自己项目的 Golden Set：一个 Human Gate 包含“逐条审核”和“批准 exact checksum”两个独立操作，但每个不可变 Golden Set 版本只完成一次。之后可用同一批准版本测试多个 Agent 版本、重复运行 SMOKE/FULL，无需逐次批准。
- 修改 Case、Checker、Rubric 或 Fixture 会产生新的 checksum/版本，必须重新审核；系统不会把旧批准迁移到新内容。

Reviewer ID 不是从某个网站领取的账号，而是维护者自行管理的稳定 opaque 标识，例如 `reviewer-ops-01`。它不得包含姓名、邮箱或凭据。

#### SMOKE 与 FULL 的精确含义

- **快速冒烟（SMOKE）**：静态预检后，服务器选择 1 条在当前 Generic HTTP 证据条件下可形成二元结论的 Case，并冻结其 ID；正式 Run 只执行这一条，此外还会先执行 1 次 Dry Run。它只确认接入和这一条 Case 的评测链路，不代表整套 Golden 验收。
- **完整验收（FULL）**：冻结并运行所选 Golden Set 的全部已批准 Case，此外也会先执行 1 次 Dry Run。证据等级不满足的 Case 会如实进入“不确定/需复核”，不会被删除或补造成通过。

浏览器不能把 FULL 缩成任意子集。Run 页和报告页都会显示 `SMOKE/FULL` 以及“实际运行数 / Golden 总数”；SMOKE 报告使用“冒烟通过/未通过/需复核”，保留醒目范围提示，并提供运行完整验收的入口。

#### 用报告测试下一个版本

只有 guided HTTP 的 `SMOKE/FULL` 报告会提供此入口：

- SMOKE 报告有两个不同动作。“运行完整验收”锁定本报告的 exact Golden Set、打开一个新的独立 FULL 配置，但不把单 Case 冒烟当作比较基线。“用相同冒烟范围测试下一版本”才会把这次 SMOKE Run 作为 baseline，并复用同一条 Case。
- FULL 报告提供“用相同完整范围测试下一版本”，把这次 FULL Run 作为 baseline。

回归入口只接受同项目中已 `COMPLETED`、Report v0.2 checksum 有效且报告范围与冻结 Run 一致的 baseline。服务器锁定同一个 Golden Set 版本、精确 Case IDs/stable keys、SMOKE/FULL 范围、超时、并发、预算指标与上限、Judge 开关、Gate 和完整评测 Harness；候选版本不能偷偷换口径。FULL CTA 和 baseline 参数若指向不匹配的 exact Golden，页面会失败关闭，不会回退到“最新版本”。

回归页会显示 baseline Run、报告 checksum 和冻结范围。若启用 Judge，候选还必须使用同一 evaluator identity，并复用 baseline 已冻结的校准快照，不能让后来新增的人工标签悄悄改变两次 Run 的比较口径。

Endpoint、Header、Secret Ref 和 Secret 值不会从 baseline 复制或回显。用户只为新 Agent 版本填写新的测试 Endpoint、版本信息和需要的认证引用；若报告、Golden、Case 或 Harness 漂移，系统会在创建候选正式 Run 及其执行 Jobs 前拒绝，不能生成一个伪装成可比的报告。成功创建后，普通比较链路按 stable key 展示 Fixed、Regressed、Persistently Failed 和 Newly Passed。

#### 预算为什么要求 Token 遥测

一页接入会冻结 `budget_metric=total_tokens`。Dry Run 必须返回可解析的非负输入/输出 Token 数，例如 Canonical/Generic 的 `usage.input_tokens` + `usage.output_tokens`，或 OpenAI-compatible shape 中可映射的 `prompt_tokens` + `completion_tokens`；否则正式 Run 不会创建。

正式 Run 按已送达或交付状态不明的调用累计 Token。达到预算后，尚未派发的 Case 标记为 `SKIPPED`；如果正式响应后来缺失冻结指标的 Token 遥测，预算转为 `NOT_MEASURED`，后续 Case 同样失败关闭，不会继续无上限调用。通用 Run API 和旧快照仍可能冻结 `cost_units`，报告会显示实际使用的预算指标，不能混用两种单位。

#### 失败后怎么继续

- 表单校验失败时，只保留通过结构校验且不含 credential-like 内容的名称、Endpoint 和 Mapping；Header、Secret Ref、Secret Header 与确认勾选会清空。
- Dry Run 或正式 Run 启动失败时，进度页提供“保留原测试口径，创建修正版本”。服务器从失败 Job 精确恢复并复核原 Golden/checksum、Dry Run Case、SMOKE/FULL、Case IDs、预算、Gate、Judge 开关和 baseline；浏览器不能改写这些字段。只需修正 Endpoint、Mapping、版本元数据和新的认证引用。
- 旧 TargetVersion 始终保持不变；修正会在同一 Target 下创建新版本。Header、Secret Ref、Secret Header、幂等声明及三个安全确认不会从失败版本复制或回显，必须重新填写/确认。
- Dry Run 成功但后续启动失败时，成功的 Dry Run 证据仍保留；失败页不会为了掩盖启动问题而重复调用 Agent。
- 关闭进度页不会取消任务。进度页自动刷新；Run 页使用持久化 SSE 游标，断线后可重连，并会继续显示 Checker、Judge、归因和报告阶段，不用把“输出已捕获”误认为报告已完成。
- 若必需的后台角色缺失、过期或配置不一致，进度页会停止自动轮询并给出具体角色提示；任务仍保存在 PostgreSQL，恢复服务后手工点击“重新检查”即可，不要重复提交同一个测试。
- 已完成 Run 的可安全重试失败项会创建一个新的子 Run；源 Run、原始自动结果和已冻结报告不会被原位修改。

Advanced 区域可调整超时、总 Token 预算、Judge 和确定性 Gate；一页接入当前并发固定为已实现的 1。界面不会显示未测量的百分比进度，而是显示持久化状态机阶段和已捕获 Case 数。

### 可选：启用外部 AI Judge

默认 `template` Judge 是离线、确定性的合同实现。要让语义 Rubric 调用一个支持 OpenAI Responses `POST /v1/responses` 与严格 Structured Outputs 的外部模型，可在启动 Compose 的同一 PowerShell 进程中注入配置，不要把密钥写入仓库：

```powershell
$env:JUDGE_PROVIDER = "openai"
$env:JUDGE_MODEL = "your-fixed-model-id"
$env:OPENAI_BASE_URL = "https://your-provider.example"
$env:OPENAI_API_KEY = "<runtime-only-secret>"
docker compose -p agentproof -f docker-compose.yml up --build -d --wait
```

Compose 会把 provider、model 和非密钥 Base URL 作为 control 配置提供给 API 与 Runner，使它们能计算同一个 keyless descriptor；Run 只冻结 endpoint hash，不保存原始 URL。实际 Judge 外呼和 `OPENAI_API_KEY` 只存在于 `worker-control`。Control Worker 启动和每次 Judge 外呼前都会校验运行时 descriptor 与 Run 快照，配置不一致时在网络调用前失败关闭。原始 Base URL、密钥和 Authorization 不写入 Run、Job、Audit 或报告。外部 Judge 密钥缺失时，Control Worker 仍会继续处理规则、归因和报告；需要 Judge 的 Job 会以固定、脱敏的 provider-unavailable 错误收敛，而关闭 Judge 的 Run 仍可完成。

Judge 只处理带语义 Rubric 且证据足够的 Case，输出必须通过 Schema 并引用冻结 Evidence IDs；Critical Gate 仍由确定性代码计算。新的外部 evaluator fingerprint 在没有真实人工校准时保持 `NOT_MEASURED`，因此报告会降级为 `NEEDS_REVIEW`，不会把一次模型打分包装成自动发布结论。

### 首次可信初始化：维护者一次

全新数据库没有可复用的正式收据。真实维护者必须先完成下面的一次性初始化；Web 页面不会代签或采集 reviewer ID：

```powershell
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
- 测试自己的 Agent：<http://127.0.0.1:8000/ui/test-my-agent>
- 快速体验：<http://127.0.0.1:8000/ui/quick-demo>
- 项目恢复：<http://127.0.0.1:8000/ui/projects>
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
- **Generic HTTP**：只允许维护者配置的 host/port；统一 SSRF 校验会拒绝 loopback、metadata、重绑定、未授权私网和所有 redirect。Secret 仅保存 `env:` 引用，并只注入 Runner；见 [运行时 Secret overlay](ops/examples/runner-secret.override.example.yml)。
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

### 工作区清理边界

源码树中的 `__pycache__/` 和根目录 `.pytest_cache/` 是可再生成的开发缓存。清理前应核对实际路径、Git 跟踪状态及目录内文件，不跟随链接，也不把整个项目作为递归删除目标。

`.env`、`.venv/`、`.git/`、`artifacts/` 和 `backups/` 默认保留：分别承载本地配置、可用运行环境、版本历史、运行证据和恢复数据。被忽略或尚未提交不代表无用；新功能源码、完整迁移链、测试、文档和静态资源不能按文件年龄删除。不要用 `git clean -fdx` 清理这个工作区。

## 范围与诚实声明

P0 只面向文本 RAG / 工具调用 Agent 和测试环境。它不声称支持任意 Agent、任意 URL、多模态、生产流量、零人工评测或生产级成熟度。公网地址、3–5 名外部用户、真实 40 条人工 Judge 校准和演示视频只有在实际完成并保存原始证据后才会标为完成。
