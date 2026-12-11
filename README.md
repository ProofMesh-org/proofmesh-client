# ProofMesh Client

ProofMesh 的成员客户端：远程 MCP stdio 代理、成员 CLI、Agent 配置与发现、
Prover 运行器、GitHub 设备登录和安装升级流程。

客户端通过 MCP 和 HTTP 连接团队 Host。Host 持有团队黑板、租约和证明状态；
本仓不打开 SQLite 黑板，也不包含验证器、Host 或页面实现。

## 安装

成员机器使用 Host 提供的安装入口：

**Linux / WSL**

```sh
curl -fsSL https://proofmesh.goldbach.tech/install.sh | sh
```

**Windows PowerShell**

```powershell
irm https://proofmesh.goldbach.tech/install.ps1 | iex
```

安装器下载 `client.pyz` 与 SHA-256，校验通过后运行安装向导。向导完成
GitHub 设备授权，按角色注册 MCP 或后台 Prover。

## 命令

```sh
proofmesh-client clients                 # 列出已收录的 Agent 客户端
proofmesh-client connect --client codex  # 打印 MCP 注册片段
proofmesh-client doctor --mcp-config ~/.codex/config.toml
proofmesh-client doctor --url "$PROOFMESH_URL" --token "$PROOFMESH_TOKEN"
proofmesh-client upgrade --url "$PROOFMESH_URL" --check
proofmesh-client provide --url "$PROOFMESH_URL" --client codex --model gpt-5.4
proofmesh-client status --url "$PROOFMESH_URL"
proofmesh-client components            # 查看已安装的 client/worker 组件
proofmesh-client worker enroll --host "$PROOFMESH_URL" --name gpu-1 \
  --role draft_verifier --token-out ~/.config/proofmesh/verifier.token
proofmesh-client worker install --release ./worker-release --host "$PROOFMESH_URL" \
  --name gpu-1 --role draft_verifier --token-file ~/.config/proofmesh/verifier.token
```

Client 只提供成员侧功能：远程 MCP、成员 CLI、Agent 配置、Prover runner、
设备登录、安装与自更新。它不包含 Host、SQLite/PostgreSQL 黑板、Verifier
或本地 stdio 代理。Host 运维命令（`serve`、`verifier-worker`、`init-tokens`
等）由 Engine 仓的 `proofmesh` 提供。`proofmesh-mcp-stdio` 只支持 `--url`。

### 与 Verifier 同机部署

Client 用一个 `components.json` 账本管理两种独立组件：

- `client`：profile 的 `client.pyz`，每个 Prover/Planner 一条；
- `worker`：从 Engine 发布的 `worker-bundle.json` + 制品安装的 Verifier Worker，独立 token、独立 systemd 任务；这是**直接部署**（本机 `worker.pyz` + 本机 Lean/Mathlib），由 `worker install / update / remove / status` 管理。

安装向导也可一次装完：

```sh
curl -fsSL https://proofmesh.goldbach.tech/install.sh | sh -s -- \
  --with-verifier --worker-release ./worker-release --worker-name gpu-1 \
  --worker-role draft_verifier
```

不传 `--worker-token-file` 时，向导复用同一次 GitHub 设备授权，按角色派生并写入
私有 verifier token；也可以先 `worker enroll` 单独生成 token。

镜像由 Engine 镜像负责人提供 digest，Client 只消费，不构建。交接说明见
[`docs/WORKER_IMAGES.md`](docs/WORKER_IMAGES.md)。

**容器化 Verifier 不由客户端安装。** 客户端只负责用 `worker enroll` 生成 token；
容器本身是仓库里的静态资产，下载即用：

```sh
proofmesh-client worker enroll --host "$PROOFMESH_URL" --name proofmesh-verifier \
  --role draft_verifier --token-out token.txt
cp deploy/verifier/.env.example deploy/verifier/.env && chmod 600 deploy/verifier/.env
#   把 token.txt 的内容填进 PROOFMESH_TOKEN，填好 PROOFMESH_URL，
#   PROOFMESH_WORKER_ID 保持 proofmesh-verifier（与上面的 --name 一致）
cd deploy/verifier && docker compose up -d && docker compose ps   # health 即就绪判据
```

