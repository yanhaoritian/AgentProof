# ADR 0001：上传源码包与不可信代码执行边界

- 状态：Proposed（待维护者确认）
- 日期：2026-08-31
- 决策范围：产品入口、Artifact、安全边界、任务队列、报告合同

## 背景

希望把 AgentProof 的主要使用逻辑调整为：用户上传项目源码 ZIP，系统执行多类测试，最后输出报告，明确哪些能力没有真正实现、哪些测试失败、哪里仍有风险。

这与当前 `SPEC.md` 的硬约束存在直接冲突：

- §0、§4.3 将任意代码、Shell 和浏览器执行排除在 P0 外；
- §4.4 明确规定“不接收附件”；
- §4.1 只允许内置 Demo、JSONL Replay 和维护者白名单 HTTP 三种目标来源；
- §13.2 禁止用户上传 Python、动态 import 或任意回调；
- §15.2 要求 Runner 不挂载 Docker Socket、不使用 Host Network；
- §8.1 要求控制面与执行面分离，并禁止真实外部副作用。

上传 ZIP 后运行其测试、构建脚本、包安装脚本或 Dockerfile，本质上都会执行不可信代码。当前 `worker-runner` 能安全调用白名单 HTTP Target，但不是不可信代码沙箱；现有 Docker Compose 也不是针对敌对租户代码设计的安全边界。

因此，本 ADR 先定义可选方案与不可越过的边界。在 ADR 被明确接受前，不新增上传接口，不解压用户文件，也不执行任何用户代码。

## 产品目标

1. 用户通过一个入口提交待检查项目，不需要理解 AgentProof 的内部工作流。
2. 报告区分：
   - 有确定性证据证明未实现；
   - 测试真实失败；
   - 测试或覆盖证据缺失；
   - 静态风险或合同不匹配；
   - 当前证据无法判断。
3. 每个结论必须引用文件、行号、测试收据或 Artifact ID。
4. 不把“没有测试”“没有被扫描到”错误表述成“功能一定没实现”。
5. Critical 结论与最终 Gate 仍由确定性规则或人工确认计算，不能由 LLM 单独决定。

## 非目标

- 不支持生产源码、真实用户数据或生产 Trace；
- 不接受或注入仓库 Secret、云凭据、SSH Key、包仓库 Token；
- 不执行用户提供的任意 Shell 命令、Dockerfile、Compose 文件、CI 文件或安装脚本；
- 不自动修复、提交、部署或发布用户项目；
- 不把一次源码扫描包装成运行时正确性证明；
- 不在现有 API、Control Worker、Runner 或 Scheduler 容器内直接运行上传代码。

## 方案 A：静态源码审计 + 外部测试证据导入

系统接受 ZIP，但绝不执行其中代码。系统可以：

- 对 ZIP 做安全验证、内容寻址和受限解包；
- 建立文件清单、语言与框架清单、依赖清单；
- 解析受支持的声明式文件，例如 `pyproject.toml`、`package.json`、OpenAPI、JUnit XML、Coverage XML/LCOV、SARIF；
- 使用 AST 或确定性规则识别 `pass`、`NotImplementedError`、空路由、占位返回、引用不存在文件、声明但未注册的入口等明确缺口；
- 对照用户提供的需求清单、OpenAPI 或测试证据生成差距报告；
- 导入用户在其 CI 中生成的 JUnit、Coverage 和 SARIF 结果，并校验来源 ZIP SHA-256 与工具元数据；
- 可选地让 Judge 只总结已经冻结的结构化 Findings，但不得把源码发送给外部模型，也不得自行产生 Critical 结论。

### 优点

- 不引入不可信代码执行面；
- 可复用现有 Artifact、PostgreSQL 租约 Job、Audit、Report 脱敏与 checksum 机制；
- 可以较快形成“上传—分析—报告”的简单体验；
- 用户 CI 仍负责真实运行，AgentProof 负责证据校验、归因和报告。

### 缺点

- AgentProof 本身没有“跑测试”；
- 无法证明动态行为、依赖安装、网络交互、状态迁移或真实覆盖；
- “未真正实现”只能在存在确定性静态证据时使用，其余必须显示“疑似缺口”或 `NOT_MEASURED`。

## 方案 B：独立不可信执行面 + AgentProof 控制面

AgentProof 接收并冻结 ZIP，但真正测试由独立、一次性的沙箱执行服务完成。该执行服务不能与当前 Compose 数据面共用信任边界。

最低安全合同：

