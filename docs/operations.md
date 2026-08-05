# Operations

## Prerequisites

- Docker Engine 与 Docker Compose **2.24.4 或更新版本**；public overlay 使用 `!reset` / `!override`。
- Git 与 PowerShell 5.1 或 7.x。仓库内 `.ps1` 会从脚本位置固定到仓库根目录，不依赖调用者当前目录。
- `Makefile` 使用 GNU Make + POSIX shell 语法；原生 Windows PowerShell 应使用对应的 `scripts/*.ps1`，不要用 `cmd.exe` 解释 Make recipe。

## Local Compose

```powershell
Copy-Item .env.example .env
docker compose -p agentproof -f docker-compose.yml up --build -d --wait
docker compose -p agentproof -f docker-compose.yml ps
Invoke-RestMethod http://127.0.0.1:8000/health/ready
```

Compose 会让宿主机环境变量覆盖 `.env`。启动前先检查 `DATABASE_URL`；如果它只是本机测试遗留值（例如指向 `127.0.0.1:55432`），应先执行 `Remove-Item Env:DATABASE_URL -ErrorAction SilentlyContinue`，避免把宿主机地址注入容器。不要在终端或日志中打印包含密码的完整 URL。仓库脚本与 Makefile 都固定 `-p agentproof -f docker-compose.yml`，避免 ambient `COMPOSE_PROJECT_NAME` / `COMPOSE_FILE` 指向另一套栈；手工命令也应保持同样的显式参数。

生成带版本证据的自测或完整 Demo 前，必须先提交工作树；脚本会拒绝 modified、staged 或 untracked 文件，避免把未提交代码误绑定到 `HEAD`：

```powershell
.\scripts\self-test.ps1
# 仅在真实维护者逐条检查 Fixture、10 条源用例和 checksum 后执行：
.\scripts\demo.ps1 -AcknowledgeSyntheticFixtureReview `
  -FixtureReviewerActorId maintainer-opaque-id
```

完整 Demo 把共享发布镜像标记为 `agentproof-app:git-<clean SHA>`；self-test 使用隔离的 `agentproof-app:self-test-git-<clean SHA>` 标签，避免重建自测镜像时改变正在运行栈所引用的发布标签。两个入口都只通过 `api` 构建一次并读取实际 Docker image ID；完整 Demo 还会核验 Migrate、API、Control Worker、Runner Worker 和 Scheduler 的 image reference、实际 ID 与 provenance 完全相同，再生成证据。`-AcknowledgeSyntheticFixtureReview` 会记录 Human Gate，并要求同时传入不含姓名、邮箱或凭据的显式 `-FixtureReviewerActorId`；自动化或 Agent 不得代签。Bundled Demo 使用确定性的 `template` Judge，不调用外部 LLM，也不产生 Judge-human 校准标签。不要用手写版本字符串替代脚本推导值。

服务：Gateway、API、Control Worker、Runner Worker、Scheduler、PostgreSQL、Artifact volume。Migration 是启动前 one-shot 服务。API/Worker 不依赖容器本地文件系统状态。

Python 应用基础镜像、PostgreSQL 与 Caddy 均以 `版本标签@sha256 manifest digest` 固定，应用构建所需的 setuptools/wheel 也使用精确版本；本地 Demo、浏览器 E2E 和公开启动脚本还会把运行容器的 image reference 与实际 image ID 对照该固定值。升级基础镜像或构建工具必须作为显式、可审阅的源码变更完成。

结构化日志输出到 stdout/stderr；不要开启包含 Authorization/Cookie/Key/PII 的调试日志。`GET /v1/ops/metrics` 只返回聚合计数和分子/分母，不返回输入、输出、ID 或用户字段。

## Runner-only Target Secret

数据库只保存 `env:AGENTPROOF_TARGET_SECRET_*` 引用。Share Signing Key 只注入 API；CaseGen/Judge/OpenAI 配置只注入 Control Worker；Target 凭据只注入 Runner。不要把 Target Secret 写进 `.env`、Compose 文件、命令行、日志或仓库。

需要测试带认证的维护者白名单 Target 时，先由批准的 Secret Manager 把 `AGENTPROOF_TARGET_SECRET_EXAMPLE` 放入当前调用进程（避免 shell history），再增加仅含插值表达式的 overlay：

```powershell
docker compose -p agentproof `
  -f docker-compose.yml `
  -f ops/examples/runner-secret.override.example.yml `
  up --build -d --wait
Remove-Item Env:AGENTPROOF_TARGET_SECRET_EXAMPLE -ErrorAction SilentlyContinue
```

