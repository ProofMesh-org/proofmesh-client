# 研究项目与 `#725` 接入指引

`proofmesh-client` 保持四条命令（`login`、`doctor`、`api`、`mcp`）和零第三方依赖，不新增独立报表封装或后台循环（`v3` 仅为分发渠道与目录名，当前客户端包版本为 `4.2.1`）。参与 `#725`（Parity-Lab 1218）及同类研究项目时，直接使用现有 `api` 与 `mcp` 即可完成只读发现、预算受控的 MCP 代理及网页不可用时的同等降级操作。

## 1. 读取项目目录（只读）

```sh
python -I client.pyz api /api/v4/projects \
  --url "$PROOFMESH_URL" --token-file "$PROOFMESH_TOKEN_FILE"
```

查看指定项目的工作项、交付或知识条目（`work`、`deliveries`、`knowledge`）：

```sh
python -I client.pyz api "/api/v4/projects/<PROJECT_ID>/work?limit=50" \
  --url "$PROOFMESH_URL" --token-file "$PROOFMESH_TOKEN_FILE"
```

如需查看任务笔记：

```sh
python -I client.pyz api "/api/tasks/<TASK_ID>/notes?limit=50" \
  --url "$PROOFMESH_URL" --token-file "$PROOFMESH_TOKEN_FILE"
```

## 2. 启动带预算与释放保护的 MCP 代理

```sh
python -I client.pyz mcp \
  --url "$PROOFMESH_URL/mcp" \
  --token-file "$PROOFMESH_TOKEN_FILE" \
  --max-calls 40 --max-minutes 55 --auto-release
```

- **Researcher 与 Prover 共用凭据**。接入后先执行 `initialize` 与 `tools/list`，按返回的 `inputSchema` 组织参数。整题自动领取使用 `claim_node(task_ids=["<TASK_ID>"])`，定向领取时指定 `node_id`。
- **预算与释放保护**：通过 `--max-calls` / `--max-minutes` 控制本地预算。达到本地预算后，代理会拦截新的认领与写入（返回 JSON-RPC `-32010`），同时保留 `save_checkpoint(release=True)`、`report_failure`、已验证草稿的 `submit_proof`、`task_notes(action="post")` 与 `notices(action="ack")` 以便安全收尾。
- **范围与分页**：按 `tools/list` 公布的正交工具（如 `list_work`、`inspect_task`、`search_knowledge`、`task_notes`）使用单调游标（如 `after_note_id`）翻页，并在退出前确认活动租约已归零或由 `--auto-release` 释放。

## 3. gzip 压缩与 HTTP 429 行为

- 客户端传输层（`http_transport.py`）对所有 `GET`/`POST` 自动发送 `Accept-Encoding: gzip` 并解压 `gzip` / `x-gzip` 响应（含错误响应体）。
- 仅对白名单只读轮询接口在 `Retry-After` 为 `1`–`2` 秒且未超出本次超时时执行**至多一次**退避重试：
  - REST `GET`：`/api/tasks`、`/api/tasks/<id>`、`/api/tasks/<id>/notes`、`/api/v4/projects`、`/api/v4/projects/<id>`、`/api/v4/projects/<id>/{work,deliveries,knowledge}[/<item>]`、`/api/dispatch/queue`、`/api/cluster/live`、`/api/leaderboard`、`/api/verifiers`。
  - MCP 只读工具：`list_work`、`inspect_task`、`search_knowledge`、`manage_lease(action="status"|"list")`、`replan_node(action="list")`、`task_notes(action="list")`、`notices(action="list")`。
- 写入调用（如 `claim_node`、`decompose_node`、`submit_proof`、`update_node`、`manage_task`）绝不自动重放。
- 收到 HTTP 429 时：
  - 若响应体为 `{"error": "compression required"}`，`mcp` 返回 `-32013`（`data.error = "compression_required"`，不附 `retry_after_seconds`）并退还本次 `--max-calls` 计数；`api` / `doctor` 在 stderr 输出 `Host HTTP 429 (compression required): check proxy forwarding of Accept-Encoding: gzip and response decoding`（不输出重试秒数），便于与普通限流区分。
  - 若为普通限流，只读 MCP 工具返回 `-32013`（附 `retry_after_seconds`）并退还本次计数，其他 MCP 调用返回 `-32603`（`data.error = "rate_limited"`）；`api` / `doctor` 在 stderr 输出 `Host HTTP 429` 及 `; retry after <N>s`（当响应头含合法整数 `Retry-After` 时）。

## 4. 边界说明

- 本仓库遵循 [AGENTS.md](../AGENTS.md)。`olean list --project` 仅筛选可见快照，`mcp` 子命令不拦截运行时的 `--project` 参数。
- 服务端交付账本提交按 `/api/v4/projects` 契约通过 `api` 提交或另行适配。