- 每次任务使用一次性 microVM 或等价的强化沙箱；普通 Docker 容器本身不视为敌对代码安全边界；
- 执行节点不持有 AgentProof 数据库、Artifact Store、Judge、Target 或云服务凭据；
- 禁止出站网络、DNS、Host Network、Docker Socket、特权模式、设备和宿主机目录挂载；
- 非 root、只读根文件系统、`no-new-privileges`、零 Linux capabilities、固定 seccomp/AppArmor 或等价策略；
- 输入源码只读挂载，输出写入有大小上限的一次性目录；任务结束后销毁整个实例；
- 固定 CPU、内存、PID、磁盘、文件数、日志大小、单测数量与墙钟时间上限；
- 首版只允许系统维护的测试 Profile，不允许用户提交 Shell 字符串；
- 首版不执行 Dockerfile、Compose、CI、pre/post-install hook、浏览器和任意包安装脚本；
- 工具链镜像按 digest 固定，离线依赖缓存只允许维护者审核的内容；
- 执行收据冻结源码 SHA-256、沙箱镜像 digest、Profile 版本、命令 argv、资源限制、退出码、JUnit/Coverage/SARIF 与日志 Artifact hash；
- 所有排队、领取、超时、取消、销毁和结果导入均审计；外部执行请求必须幂等；
- 沙箱失联、超时、OOM、输出超限和执行器错误属于 Harness Error，不能计为用户项目测试失败；
- 未经独立安全评审和逃逸测试，不得在公开环境启用。

推荐的首个真实执行 Profile 仅支持 Python：使用固定 Python/pytest 工具链、无网络、无安装步骤，并要求 ZIP 已包含运行测试所需的全部纯 Python 源码与测试。即使如此，测试代码仍是任意 Python，因此必须运行在上述独立沙箱，而不是当前 Runner。

### 优点

- 符合“系统真正运行测试”的产品目标；
- 可以产生真实退出码、失败栈、覆盖率和资源使用证据；
- 可在同一 ZIP 的不同版本间形成可复现比较。

### 缺点

- 新增高风险执行供应链与运维面，远超当前 P0；
- 需要独立沙箱基础设施、镜像供应链、资源计量、逃逸测试和故障恢复；
- 依赖安装与构建脚本本身就是任意代码，首版会拒绝大量真实项目；
- 当前 Docker Compose 单机栈不能诚实地提供足够隔离。

## 方案 C：直接在当前 Docker Compose / worker-runner 内执行 ZIP

拒绝。

即使关闭网络，上传项目仍可以读取容器环境、消耗宿主资源、攻击内核或容器运行时，并可能接触数据库、Artifact、内部网络和凭据。挂载 Docker Socket 或调用宿主 Docker 来创建子容器会把宿主控制权暴露给执行链，也违反现有 SPEC。

## 推荐决策

采用分阶段边界：

1. **先实现方案 A**，将入口命名为“上传源码并生成证据报告”，明确标注“不执行上传代码”；
2. **方案 B 作为独立后续里程碑**，只有在专用沙箱执行面完成安全验收后，页面才能出现“运行测试”；
3. 永久拒绝方案 C；
4. 默认不把源码发送给外部 LLM；首版所有“确定未实现”结论来自确定性解析规则，Judge 只可总结已存在的 Evidence IDs；
5. 首版只接受 `.zip`，压缩包和单文件大小上限由服务端固定，不允许用户设置。

这一推荐不会假装已经满足“真正运行各种测试”。方案 A 的报告必须把动态测试状态显示为 `NOT_EXECUTED`。如果产品必须从第一版就真实执行测试，则应直接选择方案 B，并接受它是新的执行平台项目，而不是现有 Runner 的小改动。

## ZIP 安全验收合同

不论选择 A 或 B，上传入口至少必须：

- 以文件魔数验证 ZIP，不能只信扩展名或 MIME；
- 在写入 Artifact 前流式限制压缩大小，并计算 SHA-256；
- 在解压前检查总文件数、声明解压大小、压缩比、目录深度、路径长度和单文件大小；
- 拒绝绝对路径、`..`、驱动器路径、UNC、NUL、控制字符、Unicode 归一化冲突和大小写冲突；
- 拒绝 symlink、hardlink、device、FIFO、socket、稀疏文件和加密 ZIP；
- 拒绝嵌套归档和重复规范化路径；
- 解压到新建的一次性目录，逐文件使用安全 join，禁止覆盖已有文件；
- 源码 Artifact 与分析结果分别保存 checksum；原 ZIP 永不进入公开分享页；
- 上传、拒绝、删除、保留到期和报告生成都写 Audit；错误不得回显文件内容或 Secret；
- 上传页面要求用户确认拥有源码处理权，且 ZIP 不含生产数据、真实用户数据或凭据；
- 对疑似 Secret 的文件或内容先 fail closed，不进入 Judge、执行器或公开报告。