Target Version 的 `secret_ref` 对应写为 `env:AGENTPROOF_TARGET_SECRET_EXAMPLE`。不要运行会输出完整 Compose model 或容器环境的命令；运行值虽不落仓库，仍对 Docker 管理员可见。Public synthetic overlay 不接受这一私有 overlay，也不连接外部 Target。

## Artifact retention

`CONTENT_RETENTION_DAYS` 默认 30。Scheduler 每 60 秒扫描一批到期 Artifact：

1. 先查询到期候选，但不预先持有行锁；
2. 按物理内容键 `kind + sha256` 获取 PostgreSQL transaction-level advisory lock；该键不含 workspace，因为本地内容路径由所有 workspace 共享；
3. 锁内 `FOR UPDATE` 重新读取该内容的全部 live Artifact 行并复核到期时间；
4. 若仍有未到期引用，只墓碑到期行并保留共享文件；若全部 live 引用均到期，则整组原子墓碑且只 unlink 一次；
5. 验证 content-addressed URI、root、symlink 和磁盘 SHA-256，并为每个实际数据库/文件写入保存审计。

注册同一内容也获取相同 advisory lock；重入会把保留期延长到“本次注册时间 + retention”，锁后若文件刚被清理则使用已验证的原始字节重新物化。中断发生在 unlink 与提交之间时，重跑会把文件已缺失视作可恢复状态并补齐整组墓碑。篡改、路径异常或同 digest 行的存储元数据不一致时不会写墓碑，会在指标/日志中保留失败供运维处理。

## Backup

先启动 Compose，然后把备份写到仓库外或被 `.gitignore` 忽略的目录：

```powershell
.\scripts\backup.ps1 -OutputDirectory D:\AgentProofBackups
```

上面的默认命令**只备份本地 `agentproof` Compose project**，不能用于独立的 `agentproof-public`。公网栈必须显式传入其私有 env 文件；脚本会通过 Docker Compose labels 找到唯一运行中的 public API，从该容器安全取得并核验 Git SHA、声明 image ID 与实际 image ID，再建立 public Compose context：

```powershell
.\scripts\backup.ps1 `
  -OutputDirectory D:\AgentProofPublicBackups `
  -PublicEnvFile D:\secrets\agentproof-public.env
```

Public backup 与 public deploy 一样，会拒绝可能覆盖 env 文件的同名宿主进程变量，只报告冲突变量名而不打印值。没有 `-PublicEnvFile` 时脚本永远不会猜测或自动切换到公网 project。

脚本：

- 暂停 Scheduler，避免 retention 与快照竞态；
- 在写备份前核验运行 API 的 `DATABASE_URL` 精确指向 Compose `postgres:5432/agentproof`，且凭据与该 PostgreSQL 服务一致；
- 核验运行 API 的 `ARTIFACT_ROOT=/data/artifacts`，并确认该路径挂载的 named volume 与 Compose 模型一致；
- 使用 PostgreSQL custom-format `pg_dump`；
- 只读归档 Artifact named volume；
- 写 `manifest.json` 和两个 SHA-256；
- 从运行中的 API 容器记录 Git SHA、实际 Docker image ID 与声明值是否匹配，而不是读取宿主机 checkout；
- 重启后连续核验 Scheduler 为 running（若配置 healthcheck 则还必须 healthy），确认稳定恢复后才打印备份成功，并拒绝覆盖同名备份目录。

备份包含应用内容，应由运维在存储层加密、限制访问并测试恢复。不要提交到 Git。

