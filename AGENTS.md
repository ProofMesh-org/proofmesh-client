# ProofMesh Client 仓库约定

- Python 3.11+ 标准库是唯一运行时依赖。pytest 仅用于开发。
- `proofmesh_client` 是成员客户端包；**不要导入 Engine 的 `proofmesh` 包**。
  客户端只通过 HTTP/MCP 消费 Host。
- 客户端不打开数据库、不实现 Host、不包含 Verifier、Worker 或页面。Host 持有
  schema、证明状态、成员权限和协议。
- `proofmesh_client/stdio.py` 必须保持 Engine-free；CI 会检查导入隔离。
- Client 不提供 `--db` 本地模式；`proofmesh-mcp-stdio` 只接受 `--url`。
- profile 目录哈希输入 `[host, member, role]`、`profile.json` 字段、keyring slot、
  DPAPI 格式、systemd unit 和 Windows 计划任务名称都是兼容面，改动需要迁移方案。
- `client.pyz`、`client.pyz.sha256`、`install.sh`、`install.ps1`、`client-bundle.json`
  和 `client-catalog.json` 必须从干净检出构建。Host 的
  `--client-artifacts-dir`/静态发布目录提供四个稳定路径；`client-bundle.json`
  可选，缺失时 Client 按 `client.pyz.sha256` 做内容哈希热更新。
- 组件账本 `components.json` 只记录路径、版本、服务名和哈希，不记录明文 token。
- Worker 是 Engine 制品；Client 只按 `worker-bundle.json` 下载/校验/注册独立服务，
  不把 Worker 代码打进 `client.pyz`。
- 测试只用 fake Host 和公开玩具题。禁止提交真实令牌、设备凭据、KProof、租约或
  未核验证明。

## 版本发布流程

1. `proofmesh_client/__init__.py` 的 `__version__` 与 `pyproject.toml` 的 `version`
   在同一提交改为同一版本。
2. tag `vX.Y.Z` 必须打在包含全部发布内容的提交上。
3. 发布前从干净检出运行 `pytest -q`、`python -m proofmesh_client.bundle dist`，并核对
   `client-bundle.json` 与 `client.pyz.sha256` 一致。
4. 在 GitHub Release 上传 `client.pyz`、摘要、安装脚本、catalog 和 manifest，并置为
   Latest。
5. 记录支持的 Host 契约版本和 Engine 版本窗口。

## PR

- 一个 PR 聚焦一个 Issue；标题用 `<type>(<scope>): <简短说明>`。
- 部分完成写 `Refs ProofMesh-org/ProofMesh#275`，完整覆盖才写 `Closes`。
- PR 正文记录 `pytest -q` 和 `client.pyz` 冒烟结果。
