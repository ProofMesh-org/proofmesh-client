# 兼容与回滚

## 版本窗口

| Client | Host 契约 | 说明 |
|---|---|---|
| 2.15.x | 1 | 首个独立客户端版本；远程 MCP 与 REST 按 `docs/INTERFACE_CONTRACT.md` 消费 |
| 后续 2.x | 1 | 契约 1 内保持旧命令、profile、安装路径兼容 |

Client 的 `CONTRACT_VERSION` 与 `client-bundle.json` 的 `contract.min/max` 一起发布。
Host 未提供 bundle manifest 时，Client 不自动升级，但远程 MCP 仍按契约 1 工作。

## 必须保持的兼容面

- `client.pyz install|register|run|mcp` 四个动作及其参数；
- profile 目录哈希输入 `[host, member, role]`、`profile.json` 字段、keyring slot 命名、DPAPI 载荷；
- systemd unit 与 Windows 计划任务名称；
- `/install.sh`、`/install.ps1`、`/client.pyz`、`/client.pyz.sha256` 四个旧路径；
- `lease_epoch`、`submission_id`、`job_id` 语义；
- MCP 工具名与 `tools/list` 的 role 裁剪。

## 升级

1. 运行中的服务继续使用旧 `client.pyz` 文件句柄；新安装会在 profile 目录原子替换。
2. 新进程从 Host 重新认领，不序列化旧进程的 `LeaseTracker`。
3. 旧租约由 Host 按 TTL 回收；退出时 `--auto-release` 仍会尝试交还当前租约。
4. 有待确认提交时退出，代理不自动 release；重试使用同一 `submission_id` 保证幂等。

## 回滚

Host 保留 `current` / `previous` 两组制品，切换只改指针，不重启 Host、不回退数据库。
Client 回滚：

- 重新运行上一版本的 `install.sh`/`install.ps1`，或
- 用上一组 `/client.pyz` 替换 profile 中的文件并重启服务。

## 已知边界

- 裸 `proofmesh` 命令仍由 Engine 提供；Client 提供 `proofmesh-client` 与 `proofmesh-mcp-stdio`。
- `--db` 本地模式要求同一 Python 环境安装 Engine；Client 不会创建本地黑板。
- Verifier Worker 由 Engine 发行；Client 向导可登记 profile，运行委派已安装 Engine。
- MCP 条目仍写入 Python 与 profile 的绝对路径（#227）；移动解释器或 profile 需要重新安装。