## Restore without overwrite

恢复脚本只允许新数据库和空/新 volume，名称必须以 `agentproof_restore_` 开头：

```powershell
.\scripts\restore.ps1 `
  -BackupDirectory D:\AgentProofBackups\agentproof-backup-20260805T120000Z `
  -TargetDatabase agentproof_restore_20260805 `
  -TargetArtifactVolume agentproof_restore_20260805 `
  -Confirmation RESTORE_TO_NEW_TARGETS `
  -TrustLocalBackup
```

`-TrustLocalBackup` 是显式的来源信任声明：只对由本仓库 `backup.ps1` 生成、一直保存在受 ACL 保护本机存储中的备份使用。Manifest SHA-256 只能发现损坏，不能证明同时替换了归档和 manifest 的攻击者身份；不要恢复下载、共享或来源不明的备份。

脚本在创建目标前验证 manifest/hash、拒绝 reparse point，并预检 PostgreSQL TOC 与 tar 路径/entry 类型；随后拒绝已存在数据库和非空 volume。`pg_restore` 使用单事务。失败时不会自动删除任何已创建目标；运维应检查日志并只按精确名称人工清理。

恢复完成后可先执行只读核对（把示例名称替换为实际新目标）：

```powershell
docker compose -p agentproof -f docker-compose.yml exec -T postgres psql -U agentproof `
  -d agentproof_restore_20260805 -tAc "SELECT version_num FROM alembic_version"

docker run --rm `
  --volume agentproof_restore_20260805:/restore:ro `
  alpine:3.22 sh -c `
  "cd /restore && find . -type f -print0 | sort -z | xargs -0 sha256sum | sha256sum"
```

进一步验证步骤：

1. 用临时 `DATABASE_URL` 指向 restore 数据库运行 `alembic current` 与 `/health/ready`；
2. 抽查 Artifact hash、报告下载与 Run/Job 状态；
3. 在隔离环境运行 Smoke/E2E；
4. 只有人工确认后才切换部署配置。

切换或删除旧数据是独立、显式的运维变更，不由脚本自动执行。

`restore.ps1` 固定连接本地 `agentproof` Compose project，并只创建新数据库与新/空 volume。Public 备份必须先恢复到隔离的本地或 staging 环境完成上述验证；脚本不会连接、覆盖或就地切换 `agentproof-public`。把已验证的新数据切换到公网部署属于另一个需要人工审批的运维变更。

## Public deployment overlay

仓库提供可验证配置，不声称已有公网地址。需要一台有 Docker、80/443 入站、DNS A/AAAA 指向主机的服务器。Public overlay 使用独立 Compose project `agentproof-public`，不会复用本地 `agentproof` 的 PostgreSQL / Artifact volume；五个应用服务都以 `!override` 重建环境，避免把本地 API Key 或开发配置注入公开容器。

公网栈是只读合成演示，不是协作或录入环境：Caddy 仅转发 GET/HEAD，其他方法返回 405。Runner 与 Control Worker 均只有 internal 网络；Generic HTTP 的 HTTP/private 例外保持关闭，Bundled Demo 使用进程内确定性 Demo adapter，Control Worker 固定 deterministic `template` provider。Gateway 单独持有外网 egress 以提供 TLS。需要创建 Project、审核 Golden Set、写 Human Review 或调用外部 Target 时，必须使用本地/隔离 staging，而不是放宽这个 public overlay。

1. 复制 `.env.public.example` 到 Git 之外的私有 env 文件。
2. 为 PostgreSQL、Share Signing Key 使用独立随机值；`DATABASE_URL` 中密码需 URL encode。
3. 交互运行 `docker run --rm -it caddy:2.10.0-alpine caddy hash-password` 生成 Basic Auth hash；在 env 文件中用单引号包住含 `$` 的 hash。保留原密码用于部署后的 Basic Auth 验证，但不要写入 env 文件或命令行。
4. 确认全部发布代码已提交。不要手填 `AGENTPROOF_CODE_SHA`、`AGENTPROOF_IMAGE_DIGEST` 或 `AGENTPROOF_APP_IMAGE`；公开启动脚本会从 clean `HEAD` 和共享构建产物推导它们。
5. 清除可能覆盖私有 env 文件的宿主进程变量。脚本会 fail closed 并只列出冲突变量名，不读取或打印其值；范围包括数据库、公开 URL、Share Key、Basic Auth、Target allowlist、Artifact 路径、Demo HTTP URL，以及 `COMPOSE_PROJECT_NAME`、`COMPOSE_FILE`、`COMPOSE_PROFILES`、`COMPOSE_ENV_FILES`。不要依赖 `--env-file` 覆盖同名宿主变量，因为 Compose 的进程环境优先级更高。
6. 由真实维护者逐条检查 exact Fixture、10 条源用例与 checksum；只有完成该 Human Gate 后才能使用 `-AcknowledgeSyntheticFixtureReview -FixtureReviewerActorId <opaque-id>`，自动化或 Agent 不得代签，opaque ID 不得包含姓名、邮箱或凭据。
7. 获取仅驻留于当前 PowerShell 进程内的 Basic Auth 凭据并执行 fresh flow：

```powershell
$credential = Get-Credential `
  -UserName agentproof-demo `
  -Message "输入生成 Caddy hash 时使用的同一密码"

