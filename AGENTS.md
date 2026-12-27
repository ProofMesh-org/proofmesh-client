# ProofMesh Client 仓库约定

- Python 3.11+，运行时仅标准库。pytest 只用于开发。不得导入 Engine 包、访问数据库或提供 --db 模式。
- 成员 CLI 只有 mcp、login、doctor、api。客户端保留协议转发、预算与租约保护、设备授权、配置说明和分发。
- 禁止新增 Agent 适配表、路径探测、配置改写和回滚器、后台服务管理、模型启动参数、Prover 提示词或 Host REST 报表封装。允许输出供用户复制的通用 MCP 配置说明。
- Engine 负责 Verifier 镜像、Compose 模板和发布策略。仅在用户明确选择后，客户端可一次性部署或停用 Engine 定义的 Compose 服务。Docker 负责常驻运行，Watchtower 仅在用户明确启用时负责自动升级，Worker 自行排空。不得把 Worker 代码装进 client.pyz。
- 不提交真实凭据、KProof、未核验证明、租约或工作目录。使用 fake Host 和公开玩具题。
- 新增 CLI 命令须按职责单独评审。不得引入常驻客户端服务、主机计划任务、第三方配置改写或后台 Prover 编排。
- 范围棘轮（`scripts/check_scope.py`）对 `proofmesh_client/`、`proofmesh_build/`、`scripts/`、`tests/` 总行数及包内单文件上限执行硬门禁。保持代码清晰，不为绕过门禁压缩语句或迁移运行时代码。
- 保留契约 1、设备派生向量、标准输入输出协议和私有凭据权限。兼容性变更需同步迁移与回退说明。
- PR 聚焦单一议题，部分覆盖用 Refs。附 pytest、构建、隔离运行和相关的 Engine 冒烟证据。

## 发布

1. 同一提交更新 pyproject.toml 和 proofmesh_client/__init__.py。干净检出按 CONTRIBUTING.md 验证，确认矩阵、导入隔离、engine-smoke 和目标部署的设备登录通过。
2. 在包含全部内容的提交打 vX.Y.Z 标签。发布流程生成草稿，检查 5 个附件、版本和迁移说明。
3. 验证 Host 实际下载、脚本替换、Web 引导、Verifier 部署与回滚后再公开 Release 并设为 Latest，记录已测版本组合。
