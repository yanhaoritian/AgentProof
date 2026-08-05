# Threat model

## 范围与资产

保护对象包括：测试 PRD/JSONL、Target Secret、Trace/输出、人工标签、报告分享能力、租约队列和发布结论。P0 假设维护者控制部署与白名单；不把 AgentProof 当作多租户生产流量平台。

信任边界：浏览器→Gateway/API、API/Worker→PostgreSQL/Artifact、Runner→Target、Target 输出→Checker/Judge/HTML、公开 share token→只读报告。

## 主要威胁与控制

| 威胁 | 控制 | 剩余风险 |
|---|---|---|
| SSRF / metadata / 内网探测 | host+port 白名单、scheme 限制、DNS 每次解析、私网/ULA/metadata 拒绝、P0 拒绝所有 redirect、Runner 独立网络 | 运维错误白名单仍可能扩大访问面；生产需配合 egress firewall |
| 明文 Secret 泄漏 | 只存 `env:AGENTPROOF_TARGET_SECRET_*` 引用；运行时值只注入 Runner；Share key 只给 API、Provider key 只给 Control Worker；日志/Trace/报告 redaction；分享不含原始 header | Docker 管理员可检查容器环境；第三方 Target 仍可能回显 Secret，故只用最小权限测试凭据 |
| Prompt Injection | 文档/候选输出作为不可信数据；Judge Schema+Evidence ID；硬规则不交给 Judge；HTML escape/CSP | 语义 Judge 仍可能受对抗文本影响，因此允许 abstain 和人工抽检 |
| 越权副作用 | 仅测试环境、Mock Tool、Approval 事件、idempotency key、E3 证据；不自动部署 | Generic HTTP Target 的真实实现必须由维护者确保只读/测试隔离 |
| 重复执行/不确定交付 | 请求幂等、Job dedupe、租约/heartbeat、受限 retry；非幂等 timeout 标 `AMBIGUOUS_DELIVERY` | 外部系统若忽略 idempotency key，仍需人工核对 |
| 跨 Session/Workspace 污染 | 每个 case 独立 session、workspace FK、固定合成用户、隔离测试 | P0 单 workspace 不是完整多租户安全边界 |
| 恶意/超大 JSONL 或响应 | JSONL 只接受 `fully_synthetic`、总量/行/响应上限、Schema、重复 seq、顺序、Content-Type 与 header 校验 | 合法但复杂 payload 仍可能消耗预算，故有 run hard limit |
| 报告 XSS / 数据公开 | Jinja autoescape、生成器 escape、CSP、no-sniff、只读高熵过期 share token、撤销、公开页仅合成报告 | 分享 token 本质是 capability；泄漏前需及时撤销 |
| 队列篡改/状态跳转 | 显式状态机、数据库 Check、同事务审计、SKIP LOCKED lease owner 校验 | 数据库管理员仍是高权限信任主体 |
| Artifact 路径穿越/篡改 | content-addressed URI、root boundary、symlink 拒绝、读/删前 SHA-256 | 主机/volume 管理员可删除数据；靠备份恢复 |
| Artifact 保留竞态/跨 workspace 共享删除 | 注册与清理共用 `kind+sha256` 全局 PostgreSQL 事务锁；锁后重读全部 live 引用；只在最后引用到期时 unlink | 单个 Scheduler 事务可能因大内容组延长；需监控 retention failure/lag |
| 恶意备份恢复 | 只接受受 ACL 保护且由本仓库生成的本机备份；显式信任确认；hash、PostgreSQL TOC、tar 路径/entry 类型预检；新目标与单事务 restore | Manifest 未签名，无法证明来源；来源不明备份一律不得恢复 |
| 评测指标自证循环 | 确定性 mutation、clean/fault pair、独立人工标签要求、Fixture/code hash、原始分子分母 | 内置 Demo 不能证明外部 Agent 泛化效果 |

## 分享与浏览器安全

- Share token 只保存哈希，高熵、过期且可撤销；未知/过期/撤销/损坏统一返回 404。
- HTML 使用 `default-src 'none'` CSP，只允许内联样式和 data 图片；禁止表单、frame 和 base URI。
- 样例报告只从内部服务写入的追加式 publication 信任记录读取，并重新验证完整 Faulty→Good comparison、fixture/Golden/Run 快照及三类 Report Artifact；普通 API 不能创建 publication。
- 公网 Overlay 强制 Caddy TLS 与 Basic Auth，只转发 GET/HEAD 并对所有写方法返回 405；公网 Control/Runner 无公网 egress。本地 Gateway 默认只绑定 `127.0.0.1`。

## 数据生命周期

Artifact 默认 30 天；同一物理内容的未到期引用会阻止 unlink，到期引用仍各自留下 URI、SHA、大小、MIME、时间、操作者、原因和审计墓碑。备份可能包含敏感输入，应加密、限制访问并按组织政策销毁。当前 JSONL Schema 只接受 `fully_synthetic`；生产 Trace 导入尚未开放。

## 不在 P0 范围

完整多租户 RBAC、任意插件/代码执行、生产写工具、多模态文件沙箱、Kubernetes 隔离与自动 Prompt 修复不在 P0 范围。
