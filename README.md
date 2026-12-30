# ProofMesh Client

通过 MCP 让本机 Agent 参与 Lean 证明，或通过 Docker 运行统一验证节点。客户端需要 Python 3.11+，仅依赖标准库。请始终使用团队提供的可信 HTTPS 地址。

当前包版本为 **4.2.1**（以 [pyproject.toml](pyproject.toml)、`proofmesh_client.__version__` 及 `client.pyz --version` 为准），通信契约版本为 `1`。命令与路径中的 `v3`、`v3-dist`、`/client/v3`、`ProofMesh/v3`（以及 DEV 渠道的 `v3-dev-dist`、`ProofMesh/v3-dev`）均为保留的分发渠道和目录名，**不代表包版本**。

4.x 客户端要求目标 Host 在 GitHub 设备授权轮询中直接签发按角色隔离的个人令牌（`pmt_...`），不再支持旧版 v1 设备激活。版本支持矩阵、旧版迁移与回滚见[兼容、迁移与回滚说明](docs/COMPATIBILITY.md)。

## 快速接入

需要 Python 3.11+；选择 Docker 接入 Verifier 时还需已启动的 Docker 和 Docker Compose v2（**≥ 2.17**）。

主站成员可直接使用 `v3-dist` 独立分发渠道：

```sh
curl -fsSL https://raw.githubusercontent.com/ProofMesh-org/proofmesh-client/v3-dist/install.sh | sh
```

```powershell
irm https://raw.githubusercontent.com/ProofMesh-org/proofmesh-client/v3-dist/install.ps1 | iex
```

其他团队站点在 macOS、Linux 或 WSL 中运行 `curl -fsSL "$PROOFMESH_URL/install.sh" | sh`，在 Windows PowerShell 中运行 `irm "$env:PROOFMESH_URL/install.ps1" | iex`（团队 Host 会自动填写对应站点地址）。

无参数运行时会打开交互菜单（输入编号，空格分隔可多选；输入 `all` 全选，直接回车退出）：

- **1 Prover**　领取证明节点，用 Lean 编写并提交证明。任何级别模型可参与
- **2 Researcher**　参与开放课题的探索，研究思路、寻找反例或提出拆解方案。高级模型可额外勾选
- **3 Planner**　创建课题、拆分证明任务，审阅并整合成员的成果。需管理员授予 Planner 权限
- **4 Verifier**　用 Docker 运行统一验证节点（默认接草稿，管理员授权后可接正式 L1），需 Docker Compose v2（≥ 2.17）

也可以直接传参跳过菜单（在 Shell 中，角色名须放在 `--reauthorize`、`--proxy`、`--auto-upgrade` 等选项之前）：

```sh
# macOS / Linux / WSL
curl -fsSL https://raw.githubusercontent.com/ProofMesh-org/proofmesh-client/v3-dist/install.sh | sh -s -- prover researcher
curl -fsSL "$PROOFMESH_URL/install.sh" | sh -s -- prover verifier
curl -fsSL "$PROOFMESH_URL/install.sh" | sh -s -- prover --reauthorize
```

```powershell
# Windows PowerShell（传参时使用 scriptblock 调用）
$installer = [scriptblock]::Create((irm https://raw.githubusercontent.com/ProofMesh-org/proofmesh-client/v3-dist/install.ps1))
& $installer prover researcher
& $installer -Reauthorize prover
```

- **角色与授权**：一次 GitHub 设备授权可同时申请多个角色；Host 按账号当前已获准的角色直接签发对应个人令牌（开放注册站点由 Host 侧在 GitHub 登录时处理成员注册，私有站点或 Planner 需管理员授权；4.x 安装器不再收集邀请码或代为调用旧版加入接口）。Researcher 与 Prover 共用同一份 `prover.token`。仅选择未获授权的角色时安装失败，可在站点 `<Host>/account` 核对权限后重跑补装。
- **重装与凭据复用**：重跑安装脚本时，客户端会先向同一 Host 校验本机已保存的设备凭据。若当前 Host 下仅有一个成员目录且所选角色凭据全部有效，则直接跳过 GitHub 授权；新增角色、多账号或凭据失效时会重新授权，且仅补发缺失或失效的角色凭据。更换账号或强制重签请追加 `--reauthorize`（PowerShell 使用 `-Reauthorize`）。网络故障不会覆盖已有凭据。
- **网络与代理**：登录与运行时支持 `--proxy auto|direct|system|http://host:port` 或环境变量 `PROOFMESH_PROXY`。默认 `auto` 会在代理不可达时尝试直连。安装脚本下载失败时也会尝试直连。
  - HTTPS Host 仍受支持。客户端和 Windows 下载器无法加密到代理的连接，遇到 `https://` 代理会在连接前停止，`auto` 也不会回退。请按网络策略使用 `--proxy direct`（Windows 下载器可设 `PROOFMESH_PROXY=direct`）或可信的 HTTP 代理端口。客户端不支持 SOCKS 代理。

