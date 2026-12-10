# 贡献指南

## 运行时依赖

Python 3.11+ 标准库是唯一运行时依赖。pytest 仅用于开发测试。不要引入第三方运行时
依赖。

## 本地验证

```sh
python -m venv .venv && . .venv/bin/activate
python -m pip install -e '.[dev]'
pytest -q
python -m proofmesh_client.bundle dist
python -I dist/client.pyz --version
```

提交前在 PR 正文记录以上命令的结果。

## PR 约定

- 一个 PR 聚焦一个 Issue。标题推荐 `<type>(<scope>): <简短说明>`，说明尽量中文。
- 关联 Engine 仓议题时写完整仓库名，例如 `Refs ProofMesh-org/ProofMesh#275`。
- 未完工或仅供讨论的 PR 标为 Draft。
- 涉及 profile、凭据、安装入口或 MCP 注册格式的改动，必须说明对已有安装的兼容性。

## 安全与数据

- 测试只用 fake Host、公开玩具题和临时目录。
- 不提交真实令牌、设备凭据、团队数据库、KProof、租约或未核验证明。
- 写入客户端配置统一使用无 BOM 的 UTF-8。
