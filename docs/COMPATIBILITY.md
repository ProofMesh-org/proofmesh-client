# 兼容与回滚

## 版本窗口

| Client | Host | 说明 |
|---|---|---|
| 2.15.x | Engine `dev` / headless，契约 1 | 远程 MCP + REST；Host 通过 `--client-artifacts-dir` 或同域静态目录提供客户端制品 |
| 后续 2.x | 契约 1 | 保持旧命令、profile、安装路径兼容 |

Client 不感知 Host 的数据库实现（SQLite/PostgreSQL）和部署拓扑；只消费
`/api/health`、`/api/runtime`、MCP 与成员 REST。

## 必须保持的兼容面

- `client.pyz install|register|run|mcp` 四个动作及其参数；
- profile 目录哈希输入 `[host, member, role]`、`profile.json` 字段、keyring slot 命名、DPAPI 载荷；
- systemd unit 与 Windows 计划任务名称；
- `/install.sh`、`/install.ps1`、`/client.pyz`、`/client.pyz.sha256` 四个稳定路径；
- `lease_epoch`、`submission_id`、`job_id` 语义；
- MCP 工具名与 `tools/list` 的 role 裁剪。

Host 的 `--client-artifacts-dir` 与静态发布目录都按这四个文件名提供制品。Host
直接返回页面或制品时应保持 404/静态目录行为一致，客户端不依赖 Host 进程内打包。

## 升级

`client.pyz` 是自包含 zipapp，更新只替换文件：

1. `upgrade --url` 先读 `/api/runtime`，确认 Host 托管客户端制品；
2. 读 `/client.pyz.sha256`，与本地 `client.pyz` 的 SHA-256 比较；
3. 不同则下载 `/client.pyz`，校验摘要，检查 `__main__.py` 与路径穿越，原子替换；
4. 加 `--restart` 时重启对应 profile 的 systemd 用户服务；Windows 任务需重新登录/手动启动。

若 Host 同时提供 `client-bundle.json`，优先按语义版本比较，支持显式降级；
没有 manifest 时只做内容哈希更新，不猜测版本号。

运行中的服务继续使用旧 `client.pyz` 文件句柄；新进程从 Host 重新认领，不序列化
旧进程的 `LeaseTracker`。旧租约由 Host 按 TTL 回收；退出时 `--auto-release`
仍会尝试交还当前租约。有待确认提交时退出，代理不自动 release；重试使用同一
`submission_id` 保证幂等。

## 回滚

Host 侧保留 `current` / `previous` 两组静态制品，切换只改指针，不重启 Host、
不回退数据库。Client 回滚：

- 重新运行上一版本的 `install.sh`/`install.ps1`，或
- 把上一组 `/client.pyz` 放回 profile 目录并重启服务。

## 组件账本与同机 Worker

`components.json` 记录 client profile 与可选 Worker 的版本、路径、服务名和制品哈希，
不记录明文 token。Client 和 Worker 使用独立的 systemd 用户服务、独立 token 文件：

- Client：`proofmesh-<profile-hash>.service`
- Worker：`proofmesh-worker-<name>.service`

Host 控制面正在从 Python 逐步迁移到 Rust（#312），但 Client 只依赖稳定的 HTTP/MCP 契约，
不依赖 Host 实现语言，也不随 Host 迁移改协议。

Worker 是 Engine 发布的独立制品。`worker enroll` 复用 GitHub 设备授权生成 verifier token；
`proofmesh-client worker install` 只读取
`worker-bundle.json`、校验制品 SHA-256、写私有 token、注册服务；不把 Worker 代码
打进 `client.pyz`。Worker 更新先替换制品再重启服务；重启失败时命令返回非零并保留
`restart_required`，不会把旧进程继续运行报告成成功。

## Verifier 镜像协作

镜像由 Engine 仓的镜像负责人构建并发布 digest；Client 只消费 `worker-bundle.json` 的
`argv`，`runtime.images` 仅作为元数据，不解析、不构建镜像。交接字段、验收条件和示例见
[`docs/WORKER_IMAGES.md`](WORKER_IMAGES.md)。

## 已知边界

- Client 不提供 `--db` 本地模式，也不包含 Host、数据库、Verifier 或 Worker。
- 裸 `proofmesh`、`proofmesh-engine-stdio` 和 `verifier-worker` 由 Engine 提供；
  Client 提供 `proofmesh-client` 与 `proofmesh-mcp-stdio`。
- Verifier Worker 由 Engine 独立发行；Client 只提供可选的安装/更新/服务编排。
- MCP 条目仍写入 Python 与 profile 的绝对路径（#227）；移动解释器或 profile 需要重新安装。
- 静态 Caddy `file_server` 不会替换 `install.sh` 的 `__ORIGIN__`；安装脚本需由发布
  流程按 Host origin 预渲染，或由 Host 的 `--client-artifacts-dir` 提供。