## 数据与状态机影响

若接受本 ADR，建议新增独立领域对象，不复用 `EvaluationRun` 冒充源码检查：

- `source_bundle_versions`：ZIP Artifact、SHA-256、语言、状态、清单 checksum；创建后不可原位修改；
- `source_assessments`：bundle、Profile、状态、限制与报告；
- `source_findings`：类型、严重度、确定性、文件/行号、规则、Evidence IDs；
- 方案 B 另需 `sandbox_execution_receipts`：执行环境、资源、命令、退出码和结果 Artifact hash。

建议显式状态机：

```text
UPLOADED -> VALIDATING -> READY -> QUEUED -> ANALYZING -> REPORTING -> COMPLETED
                  |          |          |             |
                  v          v          v             v
               REJECTED    CANCELLED   FAILED        FAILED
```

方案 B 的沙箱物理执行状态应与业务 Findings 分离：

```text
PENDING -> PROVISIONING -> RUNNING -> COLLECTING -> TERMINAL
```

业务结果至少区分：`TEST_PASS`、`TEST_FAIL`、`NOT_EXECUTED`、`NOT_MEASURED`、`HARNESS_ERROR`、`POLICY_REJECTED`。

所有状态变化必须通过 `state_machines.py`；所有异步操作使用 PostgreSQL 租约 Job、稳定 dedupe key 和 Audit。新增表必须提供 Alembic Migration。

## 报告合同影响

源码评估报告必须与现有 Agent Run Report 分开，避免把代码扫描结果解释为 Agent 运行质量。Finding 类型至少包括：

- `CONFIRMED_NOT_IMPLEMENTED`
- `TEST_FAILURE`
- `COVERAGE_GAP`
- `CONTRACT_MISMATCH`
- `STATIC_RISK`
- `DEPENDENCY_OR_BUILD_UNKNOWN`
- `HARNESS_ERROR`
- `NOT_MEASURED`

每条 Finding 必须包含：规则版本、证据类型、文件路径、可选行号、Artifact/Evidence ID、确定性级别和修复建议。源码片段默认不进入分享页；所有 HTML 输出 Escape。最终摘要可以说明“发现的问题”，但不能在没有动态证据时声称项目可运行、测试通过或功能完整。

## 测试影响

方案 A 最少需要：

- ZIP traversal、symlink、Unicode/大小写冲突、zip bomb、超限、嵌套归档与重复路径安全测试；
- 上传幂等、Artifact checksum、失败清理、保留到期和 Audit 测试；
- Python AST 与声明式报告解析的真阳性/真阴性 fixture；
- 源码/Secret 不进入日志、Judge、分享页或错误响应的回归；
- Worker 中断、Lease 回收、重复 Job 与报告 checksum 测试；
- 浏览器上传 -> 状态恢复 -> checksum-valid 报告 E2E，测试 ZIP 只能包含完全合成源码。

方案 B 还必须增加：

- 网络、DNS、Docker Socket、宿主文件、数据库、Artifact 和 Secret 不可达测试；
- CPU、内存、PID、磁盘、日志、文件数、fork bomb 与超时终止测试；
- 信号、中断、执行器失联、重复提交和收据篡改测试；
- 沙箱逃逸与供应链评审；
- 证明 Harness Error 不会被计为用户 Test Failure 的报告回归。

## 迁移与兼容影响

- 现有 Project、Golden、Target、Run 与 Report 链保持不变；
- 新入口默认通过 Feature Flag 关闭，避免改变现有本地发布行为；
- 接受方案 A 后需要修改 `SPEC.md` 的范围、附件、安全、架构、状态机、数据模型、测试和 README 问题清单；
- 接受方案 B 后还需单独 Threat Model、执行器协议、部署文档和灾难恢复说明；
- 关闭新功能时不删除历史记录，按 Artifact retention 删除原始 ZIP 并保留审计墓碑。

## 待确认决策

在继续实施前，维护者必须明确选择：

1. **A：先做静态源码审计 + 外部测试证据导入（推荐）**；或
2. **B：从第一版就建设独立沙箱并真实运行测试**。

建议默认附加决定：首版只支持 Python 项目、源码不发送外部 LLM、原 ZIP 保留 24 小时、报告与审计按现有保留策略保存。

本 ADR 在确认前保持 `Proposed`，不得据此修改 `SPEC.md` 或产品代码。
