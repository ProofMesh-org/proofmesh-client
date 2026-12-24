# Client 迁移与回滚

当前客户端要求 Host 在 GitHub 设备授权轮询中直接签发已获准角色的 PAT。仅返回 v1 setup 的站点须升级 Host 后再登录。若需回退，请使用与旧 Host 配套的客户端，并保留已有凭据。

## 历史版本 3.0

Client 版本与 Engine 版本独立。v3 使用契约 1。CI 用固定 Engine ff7e0eb 和 PostgreSQL 验证 MCP。
目标 Host 须分别实测登录、工具目录和 Verifier 通信，不能从 Engine 主版本号推断就绪。
首次登录要求 GitHub Device Flow v1、账号查询和批量设备激活。支持 `/api/github/join` 的开放站点可在安装时自动加入。旧站点须先绑定，私有站点遵循管理员的邀请设置。

## 从 2.x 迁移

1. 保留当前安装包、原配置、旧设备授权和服务名。暂停旧后台 Prover 领单，保存检查点并核实未决提交回执。停止旧服务后再切换。必要时用原版本的卸载工具撤销旧 MCP 注册。
2. 从独立 v3 入口运行新脚本。新 pyz 在 POSIX 的 ~/.local/share/ProofMesh/v3 或 Windows 的 %LOCALAPPDATA%/ProofMesh/v3。脚本按 Host 和成员隔离 ~/.config/proofmesh 下的设备文件。显式单角色 login 默认写 ~/.config/proofmesh/token。POSIX 权限须为 0600，Windows 使用账户私有目录并检查 ACL。
3. 用新的设备名登录，避免同名设备轮换导致回退凭据失效。重装会向同一 Host 校验成员和角色。单账号且所选身份全部有效时跳过登录。多账号、缺少身份或凭据失效时重新授权，只为缺失或失效的身份补发凭据。可用 `--reauthorize`（PowerShell 使用 `-Reauthorize`）切换账号。不会自动向其他站点发送旧版令牌或显式单角色 login 的独立文件。
4. 把 `mcp PROFILE` 改为终端给出的 `mcp --url … --token-file …`。启动 Agent，核对工具和身份。确认工作正常后再按原平台方式处理旧 systemd 服务、计划任务、keyring、DPAPI、profile 和组件账本。新版不会读取或清除它们。

## 命令变化

- install、register、run、clients、connect 和自动卸载退出。脚本输出标准启动参数，由用户或其 Agent 完成注册。
- provide、prover-prompt、--agent-slot、无效的 --allow-agent-approve-replan 参数退出。Agent 自行调度，权限由 Host 决定。
- Verifier 部署已随 ProofMesh v4（Cutover-3B）迁至独立服务 [ProofMesh-Verifier](https://github.com/ProofMesh-org/ProofMesh-Verifier)（`PM_VERIFY_URL` / `PM_VERIFY_WORKER_TOKEN` / `PM_VERIFY_WORKER_ID` + `--service`）；原 `worker.pyz` 与直连 `pm-host` 的 Docker/Direct 路径退役。客户端内置的 `compose.yml` 与 Engine `deploy/verifier/compose.yml` 保持一致；菜单 4 自动配置 Docker Compose v2，使用 `PM_VERIFY_WORKER_TOKEN_FILE` 运行镜像原生 `pm-worker --service` 直连统一 `pm-verifier-server` 的 Worker 端口（长轮询 + 兼容探测）。菜单 4 仍只申请草稿权限，管理员授权后沿用原 `draft_verifier.token`、实例 ID 和 Compose 项目，通过自检与负向探针后即可承接正式 L1；取消授权自动退回草稿。旧 `participant-v3.1/v3.2` 容器由服务端兼容层继续平滑承载。旧 Direct 模式继续给出迁移指引。
- MCP stdio 代理已兼容 v4 正交工具集（`list_work`、`inspect_task`、`search_knowledge`、`manage_lease`、`submit_proof(mode=draft|final)`、`decompose_node(mode=skeleton|refinement)`、`task_notes`、`notices`、`manage_task`、`replan_node`），并在 Host 退役内置 `verify_draft` 时放行当前有效租约的 `submit_proof` 提交；`api` 命令对 `/api/v4/projects` 只读路径支持有界 429 重试。
- status、planner-watch、live、dispatch-queue、tiers、search-toolkit、notes、proposals、credits、leaderboard、verifiers、metacognition、reflect、red-team 及其别名改用 Web、MCP 或 api。api 不提供轮询、报表格式化、export-merged 和 certificate 的文件导出功能。依赖旧导出校验的自动化先保留固定版本。
- upgrade、--restart 退出。重跑脚本或核对同版本摘要后替换 pyz，随后自行重启 Agent。

## 分发与回滚

保留 v2 的独立地址和完整制品。旧升级器可能直接用 v3 覆盖现有 profile，先在隔离地址试装。
v3 渠道同域提供 client.pyz、client.pyz.sha256、install.sh、install.ps1、client-bundle.json（主站路径为 `/client/v3/`；`v3-dist` 分支保留同一套制品）。
manifest 采用 schema 1，不再提供 client-catalog.json。团队 Host 渲染真实地址。主站也可以直接使用 Engine 联合发布的 v3-dist 渠道。
Compose 固定在 client.pyz 内，不需要额外静态路由。主站邀请页直接使用 v3-dist，其他团队的 Web 读取同域 Client manifest 选择接入说明。

Client 日常 PR 以 dev 为目标。PR、dev 和 main 均用固定的 Engine 提交在本地构建镜像，验收安装和草稿正反例。dev 和 main 只保存测试制品。Engine 发布清单固定已审查的 Client 提交，允许使用尚未合入 main 的候选。Engine 在两个架构上验收同一安装包，确认正式镜像可用且生产 Host 验收通过后更新 v3-dist，逐项核对五份公开制品，最后切换 Web。之后合入 Client main 不会覆盖已发布的安装包。Client 自身的版本标签仍只创建 Release 草稿。

出现登录、权限、派单、租约异常时停止推广，恢复原 Web 说明与上一组制品，切回原命令及有效设备授权。
对照 Host 核实未决任务，保持原 submission_id、lease_epoch 和 job_id 语义，避免重复提交。
回滚不涉及数据库变更，不移动已发布标签。

### DEV 预发测试

Engine 的 dev 流水线按 Engine 提交构建独立的 Client 测试包，使用预发站 https://proofmesh.dwknowledge.cloud 和绑定该提交的 Verifier 镜像。测试包带有 `.dev0+g` 版本标记，安装目录为 `v3-dev`，MCP 服务名带 `-dev`，凭据及 Compose 项目按 Host 和成员隔离。正式渠道继续使用 `v3-dist`。预发站身份与主站独立。自助加入需同时部署新版 Host 和 DEV 安装包。

```sh
curl -fsSL https://raw.githubusercontent.com/ProofMesh-org/ProofMesh/v3-dev-dist/install.sh | sh -s -- verifier
```

Windows PowerShell 使用以下命令。省略身份参数可打开四身份多选菜单。

```powershell
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/ProofMesh-org/ProofMesh/v3-dev-dist/install.ps1))) verifier
```
