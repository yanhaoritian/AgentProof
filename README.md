# AgentProof

AgentProof 是一个面向文本型 RAG / 工具调用 Agent 的验收与回归系统。它把需求、冻结测试集、目标版本、执行证据和确定性发布门禁关联起来，不替代人工发布决策。

当前仓库正在按 `SPEC.md` 的七天计划实现。所有演示数据均为虚构数据；默认配置不会连接生产系统，也不保存明文密钥。

## Day 1 quick start

```powershell
Copy-Item .env.example .env
docker compose up --build -d
docker compose run --rm api python -m agentproof.seed_demo
docker compose run --rm api pytest
```

健康检查：<http://localhost:8000/health/live> 与 <http://localhost:8000/health/ready>。

后续完整 Demo、HTTP / JSONL Target、评测和报告命令将在相应纵向切片通过测试后补充。README 不展示尚未测量的成功率或效果数字。