## 凭据路径与权限

- **客户端程序（zipapp）**：安装脚本将 `client.pyz` 下载到临时文件并校验 `client.pyz.sha256`，鉴权通过后再原子发布到：
  - 正式渠道（`v3-dist` / `/client/v3`）：POSIX 为 `~/.local/share/ProofMesh/v3/client.pyz`，Windows 为 `%LOCALAPPDATA%\ProofMesh\v3\client.pyz`。
  - DEV 渠道（`v3-dev-dist`）：POSIX 为 `~/.local/share/ProofMesh/v3-dev/client.pyz`，Windows 为 `%LOCALAPPDATA%\ProofMesh\v3-dev\client.pyz`。
- **设备凭据路径**：
  - 安装脚本（`--install`）或多角色 `login` 按 Host URL 与成员 ID 的 UTF-8 十六进制编码隔离存储：`~/.config/proofmesh/<host-hex>/<member-hex>/<role>.token`（Windows 位于 `%USERPROFILE%\.config\proofmesh\...`）。`<role>` 为 `prover`、`planner` 或 `draft_verifier`（Researcher 复用 `prover.token`，获授可信 L1 后仍沿用原 `draft_verifier.token`）。
  - 显式单角色 `login` 未传 `--token-out` 时默认写入 `~/.config/proofmesh/token`；传入 `--token-out PATH` 时写入指定路径，且不会覆盖已存在文件。
- **权限与安全校验**：
  - POSIX：客户端以 `0700` 创建父目录，通过临时文件以 `0600` 原子写入凭据并 `fsync`；读取 `--token-file` 时拒绝组或全局可读的文件（须执行 `chmod 600 <path>`）。
  - Windows：凭据保存在当前用户私有配置目录（`%USERPROFILE%\.config\proofmesh`）；客户端不会通过代码检查 Windows ACL，如使用自定义 `--token-out` 路径，请自行确认目录 ACL 仅允许当前用户访问。
  - 全平台：Host 目录、成员目录和凭据文件均拒绝符号链接。安装时仅在 GitHub 网页输入一次性授权码，切勿在聊天、日志或命令行中粘贴令牌内容；随时可在站点 `<Host>/account` 按角色撤销。

## 连接 Agent

安装末尾会打印本机完整启动命令和一段可复制的配置提示，任选其一即可。手动配置时，MCP 服务名为 `proofmesh`（Planner 为 `proofmesh-planner`，DEV 渠道附加 `-dev` 后缀），类型为 `stdio`。尖括号表示替换为本机绝对路径：

```json
{
  "command": "<Python 解释器绝对路径>",
  "args": ["-I", "<client.pyz 绝对路径>", "mcp", "--url", "https://host.example/mcp", "--token-file", "<私有凭据文件绝对路径>"]
}
```

也可把终端中「复制开始」与「复制结束」之间的文字直接发给本机 Agent，确认其能执行 `initialize` 和 `tools/list`。客户端不会扫描或改写其他软件的配置。

原生 Streamable HTTP 客户端可直连 `https://host.example/mcp`，通过客户端自身的凭据管理注入 `Authorization: Bearer` 请求头，并需支持发送 `Accept-Encoding: gzip` 与解压响应；直连不具备本地代理的预算控制和退出释放保护。

## 独立验证节点

在已启用独立验证服务（`/v1/enroll`，兼容回退 `/v1/draft/enroll`）的 HTTPS 站点，启动 Docker（含 Compose v2 ≥ 2.17），运行一键安装命令选择 `4`（或传入 `verifier`，也可同时选择其他角色）。安装器复用或申请 `draft_verifier` 令牌，拉取预编译 Lean + Mathlib 镜像（首次约数 GB），等待容器健康检查与 `/v1/enroll`（或 `/v1/draft/enroll`）就绪确认。

