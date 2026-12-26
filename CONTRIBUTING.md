# 贡献指南

Python 3.11+，零第三方运行时依赖。安装开发环境后在干净检出运行以下命令。HTTP 测试需要回环端口。

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
pytest -q
python scripts/check_version.py "v$(python -c 'import proofmesh_client; print(proofmesh_client.__version__)')"
python scripts/check_scope.py
python -m proofmesh_client.bundle dist
python scripts/check_bundle.py dist
python -I dist/client.pyz --version
sh -n dist/install.sh
```

发布前请将 `check_version.py` 的参数显式指定为目标发布标签（例如当前版本对应 `v4.2.0`），确保 `pyproject.toml` 与 `proofmesh_client/__init__.py` 一致。

范围检查默认统计工作区中所有受跟踪文件（含安装器、脚本、空行和数据；传 `--head` 可对照 `HEAD` Git blob），以 `2849eef` 的 6,256 行为基准报告有符号行数差值，并对 `proofmesh_client/`、`proofmesh_build/`、`scripts/`、`tests/` 目录上限与包内单文件 570 行上限执行硬门禁（超限或读取错误均返回退出码 1）。禁止将运行时逻辑移到开发脚本绕开检查。架构边界见 [AGENTS.md](AGENTS.md)，版本、渠道与迁移边界见[兼容、迁移与回滚说明](docs/COMPATIBILITY.md)。

CI 的 `engine-smoke` 使用 PostgreSQL 16 和固定提交的 v4 Rust Engine（`pm-host`），后端为 mock；`participant-smoke` 另在真实 Lean + Mathlib 环境下对接固定 v4 `pm-host` 与 `ProofMesh-Verifier` 验证打包产物及 `compose.yml` 一致性。本地设置 `PROOFMESH_E2E_DATABASE_URL` 并安装 `psycopg` 后可运行：
`python scripts/e2e_engine.py --host PATH/TO/pm-host --bundle dist/client.pyz`（或 `--engine PATH` 使用已构建的 `pm-host`）。
对已获授权的部署，使用测试账户环境变量 `PROOFMESH_TOKEN` 和
`python scripts/e2e_engine.py --url "$PROOFMESH_URL" --bundle dist/client.pyz` 检查 MCP 握手及工具目录。该命令不领单。

更新 `proofmesh_client/installers/compose.yml` 时，在同一提交中将 `.github/workflows/ci.yml` 的 `participant-smoke` 指向提供该模板的 Engine 完整提交 SHA。独立 Verifier 版本取自该提交的 `tests/cross_repo/workbenches-v1.json`。`engine-smoke` 单独维护兼容性基线。构建 Worker 前，CI 会把源码模板和 `dist/client.pyz` 内的模板分别与 Engine 模板逐字节比较。回退时一并还原模板和对应的 Engine 引用。

涉及 Verifier 的改动须区分一次性部署与常驻运行。前者需要用户明确选择，后者由 Docker 和按需启用的 Watchtower 负责。镜像、模板和发布策略由 Engine 维护，Worker 自行排空。新增 CLI 命令须单独审查职责。

一个 PR 聚焦一个 Issue。记录检查结果和迁移影响。只使用公开玩具任务和临时凭据。
