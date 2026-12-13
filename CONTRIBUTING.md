# 贡献指南

Python 3.11+，零第三方运行时依赖。安装开发环境后在干净检出运行以下命令。HTTP 测试需要回环端口。

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
pytest -q
python scripts/check_version.py v3.0.0
python scripts/check_scope.py
python -m proofmesh_client.bundle dist
python scripts/check_bundle.py dist
python -I dist/client.pyz --version
sh -n dist/install.sh
```

源码按 HEAD 下 proofmesh_client/ 的 Git blob 统计，含脚本、空行和数据。对照 2849eef 的 6,256 行，v3 上限 1,251 行。禁止将运行时逻辑移到开发脚本绕开检查。架构边界见 AGENTS.md。

CI 的 engine-smoke 使用 PostgreSQL 16 和 Engine ff7e0eb，后端为 mock。设置 PROOFMESH_E2E_DATABASE_URL 并安装 psycopg 后运行
`python scripts/e2e_engine.py --engine PATH --bundle dist/client.pyz`。
对已获授权的部署，使用测试账户环境变量 PROOFMESH_TOKEN 和
`python scripts/e2e_engine.py --url "$PROOFMESH_URL" --bundle dist/client.pyz` 检查 MCP 握手及工具目录。该命令不领单。

一个 PR 聚焦一个 Issue。记录检查结果和迁移影响。只使用公开玩具任务和临时凭据。