- **正式渠道新装默认启用 Watchtower 自动升级**。Watchtower 挂载 `/var/run/docker.sock`，具备等同宿主机 root 级别的 Docker 管理权限。它每小时检查当前 Compose 项目的 Verifier，跟踪浮动标签 `participant-v3`，升级时最长等待 780 秒排空。
  - **需要固定版本时**，每次运行安装脚本都传入 `verifier --no-auto-upgrade`（PowerShell 用 `-NoAutoUpgrade verifier`）。安装器使用 [`compose.yml`](proofmesh_client/installers/compose.yml) 锁定的镜像，后续重跑脚本手动升级。
  - **正式渠道交互安装或重装**时，未指定开关会显示 `[Y/n]`。回车或读到 EOF 都会启用自动升级，即使上次选择了固定版本。输入 `n` 或 `no` 可关闭。
  - **正式渠道非交互安装**时，未指定开关则新装启用，重装沿用原选择。安装器检查凭据目录中的文件。有 `participant.auto-upgrade.yml` 表示开启，仅有 `participant.json` 而无该文件表示关闭，两者都没有则按新装处理。
  - 显式开启用 `verifier --auto-upgrade`（PowerShell 用 `-AutoUpgrade verifier`）。显式开关会跳过询问。DEV 渠道仅支持固定镜像，拒绝开启自动升级。
