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
GitHub 设备授权，按角色注册 MCP、后台 Prover 或可选 Verifier。

## 命令

```sh
proofmesh-client clients                 # 列出已收录的 Agent 客户端
proofmesh-client connect --client codex  # 打印 MCP 注册片段
proofmesh-client doctor --mcp-config ~/.codex/config.toml
proofmesh-client upgrade --url "$PROOFMESH_URL" --check
proofmesh-client provide --url "$PROOFMESH_URL" --client codex --model gpt-5.4
proofmesh-client status --url "$PROOFMESH_URL"
```

只安装客户端时使用 `proofmesh-client` 和 `proofmesh-mcp-stdio`。Host 运维命令
（`serve`、`verifier-worker`、`init-tokens` 等）仍由 Engine 仓的 `proofmesh`
提供。远程 stdio 代理的 `--db` 模式会懒加载已安装的 Engine；缺少 Engine 时给
出明确错误，绝不回退创建本地黑板。

## 构建发行包

```sh
python -m proofmesh_client.bundle dist
```

产物：

- `client.pyz` 与 `client.pyz.sha256`
- `install.sh`、`install.ps1`（保留 `__ORIGIN__` 占位符，由 Host 注入）
- `client-catalog.json`（给 Host/Web 消费的适配目录）
- `client-bundle.json`（版本、契约范围和文件摘要）

Host 按 `client-bundle.json` 提供一组一致的制品，并保留旧路径
`/install.sh`、`/install.ps1`、`/client.pyz`、`/client.pyz.sha256`。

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
Lean、Docker 或真实团队凭据。可选的真实 Host 冒烟：

```sh
PROOFMESH_ENGINE=../ProofMesh python -m pytest -q tests/test_e2e_engine.py
# 或
python scripts/e2e_engine.py --engine ../ProofMesh
```

## 迁移状态

从 [ProofMesh](https://github.com/ProofMesh-org/ProofMesh) 的 `main@e38cc46`
迁出客户端部分（#271、#272、#275）。Host 侧的 bundle 分发、Engine 的入口切分和
Verifier Worker 制品仍在原仓推进；本仓不依赖它们即可独立构建和测试。
