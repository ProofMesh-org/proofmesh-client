# 容器化 Verifier（Compose，下载即用）

这个目录只有三个文件，没有受管状态：`compose.yml`（手写、可审阅）、 `.env.example`
（参数与令牌）、本说明。客户端**不再**生成、拉起、更新或回滚 Compose 项目——它只负责
`worker enroll` 生成设备令牌。容器本身归运维：`docker compose up -d` 就完成部署。

## 三步部署

```sh
# 1) 生成设备令牌（客户端只做这一步）
proofmesh-client worker enroll \
  --host "$PROOFMESH_URL" --name proofmesh-verifier \
  --role draft_verifier --token-out token.txt

# 2) 准备 .env（令牌只有这一份，权限 0600）
cd deploy/verifier
cp .env.example .env && chmod 600 .env
$EDITOR .env
#   PROOFMESH_TOKEN=<token.txt 的内容>
#   PROOFMESH_URL=https://your-host
#   PROOFMESH_WORKER_ID=proofmesh-verifier   ← 必须与上面 --name 完全一致

# 3) 起容器
docker compose up -d
docker compose ps          # STATUS 里出现 (healthy) 即就绪
```

`PROOFMESH_WORKER_ID` 必须与 `worker enroll --name` 一致（两边默认都是
`proofmesh-verifier`），否则 healthcheck 找不到自己的 worker 记录，容器会一直
`unhealthy`。换名字时两处一起改。

令牌不要写进 `compose.yml`、不要写进 `command`、不要提交进仓库：它只经 `.env`
进入容器环境（`env_file`），因此也不会出现在 `docker ps` 或渲染后的 `command` 里。

## 角色两档

`PROOFMESH_WORKER_FLAGS` 决定这台 Worker 领什么活（原样作为一个 argv 元素）：

| 档位 | 值 | 含义 |
|---|---|---|
| `draft_verifier` | `--only-own`（默认） | 只接自己提交的任务，不领团队任务 |
| `trusted_verifier` | `--admission` | 先证明运行环境（工具链、Lake 清单、编译探针）再领团队任务与证书；`heavy` 档常用 |

```sh
PROOFMESH_IMAGE_TIER=heavy
PROOFMESH_WORKER_FLAGS=--admission
```

一个变量只放一个参数：它被原样当成单个 argv 元素，写 `--admission --only-own`
会被 Worker 当成一个非法的选项名。需要更多参数时直接改 `compose.yml` 的 `command` 列表。

## 健康判定

两路证据，任选：

```sh
docker compose ps                                  # (healthy) / (unhealthy) / (health: starting)
curl -s -H "Authorization: Bearer $PROOFMESH_TOKEN" "$PROOFMESH_URL/api/verifiers" \
  | python3 -m json.tool                            # 看 workers[] 里的 status 与 capability_health
```

`/api/verifiers` 的 `workers[]` 里应当出现 `worker_id == PROOFMESH_WORKER_ID` 且
`status == "ONLINE"`；`capability_health.L1_MATHLIB.ok` 为 `true` 表示 Mathlib 自检通过
（`heavy` 档再看 `L2` / `CERTIFICATE`）。

Healthcheck 用的是镜像自带的 `python3`（仅标准库）：带 Bearer token 请求
`{PROOFMESH_URL}/api/verifiers`，5 秒超时，命中 `worker_id` + `ONLINE` 才 exit 0。
所以它依赖两件事：

- 容器能访问 `PROOFMESH_URL`（Host 从容器网络可达；反代/防火墙别只放行宿主机 IP）；
- Host 的 `/api/verifiers` 仍然返回 `workers[]` 里带 `worker_id` 与 `status` 的形状。

`start_period: 300s` 是留给镜像首次启动做 Mathlib 自检的：这段时间内的失败不计入
`retries`。Host 不可达或 401 时 healthcheck 立刻 exit 1，不会打印 token。

> 备注：等镜像自带 readiness（例如 `/healthz` 或 worker 侧状态文件）后，可以把这段
> 内联 `python3 -c` 换回镜像自带的探测，healthcheck 就不再依赖 Host 可达与响应形状。

## 从旧版客户端的 Docker 部署升级

旧客户端（`--verifier-mode docker`）会在自己的受管目录里生成 Compose 项目并维护令牌，
这个能力已经删除。升级是**手动的、不做自动迁移**：

```sh
# 1) 停掉旧受管项目（目录形如 $XDG_CONFIG_HOME/proofmesh/verifier/<名字>/）
cd "$XDG_CONFIG_HOME/proofmesh/verifier/<名字>" && docker compose down

# 2) 删掉旧 identity 卷：容器把它当本地身份，复用会和新令牌对不上
docker volume ls | grep proofmesh
docker volume rm <上一步列出的卷名>

# 3) 清掉旧账本行（`worker status` 里 status 会显示 legacy）
proofmesh-client worker remove --name <名字>
rm -rf "$XDG_CONFIG_HOME/proofmesh/verifier/<名字>"

# 4) 按本目录重新部署（令牌可以复用旧的，也可以重新 worker enroll）
```

`worker update` 对这类旧行会直接拒绝并指回本目录，不会去动你的容器。

## 镜像 digest 审计（建议但非强制）

默认 `image:` 用的是稳定别名 `participant-v1`，它指向某个不可变 index digest。想把
本次运行固定到具体摘要：

```sh
docker image inspect ghcr.io/proofmesh-org/proofmesh-verifier:participant-v1 \
  --format '{{index .RepoDigests 0}}'
# 然后把 .env 的 PROOFMESH_VERIFIER_IMAGE 写成 name@sha256:<digest>，再 up -d
```

镜像仍由 Engine 仓构建与发布；`.env` 里的 `PROOFMESH_VERIFIER_IMAGE` 也可以直接写
`verifier-image-v1-<版本>` 这种带版本 tag。镜像侧的契约见
[`../../docs/WORKER_IMAGES.md`](../../docs/WORKER_IMAGES.md)。

## 这份 compose 刻意不做的事

- **不带 `volumes`**：镜像里已经烘进 `worker.pyz`，容器不需要宿主目录；令牌只走环境变量。
- **不挂 docker socket**、`cap_drop: ALL`、`no-new-privileges:true`：Worker 不需要额外特权。
- **不管宿主服务和端口**：没有 systemd 单元，没有暴露端口，`restart: unless-stopped` 就够了。
- **不自动升级**：镜像不会自己滚动；要换版本就改 `.env` 再 `docker compose up -d`。
