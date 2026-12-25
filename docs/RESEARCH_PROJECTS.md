# 研究项目与 `#725` 接入指引

`proofmesh-client` 保持四条命令（`login`、`doctor`、`api`、`mcp`）和零第三方依赖，不新增独立报表封装或后台循环（`v3` 仅为分发渠道与目录名，当前客户端包版本为 `4.2.0`）。参与 `#725`（Parity-Lab 1218）及同类研究项目时，直接使用现有 `api` 与 `mcp` 即可完成只读发现、预算受控的 MCP 代理及网页不可用时的同等降级操作。

## 1. 读取项目目录（只读）

v4 站点可通过 `/api/v4/projects` 查看研究项目列表；兼容 `#725` 探索目录的站点亦可使用 `/api/research/projects`：

```sh
python -I client.pyz api /api/v4/projects \
  --url "$PROOFMESH_URL" --token-file "$PROOFMESH_TOKEN_FILE"
```

```sh
python -I client.pyz api /api/research/projects \
  --url "$PROOFMESH_URL" --token-file "$PROOFMESH_TOKEN_FILE"
```

- 确认目标项目（如 `parity-725`）的 `status` 为 `active`、`binding_status` 为 `configured`。
- 若 `task_bindings` 为空，或某任务绑定的 `enabled` 为 `false`，立即停止，不要去掉过滤参数去领取其他课题。
- `/api/research/projects` 固定返回 `claimable_count: null` 与 `work_count_status: "not_evaluated"`；实际可领资格以 Host 校验为准。

如需查看已绑定任务的探索工单与事件（依赖 Host 配置兼容探索上游，未配置时返回 404/503）：

```sh
python -I client.pyz api "/api/tasks/<TASK_ID>/explorations?limit=50" \
  --url "$PROOFMESH_URL" --token-file "$PROOFMESH_TOKEN_FILE"
```

## 2. 启动带预算与释放保护的 MCP 代理

```sh
python -I client.pyz mcp \
  --url "$PROOFMESH_URL/mcp" \
  --token-file "$PROOFMESH_TOKEN_FILE" \
  --max-calls 40 --max-minutes 55 --auto-release
```

- **Researcher 与 Prover 共用凭据**。接入后先执行 `initialize` 与 `tools/list`，按返回的 `inputSchema` 组织参数；仅看到 `list_exploration` 不代表具备认领权限，需单独确认 `claim_exploration` / `claim_next_exploration`。
- **预算与交接**：探索协议中的 `token_budget` 为旧字段、已被忽略，请以 `available_minutes` 与代理的 `--max-calls` / `--max-minutes` 控制上限。达到本地预算后，代理会拦截新的认领与写入，但放行 `publish_exploration(category="handoff", ...)`（允许携带 `work_id`、`agent_id`、`epoch`、`content`、`category`、`tokens_used`、`model_id`、`harness`），以便释放租约。
- **范围限制**：
  - `node_scope` 为空（整题授权）：允许 `claim_next_exploration(task_id="<TASK_ID>", ...)`（每次单题）或 `claim_next_node(task_ids=["<TASK_ID>"], ...)`。
  - `node_scope` 非空（子树授权）：禁止使用整题自动领取；先用 `list_exploration` 核对 `node_id` 处于 `node_scope` 内，再使用定向 `claim_exploration(work_id=..., ...)` 或 `claim_node(node_id=..., ...)`。
- **分页游标**：工单列表、探索事件与任务笔记分别维护各自的单调游标——`after_work_id`、`since_id`、`after_note_id`。读取超过单页（如 100 条）时务必循环翻页。
- **检索降级**：调用 `search_success_cases`、`search_toolkit_catalog`、`check_route_barriers` 时，同时核对 `using_builtin_fixture`、`index_source`、`load_warning` 与 `available`；索引降级或不可用时不得直接得出「缺少数学工具」结论。
- **退出与停领**：结束前确认活动租约已归零（探索工单需发 `category="handoff"`，`complete` 不会释放租约）。

## 3. gzip 压缩与 HTTP 429 行为

- 客户端传输层（`http_transport.py`）对所有 `GET`/`POST` 自动发送 `Accept-Encoding: gzip` 并解压 `gzip` / `x-gzip` 响应（含错误响应体）。
- 仅对白名单只读轮询接口在 `Retry-After` 为 `1`–`2` 秒且未超出本次超时时执行**至多一次**退避重试：
  - REST `GET`：`/api/tasks`、`/api/tasks/<id>`、`/api/tasks/<id>/explorations`、`/api/tasks/<id>/notes`、`/api/research/projects`、`/api/v4/projects`、`/api/v4/projects/<id>`（含 `/work`、`/deliveries`、`/knowledge` 及其下级项）、`/api/dispatch/queue`、`/api/cluster/live`、`/api/leaderboard`、`/api/verifiers`。
  - MCP 只读工具：`get_task_overview`、`get_cluster_verifiers`、`get_leaderboard`、`get_dispatch_queue`、`list_tasks`、`get_task_summary`、`list_exploration`、`list_notes`、`list_open_nodes`、`list_active_leases`、`get_lease_status`、`list_replan_proposals`、`search_verified_lemmas`、`list_global_notices`、`search_toolkit_catalog`、`search_success_cases`、`check_route_barriers`、`read_exploration_context`，以及映射到上述只读工具的 v4 正交工具调用（`list_work`、`inspect_task`、`search_knowledge`、`manage_lease(action=status|list)`、`replan_node(action=list)`、`task_notes(action=list)`、`notices(action=list)`）。
- 写入调用（如 `claim_*`、`publish_exploration`、`submit_proof`）绝不自动重放。
- 收到 HTTP 429 时：
  - 若响应体为 `{"error": "compression required"}`，`mcp` 返回 `-32013`（`data.error = "compression_required"`，不附 `retry_after_seconds`）并退还本次 `--max-calls` 计数；`api` / `doctor` 在 stderr 输出 `Host HTTP 429 (compression required): check proxy forwarding of Accept-Encoding: gzip and response decoding`（不输出重试秒数），便于与普通限流区分。
  - 若为普通限流，只读 MCP 工具返回 `-32013`（附 `retry_after_seconds`）并退还本次计数，其他 MCP 调用返回 `-32603`（`data.error = "rate_limited"`）；`api` / `doctor` 在 stderr 输出 `Host HTTP 429` 及 `; retry after <N>s`（当响应头含合法整数 `Retry-After` 时）。

## 4. 边界说明

- 本仓库遵循 [AGENTS.md](../AGENTS.md)，保留 4 条成员 CLI。`scripts/check_scope.py` 对照 `2849eef` 的 6,256 行报告包文件行数差值，包总行数超过 1,800 行时给出警告。运行时 `--project` 自动拦截参数未内置于 `mcp` 子命令。
- 服务端 closeout 交付账本提交依赖 Engine 侧 E1 契约重启（参见 `ProofMesh-org/ProofMesh#833`），待契约定稿后由参与方按文档通过 `api` 提交或另行适配。