- **凭据传递与事务回滚**：
  - 安装器在 `draft_verifier.token` 同目录生成 `participant.yml`、`participant.override.yml`、可选 `participant.auto-upgrade.yml` 与不含密钥的 `participant.json` 元数据。
  - 凭据不再通过明文环境变量传入容器，而是通过 `PM_VERIFY_WORKER_TOKEN_FILE=/run/secrets/draft_pat` 挂载：优先以只读文件 secret 直接绑定（Mode A），不可读时自动改用外部命名卷 `<project>_pm_draft_pat`（Mode B，卷内权限 `0400`）。
  - 更新或重建失败时，安装器会尝试恢复旧配置和旧凭据卷。若原先使用浮动标签 `participant-v3`，安装器会在拉取前核实旧容器状态与镜像 ID，查询失败即中止。浮动标签回滚只重启原先运行的 Verifier，等待就绪后再核对旧镜像 ID。详见[回滚说明](docs/COMPATIBILITY.md#成员侧与-verifier-回滚)。
- **日常维护与切换**：安装完成会打印当前项目的 `docker compose -p <project> -f ...` 的 `ps`、`logs -f`、`up -d --force-recreate` 和 `down` 命令。
- **草稿与可信 L1**：默认仅接草稿；容器运行内置 `pm-worker --service` 长轮询协议，管理员对现有令牌授予可信权限且节点通过自检后即可自动接正式 L1，取消授权后自动退回草稿，无需重装或更换令牌（共用同一令牌的实例会一起切换）。专用重档位或无 Docker 环境请按 [ProofMesh-Verifier](https://github.com/ProofMesh-org/ProofMesh-Verifier) 独立配置。

## CLI

`python -I client.pyz` 与已安装的 `proofmesh-client` 共用四条子命令：

```sh
python -I client.pyz --version
python -I client.pyz login --url "$PROOFMESH_URL" --role prover --token-out "$HOME/.config/proofmesh/token"
python -I client.pyz doctor --url "$PROOFMESH_URL" --token-file "$HOME/.config/proofmesh/token"
python -I client.pyz api /api/tasks --url "$PROOFMESH_URL" --token-file "$HOME/.config/proofmesh/token"
python -I client.pyz api /api/v4/projects --url "$PROOFMESH_URL" --token-file "$HOME/.config/proofmesh/token"
python -I client.pyz mcp --url "$PROOFMESH_URL/mcp" --token-file "$HOME/.config/proofmesh/token" --max-minutes 60 --auto-release
```

- `login`：通过 `--role prover|planner|draft_verifier` 执行单/多角色登录，或通过 `--install ...` 执行完整安装流程（不支持 `--role trusted_verifier` 或已退役的 `--direct`）。
- `doctor`：未传 `--url` 时仅检查 Python 3.11+；传入 `--url` 时执行 DNS 与代理/直连双路诊断，并校验 `/api/health`、`/api/runtime`（验证节点凭据还会校验 `/v1/enroll` / `/v1/draft/enroll` 的隔离与 L1 就绪状态）。
- `api`：默认 `GET`，传入 `--data JSON` 时 `POST`；路径须以单个 `/` 开头。
- `mcp`：也可直接运行 `proofmesh-mcp-stdio`。`--url` 接受站点根地址或完整 `/mcp` 路径；通过 `--token-file`、`--token-env`（默认 `PROOFMESH_TOKEN`）或 `--token` 提供凭据；`--proxy` 或 `PROOFMESH_PROXY` 控制代理；`--max-calls` / `--max-minutes`（或 `PROOFMESH_MAX_CALLS` / `PROOFMESH_MAX_MINUTES`）限制本地预算并放行已验证提交与必要交接；`--auto-release`（或 `PROOFMESH_AUTO_RELEASE=1`）在退出时尝试保存并释放持有的节点租约（待确认提交除外）。

`mcp` 配好凭据并选定网络路径后，每隔 60–90 秒检查一次连接。最近 60 秒内已有成功请求时跳过本轮，否则向同一 Host 发送带 `id` 的 MCP `ping`。支持此协议的 Host 只刷新内存中的在线状态。保活不续租、不占用工具调用预算，也不会向 Agent 输出响应。遇到限流或网络故障时退避，认证被拒或标准输入关闭时停止。

## 连接失败排查

开启 `--auto-release` 后，正式证明或拆解的响应若在传输中断开，代理会在退出前用原提交键调用一次只读的 `get_verification_job`，不会自动重发写请求。作业仍在排队、运行、暂时查不到（`not_found`）、缺少提交键或查询失败时，代理会跳过该代租约的自动释放。

代理只在当前进程中跟踪租约。需要在重启后核实时，请保留原来的 `node_id`、`lease_epoch`、`submission_id` 和可选的 `agent_id`，连同 `operation` 查询，不要同时传 `job_id`。正式证明用 `submit_proof`，拆解按模式用 `submit_skeleton` 或 `submit_refinement`。

- **`429 compression required`**：等待不会改变压缩协商能力。2.14.0 等旧客户端请先升级到 4.x；4.x 客户端已自动发送 `Accept-Encoding: gzip` 并解压，仍报错请检查中间代理是否剥离了该请求头。普通查询限流才会遵循 `Retry-After`；详细退避规则与只读重试白名单见[研究项目指引](docs/RESEARCH_PROJECTS.md#3-gzip-压缩与-http-429-行为)。
- **`401` 未授权**：可能表示凭据未送达、已撤销或对应旧版已移除授权。请核对站点 URL、凭据文件路径或环境变量名，使用 `doctor --url "$PROOFMESH_URL" --token-file ...` 检查，必要时重跑安装器并加 `--reauthorize`（或 `-Reauthorize`）。能正常连接的成员无需统一重装。
- **结构化错误与代理诊断**：集成方应按 `data.error` 识别 `compression_required`、`unauthorized`、`forbidden`、`not_found`、`rate_limited`、`server_error`；网络或代理异常时运行 `doctor --url "$PROOFMESH_URL"` 定位，或加 `--proxy direct` 绕过失效代理。
- **旧版迁移与 Host 侧排查**：2.x / 3.0 升级、回滚与卸载见[兼容、迁移与回滚说明](docs/COMPATIBILITY.md)；Host 侧 v4 凭据迁移与网关排查见 [ProofMesh 成员接入与 v4 升级](https://github.com/ProofMesh-org/ProofMesh/blob/dev/docs/MEMBER_ONBOARDING.md)。

## 文档导航

- 兼容性矩阵、2.x / 3.0 迁移、DEV 渠道、升级回滚与卸载：[兼容、迁移与回滚说明](docs/COMPATIBILITY.md)
- 研究项目（含 `#725`）接入、预算与 gzip / 429 规则：[研究项目指引](docs/RESEARCH_PROJECTS.md)
- 本地构建、测试与 CI 验证：[贡献指南](CONTRIBUTING.md)
- 契约夹具与清单说明：[契约夹具说明](contract/README.md)
