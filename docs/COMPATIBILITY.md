# 兼容性、迁移、分发与回滚

本文档记录 `proofmesh-client` 4.x 的版本与协议边界、历史版本差异、升级迁移、分发渠道（Stable / DEV）以及回滚与卸载步骤。日常安装与凭据路径/权限细则见 [README](../README.md#凭据路径与权限)。

## 当前 4.x 支持矩阵

| 项目 | 当前值 / 行为 | 说明与来源 |
| --- | --- | --- |
| 包版本 | `4.2.1` | 以 `pyproject.toml`、`proofmesh_client.__version__`、`client.pyz --version` 为准，与 Engine 版本独立 |
| 契约与清单 | 契约 `1` / manifest `schema: 1` | `client-bundle.json` 声明 `contract: {min: 1, max: 1}`，不再提供 `client-catalog.json` |
| 运行环境 | Python 3.11+（零第三方依赖） | 安装 Verifier（菜单 4）另需已启动的 Docker 与 Docker Compose v2（≥ 2.17） |
| 正式分发渠道名 | `v3-dist` / 同域 `/client/v3/` | `v3` 为保留的渠道与安装目录名（`ProofMesh/v3`），承载 4.x 制品，不代表包版本 |
| 登录与凭据协议 | GitHub Device Flow → Host 签发角色 PAT（`pmt_...`） | 仅调用 `/auth/github/device/start` 与 `/auth/github/device/poll`（读取 `issued`）；拒绝 `device_token_version == 1`，不调用 `/api/github/join` 或 `/auth/github/device/activate` |
| Verifier 接入协议 | HTTPS + `/v1/enroll`（兼容 `/v1/draft/enroll`）+ `pm-worker --service` | 内置 [Compose 模板](../proofmesh_client/installers/compose.yml) 锁定[参与者候选](participant-engine-lock.md)的固定镜像，与 Engine `deploy/verifier/compose.yml` 一致；若站点未返回 `worker_alias`，安装器拒绝破坏现有容器 |

目标 Host 须分别实测登录、MCP 工具目录和 Verifier 通信，不能仅从 Engine 主版本号推断就绪。CI 通过两类端到端检查覆盖协议：`engine-smoke` 使用固定提交的 v4 Rust Engine（`pm-host`）与 PostgreSQL 16 验证 MCP 代理握手与工具调用；`participant-smoke` 使用固定 v4 `pm-host` 与 `ProofMesh-Verifier` 在真实 Lean + Mathlib 环境下验证打包制品与 Verifier 安装流程。

## 历史版本 3.0 与 2.x 差异

- **3.0.x（历史行为）**：使用 GitHub Device Flow v1（`device_token_version == 1`）、账号查询、`/api/github/join` 与批量设备激活（`POST /auth/github/device/activate`，使用 `proofmesh-device-v1` HMAC 派生，历史向量保留在 [contract/README.md](../contract/README.md)）。现行 4.x 客户端遇到 `device_token_version == 1` 会立即报错并提示升级 Host，或改用与旧 Host 配套的历史客户端。
- **2.x（历史行为）**：使用独立 profile、旧版 `mcp PROFILE` 启动方式、后台服务/计划任务与旧版升级器；4.x 客户端不再读取或修改这些旧配置，且与 2.x 的安装目录、凭据存储完全隔离。

## 升级与迁移

Host 侧 v4 身份迁移与成员公告以 [ProofMesh 成员接入与 v4 升级](https://github.com/ProofMesh-org/ProofMesh/blob/dev/docs/MEMBER_ONBOARDING.md) 为准（参见 `ProofMesh-org/ProofMesh#1097`），此处仅说明客户端侧操作边界：

- **HTTPS 代理迁移与回退**：检查 `--proxy`、`PROOFMESH_PROXY` 和系统代理（包括 `HTTPS_PROXY`、`HTTP_PROXY`）。客户端拒绝使用 `https://` 代理，MCP 会在启动时退出。若允许直连，使用 `--proxy direct` 或设置 `PROOFMESH_PROXY=direct`。若必须经代理，请向管理员确认可信的 HTTP 代理端口，勿直接替换 URL 前缀。保留 Host 的 `https://` 地址。回退旧客户端时也应保留上述安全配置，旧版可能明文发送 CONNECT 和代理凭据。
- **客户端版本 vs 凭据是否需重签**：
  - 使用 2.14.0 等旧客户端的成员须升级至 4.x（以解决 gzip 压缩协商与 v4 协议兼容）。
  - 旧版 OAuth 授权或旧 GitHub v1 设备凭据须通过新版安装器重新授权；仍有效的成员令牌或已签发的角色 PAT 可先用 `doctor` 验证，能正常连接即继续使用，无需无故重签。
- **从 2.x 迁移四步**：
  1. 保留当前 2.x 安装包、原配置、旧授权与服务名；暂停旧后台 Prover 领单，保存检查点并核实未决提交回执，停止旧服务（必要时用原版本卸载工具撤销旧 MCP 注册）。
  2. 运行 [README](../README.md#快速接入) 中的安装命令；新 `client.pyz` 安装到独立的 `ProofMesh/v3` 目录，凭据按 Host 与成员隔离存放（详见 [凭据路径与权限](../README.md#凭据路径与权限)）。
  3. 重跑安装器时会按同一 Host 校验已有设备凭据，单账号且所选角色均有效时自动跳过登录，更换账号使用 `--reauthorize`（PowerShell 使用 `-Reauthorize`）。客户端不会自动向其他站点发送旧版令牌或显式单角色 `login` 产生的独立文件。
  4. 将 Agent 配置中的 `mcp PROFILE` 替换为终端输出的 `mcp --url ... --token-file ...`，启动 Agent 核对 `initialize`、`tools/list` 与身份；确认无误后再按原平台方式清理旧 systemd 服务、计划任务、keyring、DPAPI、profile 和组件账本。

### 重新授权和中断恢复

普通安装发现已保存的 PAT 与成员或角色不符时会停止。核对账号和站点后，使用安装器的 `--reauthorize`（PowerShell 使用 `-Reauthorize`）重新授权。已验证有效的角色会保留原凭据。独立的 `--token-out` 文件仍须选择新路径。

替换时客户端先将旧文件移到同目录的 `.<文件名>.conflict-*`，核验后再发布新文件。多角色写入失败会尝试逆序回滚。进程中途退出可能留下冲突副本或部分已更新的文件，持有旧文件写入句柄的程序仍能继续写入。

恢复前先停止相关安装器和写入程序。将冲突副本视为私密凭据，勿打印或上传。仅当原路径空缺、能确认唯一副本的来源且它是私有普通文件时，才将其移回原名，避免覆盖已有文件。POSIX 上确认权限为 `600`。如原路径已被占用或副本来源不明，保留各版本并在账号页核对、撤销不再使用的凭据，再重新授权。Windows 上请保留目录中的 `.proofmesh.lock`。

### 相对 2.x 的命令变化

- `install`、`register`、`run`、`clients`、`connect`、`upgrade`、`--restart` 和自动卸载退出。客户端提供 `login`、`doctor`、`api`、`mcp`，并输出标准启动参数由用户或其 Agent 注册。
- [`olean list/pull`](../README.md#lean-编译缓存) 是可选的独立命令。需要 Host 支持快照查询和授权，旧 Host 返回 404 时可继续在本地构建。无需迁移凭据或 MCP 配置。退回旧客户端后可按项目原有流程重新构建缓存。强制退出或断电可能中断逐文件替换，恢复前请核对工作区，必要时从可信源码重新构建。
- v1 安装要求可信导出端确认所有模块均为传统单文件产物，在 `olean-manifest.v1.json` 顶层标记 `"artifact_layout": "single-olean-v1"`，并将清单和分片一同登记。客户端不会执行或解析不受信的 Lean 产物来猜测模块布局。缺少清单或标记的旧单文件快照可用 `--force-toolchain` 仅下载，不会写入 Lake。需要安装时请重新审核、导出和登记，勿手工补标记。未知布局与含额外配套文件的归档均拒绝。已有同模块配套文件时请使用干净工作区或在原工程重新构建。
- `provide`、`prover-prompt`、`--agent-slot` 与无效的 `--allow-agent-approve-replan` 退出；Agent 自行调度，权限由 Host 决定。
- Verifier 部署已随 ProofMesh v4（Cutover-3B）迁至独立服务 [ProofMesh-Verifier](https://github.com/ProofMesh-org/ProofMesh-Verifier)（`pm-worker --service`）；原 `worker.pyz` 与直连 `pm-host` 的 Docker/Direct 路径退役（`--direct` 给出迁移提示）。菜单 4 自动通过 Docker Compose v2 以 `PM_VERIFY_WORKER_TOKEN_FILE` 运行统一验证节点（详见 [README 独立验证节点](../README.md#独立验证节点)）；旧 `participant-v3.1/v3.2` 容器由服务端兼容层平滑承载。
- MCP stdio 代理使用 v4 正交工具集（`list_work`、`inspect_task`、`search_knowledge`、`manage_lease`、`submit_proof(mode=draft|final)`、`decompose_node(mode=skeleton|refinement)`、`task_notes`、`notices`、`manage_task`、`replan_node`）；草稿验证统一通过 `submit_proof(mode="draft")`，正式提交复用同一工具的 `mode="final"`。内置草稿队列退役时，仍允许持有有效租约的成员提交正式证明；`api` 对 `/api/v4/projects` 等只读路径支持有界 429 重试（见[研究项目指引](RESEARCH_PROJECTS.md#3-gzip-压缩与-http-429-行为)）。
- PMEV 单文件用 `--channel pmev`，多文件用 `--module-dir` 或 `--module`，客户端可发送草稿和正式提交，正式多文件需站点已开通。模块限普通 `.lean` 文件，目录内不要放链接。多末端须用 `--root-module` 指定证明模块，并提供补充正文。旧站点沿用默认通道单文件提交。
- 只有 `/mcp` 和 `/api/verification-jobs` 的 PMEV 请求超过 64 KiB 时才默认压缩请求体。确认站点支持后可用 `PROOFMESH_GZIP_REQUEST=1` 为这两个入口的普通请求开启压缩，设为 `0` 可关闭。不会因压缩失败自动重发写请求。响应解压不受影响。
- 迁移旧 MCP 调用时，按 `tools/list` 返回的参数模式改用正交工具，例如用 `manage_lease(action="renew")` 续租。按提交键查询 `get_verification_job` 时，`operation` 沿用 Host 保存的操作标识。需回退到旧调用时，配套恢复支持旧别名的 Host、客户端和调用方。
- `status`、`planner-watch`、`live`、`dispatch-queue`、`tiers`、`search-toolkit`、`notes`、`proposals`、`credits`、`leaderboard`、`verifiers`、`metacognition`、`reflect`、`red-team` 及其别名改用 Web、MCP 或 `api`；`api` 不提供轮询、报表格式化及 `export-merged` / `certificate` 文件导出。

## 分发渠道

### 正式渠道（Stable：`v3-dist` 与同域 `/client/v3/`）

- 正式渠道发布 5 份公开制品：`client.pyz`、`client.pyz.sha256`、`install.sh`、`install.ps1`、`client-bundle.json`（`compose.yml` 内嵌在 `client.pyz` 内，无需额外静态路由）。
- 主站可通过同域 `/client/v3/`（由 `scripts/build_hosted.py` 生成，将脚本与制品同时固定在同源站点）或 GitHub `ProofMesh-org/proofmesh-client` 的 `v3-dist` 分支提供安装；其他团队站点渲染各自真实同域地址并读取同域 `client-bundle.json`。
- 正式发布流水线从组织级 Actions 变量 `PROOFMESH_PRODUCTION_ORIGIN` 读取主站地址，显式传入 `python -m proofmesh_client.bundle dist --production-origin "$PROOFMESH_PRODUCTION_ORIGIN"` 及 `python -m scripts.build_hosted dist --production-origin "$PROOFMESH_PRODUCTION_ORIGIN"`。必须为使用合法多段 DNS 名、不带路径的 HTTPS origin，缺失或非法值直接失败；不得与 `--dev-revision` 混用。本地构建不传参数仍使用历史默认主站地址。
- 保留 2.x 独立地址与完整制品；旧升级器可能直接覆盖现有 profile，升级前先在隔离环境试装。
- Client 日常 PR 以 `dev` 为目标。PR、`dev` 和 `main` 的 CI 仅保存测试制品；Engine 发布清单固定已审查的 Client 提交，在双架构验收安装包、确认正式镜像可用且生产 Host 验收通过后再更新 `v3-dist`、核对五份公开制品并切换 Web。此后合入 Client `main` 不会覆盖已发布安装包；Client 仓库的 `vX.Y.Z` 标签仅创建 GitHub Release 草稿。

### DEV 预发测试渠道（`v3-dev-dist`）

Engine 的 `dev` 流水线按 40 位 Engine 提交哈希构建独立 Client 测试包（`python -m proofmesh_client.bundle dist --dev-revision <40-hex-sha> --staging-origin "$PROOFMESH_STAGING_ORIGIN"`），与正式渠道完全隔离：

- 版本号附 `.dev0+g<12位提交前缀>` 标记，`client-bundle.json` 附加 `channel: "dev"` 与 `engine_commit`。
- 预发公网地址由组织级 Actions 变量 `PROOFMESH_STAGING_ORIGIN` 提供，显式传入打包器及 `python -m scripts.build_hosted` 的 `--staging-origin`；必须为不带路径的 HTTPS origin，缺失或非法值直接失败，不回退到任何站点。Verifier 镜像仍绑定 Engine 提交 `participant-v3-dev-<40位提交>`。
- 安装目录隔离为 `ProofMesh/v3-dev`（Windows 为 `%LOCALAPPDATA%\ProofMesh\v3-dev`），MCP 服务名附 `-dev` 后缀（`proofmesh-dev` / `proofmesh-planner-dev`），凭据目录与 Compose 项目名按 Host URL 与成员隔离。
- 预发站身份独立于主站；DEV 测试包**不支持** `--auto-upgrade`（仅支持固定镜像）。

```sh
curl -fsSL https://raw.githubusercontent.com/ProofMesh-org/ProofMesh/v3-dev-dist/install.sh | sh -s -- verifier
```

Windows PowerShell（省略末尾角色参数可打开四身份多选菜单）：

```powershell
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/ProofMesh-org/ProofMesh/v3-dev-dist/install.ps1))) verifier
```

## 升级、回滚与卸载

### 成员侧升级

- **推荐方式**：重新运行 [README](../README.md#快速接入) 的安装脚本。脚本自动校验 `client.pyz.sha256`、复用有效凭据并原子替换 `client.pyz`；如安装了 Verifier，会按事务方式拉取/重建容器并等待健康检查，随后自行重启使用 MCP 的 Agent。
- **离线/手动替换 `client.pyz`**：从同一渠道下载 `client.pyz` 与 `client.pyz.sha256`，核对 SHA-256 一致后再替换目标路径中的 `client.pyz` 并重启 Agent。
- **切换 Verifier 自动升级策略**：重跑安装脚本并传入 `verifier --auto-upgrade`（开启）或 `verifier --no-auto-upgrade`（关闭并切回锁定镜像；PowerShell 分别使用 `-AutoUpgrade` / `-NoAutoUpgrade`）。

### 成员侧与 Verifier 回滚

- **Verifier 更新失败时**，安装器会用快照恢复旧 `participant.yml`、`participant.override.yml`、`participant.auto-upgrade.yml`、`participant.json` 和已改写的 Mode B 凭据卷。启动、健康检查或注册自检失败都会触发回滚。
- **旧配置使用浮动标签 `participant-v3` 时**，安装器在拉取前查询旧容器。若查询失败、有多个容器或无法确认镜像 ID 和状态，安装器会中止更新并保留现有服务。请检查 Docker 和该项目的 `docker compose ... ps -a` 输出后重试。
  - 原先运行的 Verifier 会按旧镜像 ID 重建。只有 Compose 等待就绪成功，且再次核对镜像 ID 和运行状态一致，安装器才报告已重启旧服务。
  - 原先已停止的 Verifier 只按旧镜像 ID 重建并保持停止。若已确认没有旧容器，回滚时只清理候选 Verifier。
  - 若远程 `participant-v3` 存在异常，应立即执行 `verifier --no-auto-upgrade`（PowerShell 使用 `-NoAutoUpgrade`）切回固定镜像。
- **客户端版本回退**：若目标旧 Host 仅返回 v1 setup 或需临时回退上一版本客户端，保留原有凭据文件，改回上一版本 `client.pyz`（或配套旧版客户端）及原启动命令并重启 Agent。

### 发布与运维侧渠道回滚

出现登录、权限、派单或租约异常时立即停止推广，恢复原 Web 接入说明与上一组五份公开制品，切回原命令与有效设备授权。对照 Host 核实未决任务，保持原 `submission_id`、`lease_epoch` 和 `job_id` 语义，避免重复提交。客户端渠道回滚不涉及数据库变更，也不移动已发布 Git 标签。

### 停用与卸载

客户端不提供自动卸载或第三方配置改写工具，按以下步骤清理即可：

1. **撤销令牌**：在站点 `<Host>/account` 撤销不再使用的角色令牌。
2. **停止 Verifier（如已安装）**：使用安装完成时打印的 Compose 命令执行停止（也可从对应 `draft_verifier.token` 同目录的 `participant.json` 中读取 `project` 和 `compose_files`）：
   ```sh
   docker compose -p <project> -f <participant.yml> -f <participant.override.yml> down
   ```
   若启用了自动升级，请一并带上 `-f <participant.auto-upgrade.yml>`。若 `participant.json` 中 `"secret_mode"` 为 `"volume"`（Mode B），外部命名卷不会随 `down` 自动删除，如需彻底清除可执行：
   ```sh
   docker volume rm <project>_pm_draft_pat
   ```
3. **移除 Agent 配置**：在对应 Agent 的 MCP 配置中手动删除 `proofmesh` / `proofmesh-planner`（或 `-dev`）条目并重启 Agent。
4. **删除本地文件**：按需删除安装目录（POSIX：`~/.local/share/ProofMesh/v3` 或 `v3-dev`；Windows：`%LOCALAPPDATA%\ProofMesh\v3` 或 `v3-dev`）及对应凭据目录（`~/.config/proofmesh/<host-hex>` 或显式 `--token-out` 文件）。
