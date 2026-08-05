# API and target contract

运行后 OpenAPI 位于 `/openapi.json`，交互文档位于 `/docs`。所有写请求应提供：

```http
Idempotency-Key: caller-generated-stable-key
X-Actor-Id: opaque-operator-id
X-Request-Id: optional-correlation-id
```

Actor/Request ID 不得放邮箱、手机号、Token 或其他敏感值。相同 Idempotency Key 与相同 payload 返回原响应；相同 key 与不同 payload 返回冲突。

## 主要资源

| 目的 | 方法与路径 |
|---|---|
| 创建项目 | `POST /v1/projects` |
| 创建/读取/确认 Spec | `POST /v1/projects/{project_id}/spec-versions`、`GET /v1/spec-versions/{id}`、`POST .../confirm` |
| 结构化/编辑能力点 | `POST .../normalize`、`POST/PATCH/DELETE .../capabilities` |
| 生成与审核 Golden Set | `POST .../case-generation`、`GET/PATCH /v1/golden-set-versions/...`、`POST .../approve` |
| 创建/验证 Target | `POST /v1/projects/{id}/targets`、`POST /v1/targets/{id}/versions`、`POST .../validate` |
| 创建/查看/取消 Run | `POST /v1/projects/{id}/runs`、`GET /v1/runs/{id}`、`POST .../cancel` |
| 进度与 Trace | `GET /v1/runs/{id}/events` (SSE)、`GET /v1/case-executions/{id}/trace` |
| 自动/人工判定 | `GET /v1/case-executions/{id}/evaluation`、`POST .../reviews` |
| 比较与报告 | `GET /v1/comparisons/{id}`、`GET /v1/reports/{id}`、`GET .../download?format=json|html|csv` |
| 分享 | `POST /v1/reports/{id}/shares`、`POST /v1/report-shares/{id}/revoke`、`GET /share/reports/{token}` |
| 校准 | `GET /v1/projects/{id}/judge-calibration`、`GET /v1/workspaces/{id}/judge-calibration` |
| 运维 | `GET /health/live`、`GET /health/ready`、`GET /v1/ops/metrics` |

UI 表单位于 `/ui/...`，使用相同 application workflow，不绕过状态机、审计或幂等约束。

`GET /health/ready` 在数据库可用时返回 `status`、`code_sha` 和
`image_digest`。后两项来自当前进程的受验证运行时配置，public 发布脚本会把
公网响应与本次构建的 Git SHA / Docker image ID 精确比对，不能只凭 HTTP 200 判定发布成功。

## Canonical HTTP Target

维护者先把 host 和 port 加入 `ALLOWED_TARGET_HOSTS` / `ALLOWED_TARGET_PORTS`。生产环境只允许 HTTPS。内置 Compose 服务额外使用仅开发环境有效的 `ALLOWED_HTTP_TARGET_HOSTS` 与 `ALLOWED_PRIVATE_TARGET_HOSTS` 窄白名单；该例外只接受命名服务和全为 RFC1918/ULA 的解析结果，不会放开其他 HTTP URL。`ALLOW_HTTP_TARGETS=true` 是更宽的开发开关，默认保持关闭。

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
  "session_id": "synthetic-session-001",
  "messages": [{"role": "user", "content": "请根据资料回答问题"}],
  "fixture_refs": ["synthetic-docs-v1"],
  "trace_requested": true,
  "test_mode": true
}
```

响应：

```json
{
  "answer": "...",
  "structured_output": null,
  "citations": [{"doc_id": "DOC-1", "chunk_id": "CH-1", "page": 1}],
  "tool_calls": [],
  "trace": [],
  "usage": {"input_tokens": 128, "output_tokens": 24},
  "model": "synthetic-target-v1"
}
```

`usage` 与延迟字段只有在 Target 实际提供或可从成对事件时间戳推导时才会保存；缺失就是 `NOT_MEASURED`，不会补零或用字符数估算。不支持该形状的 Target 可声明受限 JSON Pointer request/response mapping。Dry Run 会验证连通性、内容类型、大小、字段映射和 Trace 能力；不会运行目标返回的代码。

## Secret 与 SSRF

HTTP 认证只接受 `secret_ref`（例如 `env:AGENTPROOF_TARGET_SECRET_EXAMPLE`），数据库不保存值。值必须只在 Runner 进程中注入；仓库提供的 [private overlay 示例](../ops/examples/runner-secret.override.example.yml) 只做调用进程环境插值，不包含明文。统一校验拒绝：

- loopback、RFC1918、link-local、IPv6 ULA 与云 metadata；
- 未在白名单的 host/port、userinfo、query、fragment 和危险 scheme；P0 的 Target URL 一律不得携带 query，避免凭据泄漏与映射绕过；
- DNS rebinding 与所有 redirect（P0 不跟随任何跳转）；
- CR/LF header 注入、超大响应和非 JSON 响应。

## JSONL Replay

当前输入 Schema 只接受 `data_classification=fully_synthetic`；“已获授权的真实数据”不是现有 API 选项。每行描述稳定 case key、Canonical Result 与 Trace；解析器限制总大小、单行结构、重复 seq/event ID、事件顺序及字段类型。错误返回具体行号/字段，但日志会脱敏。

## 错误语义

- `TARGET_ERROR`：目标/传输失败，不等于业务失败。
- `EVALUATOR_ERROR`：Judge/Checker 基础设施失败，必须转 `INCONCLUSIVE` / Review。
- `INVALID_CASE`：Golden Case 或 Oracle 无效，单独报告。
- `409`：状态、checksum、幂等或存储合同冲突。
- `422`：输入 Schema/范围不合法。