.\scripts\public-up.ps1 `
  -EnvFile D:\secrets\agentproof-public.env `
  -GenerateSampleReport `
  -AcknowledgeSyntheticFixtureReview `
  -FixtureReviewerActorId maintainer-opaque-id `
  -BasicAuthCredential $credential
```

脚本会依次执行两次 `docker compose config --quiet`，将共享应用镜像标记为 `agentproof-app:git-<clean SHA>` 并只通过 `api` 构建一次，读取其实际 `sha256:...` image ID，再以 `--no-build` 启动。它逐一核验 Migrate、API、Control Worker、Runner Worker 和 Scheduler 的 `Config.Image`、实际 image ID、Git SHA 和声明 image ID 完全一致。随后它可在新数据库生成 Bundled Demo 报告。发送 Basic Auth 前，脚本强制 `PUBLIC_BASE_URL` 与 Gateway `PUBLIC_HOST` 为同一个规范化 `https://host` origin，拒绝 userinfo、显式端口、路径、query、fragment 和任何 host 不一致，并禁用 HTTP 重定向；启动后先验证匿名请求收到 401，再用内存中的凭据请求 `/health/ready`，并把响应中的 Git SHA / Docker image ID 与本次构建精确比对。生成样例时还会验证 `X-AgentProof-Sample-Report: available` 及限制性 CSP；Unavailable 占位页虽返回 HTTP 200，也不能通过该验证。

启动脚本退出时会恢复调用者原有的 code/image 进程变量，因此普通 public `docker compose ... ps` 会因缺少这两个受托管值而 fail closed；不要从历史日志手填。备份请使用上面的 `-PublicEnvFile` 入口，它从运行容器重新核验并临时绑定 provenance。其他 public 运维动作应采用同样的“从运行容器核验后临时绑定”流程，而不是绕过 `:?` 约束。

Overlay 使用 Caddy 自动 TLS、Basic Auth、HSTS、GET/HEAD-only 入口，关闭 Generic HTTP 的 HTTP/private 例外，并要求非默认 Share key。上线前还需云防火墙、备份目标、日志告警和实际域名验证。

## Rollback and incident handling

- 代码回滚不能降级数据库前先确认 migration downgrade 是否会因新数据安全失败。
- Worker 可滚动重启；租约过期由 Scheduler 恢复。
- 撤销泄漏分享：`POST /v1/report-shares/{id}/revoke`。
- 疑似 Secret/PII 泄漏时先隔离公开入口、轮换测试凭据、保留审计，再按数据政策处理 Artifact/备份。
- 监控至少告警：oldest queued Job lag、dead/retrying Jobs、Run 终态耗时、Target/Judge error 分子分母、预算/Token/cost、retention failures 与 readiness。