细节（角色档位、健康判定、旧 Docker 客户端升级、digest 审计）见
[`deploy/verifier/README.md`](deploy/verifier/README.md)。安装器的
`--verifier-mode` 只接受 `direct`；传 `docker` 会直接指向上面这份 compose 资产。

`worker` 的 release 目录/HTTPS 基址需要包含 `worker-bundle.json` 和制品；manifest 的 `argv` 支持 `{python}`、`{artifact}`、`{host}`、`{token_file}` 占位符。Client 只下载、校验、注册服务，不包含 Worker 代码。

## 构建发行包

```sh
python -m proofmesh_client.bundle dist
```

产物：

- `client.pyz` 与 `client.pyz.sha256`
- `install.sh`、`install.ps1`（保留 `__ORIGIN__` 占位符，由 Host 注入）
- `client-catalog.json`（给 Host/Web 消费的适配目录）
- `client-bundle.json`（版本、契约范围和文件摘要）

Host 的 `--client-artifacts-dir`（或同域静态发布目录）提供
`/install.sh`、`/install.ps1`、`/client.pyz`、`/client.pyz.sha256` 四个稳定路径。
`client-bundle.json` 是发布元数据；Host 若同时提供它，`upgrade` 用语义版本，
否则按 `client.pyz.sha256` 做内容哈希热更新。

## 兼容边界

- 本仓的 `proofmesh_client` 包与 Engine 的 `proofmesh` 包可同时安装。
- profile 目录、`profile.json` 字段、keyring slot、DPAPI 格式和 systemd/计划任务
  名称保持与迁移前一致。
- `lease_epoch`、`submission_id`、`job_id` 语义由 Host 契约固定。代理只在进程内
  跟踪回执；升级不序列化在途租约，由 Host 按租约过期回收。
- 服务端接口基线见 Engine 仓 `docs/INTERFACE_CONTRACT.md`（#273）。本仓按
  `CONTRACT_VERSION = 1` 消费。

## 开发

```sh
python -m venv .venv && . .venv/bin/activate
python -m pip install -e '.[dev]'
pytest -q
python -m proofmesh_client.bundle dist
python -I dist/client.pyz --version
```

仅使用 Python 3.11+ 标准库；pytest 只用于开发。测试使用 fake Host，不需要
Lean、Docker 或真实团队凭据。可选的真实 Host 冒烟（dev 分支需要 PostgreSQL）：

```sh
PROOFMESH_ENGINE=../ProofMesh \
PROOFMESH_E2E_DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:5432/proofmesh \
python -m pytest -q tests/test_e2e_engine.py
# 或
python scripts/e2e_engine.py --engine ../ProofMesh \
  --database-url postgresql://postgres:postgres@127.0.0.1:5432/proofmesh
```

## 迁移状态

从 [ProofMesh](https://github.com/ProofMesh-org/ProofMesh) 的 `dev` 分支
（headless Engine）迁出成员客户端（#271、#272、#275）。Client 只通过
HTTP/MCP 连接 Host，不导入 `proofmesh` 包，也不携带服务端代码；Host 从
`--client-artifacts-dir` 或同域静态目录提供四个发行文件。

### Planner 监控与成员查询

`proofmesh-client planner-watch --url "$PROOFMESH_URL" --changes-only` 输出新阻塞的节点版本和新出现的待审提案。
可用 `--task-id` 限定任务，`--once` 读取一次，`--interval` 指定轮询秒数。
`--on-event-cmd` 指定本地可执行程序，事件通过环境变量 `PROOFMESH_WATCH_EVENT_JSON` 传入。

`status --ready-only` 请求 Host 筛选已就绪的任务目录。
`notes list|post` 和 `proposals list|approve|reject` 支持原仓写法，原有连字符命令继续可用。
`credits`、`export-merged`、`metacognition`、`reflect`、`red-team` 接受位置任务 ID 和 `--task-id` 两种写法。
`verifiers`、`metacognition` 和 `reflect` 默认输出 JSON，加 `--text` 可查看文本报告。
