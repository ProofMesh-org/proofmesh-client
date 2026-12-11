# Verifier 镜像协作说明

> **状态（2026-12-12）**：Engine 的 A1/A2（容器即沙箱）已在 `dev` 落地：Worker 直接运行在
> `basic` / `heavy` 验证镜像内，启动参数改为 `--tier`，不再注入 `--l1-image` /
> `--l2-image`。镜像由 Engine 仓构建和发布，部署方按镜像 digest 选择运行环境；Client 按
> `worker-bundle.json` 提供的 `argv` 管理独立的 `worker.pyz` 制品。
>
> **容器部署已移出客户端**：安装器不再生成或拉起 Compose 项目，也不再解析
> `runtime.images`。容器化 Verifier 现在是仓库里的静态资产
> [`deploy/verifier/compose.yml`](../deploy/verifier/compose.yml)：`worker enroll` 生成
> token 写进只读的 `.env`，`docker compose up -d` 拉起容器，健康状态由 Compose
> healthcheck 查询 Host 的 `/api/verifiers` 判定。直接部署
> （`--verifier-mode direct`）仍走本机 `worker.pyz` + systemd/计划任务，由
> `worker install / update / remove / status` 管理。

## 分工

| 谁 | 负责 |
|---|---|
| Engine 镜像负责人 | 构建和推送 `basic` / `heavy` 多架构镜像，发布 digest、`runtime.json` 和 `admission-policy.json` |
| Engine Worker 发布方 | 用 `runtime.json` 生成 `worker.pyz`、`worker-bundle.json` 和 SHA-256 摘要 |
| Verifier 运维 | 按 digest 部署镜像，核对档位、工具链和准入探针 |
| Client | 下载 `worker.pyz`、校验制品、写私有 token、注册独立服务；不构建镜像，也不生成 Compose 项目 |

## 镜像负责人需要交付

1. **对应档位的镜像 digest**，形如 `ghcr.io/org/proofmesh-verifier@sha256:<digest>`。
2. **`runtime.json`** 供 Worker 打包使用。`tier` 为 `basic` 或 `heavy`。`images` 中的
   `l1`、`l2`、`modules` 记录镜像引用，实际字段取决于本次发布的制品。

   ```json
   {
     "backend": "lean",
     "baseline_id": "<baseline id>",
     "images": {"l1": "ghcr.io/org/proofmesh-verifier@sha256:<digest>"},
     "lean_toolchain": "leanprover/lean4:v4.36.0",
     "tier": "basic"
   }
   ```

3. **`admission-policy.json`** 记录 Lean 项目版本、工具链、Lake 清单摘要、编译探针
   和准入有效期。镜像 digest 记录在 `runtime.json` 中。

   ```json
   {
     "baseline": {
       "project_revision": "<40 位 commit>",
       "lean_toolchain": "leanprover/lean4:v4.36.0",
       "lake_manifest_sha256": "<lake-manifest.json 的 SHA-256>"
     },
     "probes": {"project": ["Mathlib", "Your.Module"]},
     "session_seconds": 3600
   }
   ```

   Worker 如需读取这份本地策略，使用 `--policy <path>` 或环境变量
   `PROOFMESH_WORKER_BASELINE_POLICY`。

## Worker bundle 需要长什么样

在 Engine 仓根目录执行实际打包命令，将本次发布的 `runtime.json` 传给生成器。

```sh
python scripts/build_worker.py --out dist/worker --runtime-json dist/image/runtime.json
```

生成的 `worker-bundle.json` 使用 `schema: 1`。`files.worker.pyz` 记录 SHA-256
和大小，Client 安装时会校验这两项。生成器把 `tier` 转成 `argv` 中的 `--tier`，
把 `images` 保存在 `runtime.images`。发布时使用生成器写出的完整 `argv`。

Client 只做占位符替换，不解析 `runtime.images`。

占位符有 `{python}`、`{artifact}`、`{host}`、`{token_file}`，以及只在直接部署
（`--verifier-mode direct`）时提供的 `{project_dir}`：客户端的 Lean 项目绝对路径。
Client 同时把它写成 systemd user unit 的 `WorkingDirectory=`；没有 systemd 的用户服务
（Windows / 手动启动）则以组件账本 `components.json` 里的 `project_dir` 为启动目录。
manifest 只有在 Worker 需要显式接收该目录时才写 `{project_dir}`。

## 容器部署契约

容器部署消费的是**已发布的参与者镜像** `ghcr.io/proofmesh-org/proofmesh-verifier`
（核对日期 2026-12-11，GHCR 实测 + Engine 仓）：

| 事实 | 证据 |
|---|---|
| 镜像仓库固定为 `ghcr.io/proofmesh-org/proofmesh-verifier`，**没有 `latest`** | `.github/workflows/participant-image.yml:10`（PR #474） |
| tag：版本化 `verifier-image-v1-*`（由 tag 触发构建）与稳定别名 `participant-v1`，两者指向同一 index digest；平台 `linux/amd64` + `linux/arm64` | 同上 `:4`、`:101`（`imagetools create -t "$IMAGE:$GITHUB_REF_NAME" -t "$IMAGE:participant-v1"`）、`:112`（匿名校验两架构） |
| Worker **烘进镜像**，不需要挂载 | `deploy/Dockerfile.verifier:34`（`COPY --from=worker_bundle worker.pyz /opt/proofmesh/worker.pyz`）、`:35`（`chmod 0444`） |
| 镜像自带入口，Client 只给参数 | `deploy/Dockerfile.verifier:36`（`ENTRYPOINT ["python3", "-I", "/opt/proofmesh/worker.pyz"]`），`Cmd` 为空 |
| 镜像装了 `python3`（`dev` 上的 Dockerfile 还没装） | `deploy/Dockerfile.verifier:16` |
| 运行身份 `USER verifier`（uid 1000）、`WORKDIR /project`、Lean 在 `PATH`、`PROOFMESH_LEAN_PROJECT=/project` | `deploy/Dockerfile.verifier:28-37` |
| label `org.proofmesh.verifier.profile=basic`，说明该 tag 是 basic 档 | `deploy/Dockerfile.verifier:15` |
| 该 tag 由 `participant-image.yml` 构建 `target: participant` 产出（PR #474，尚未合入 `dev`） | `.github/workflows/participant-image.yml:68`、`:54` |
| `runtime.images` 是 `{l1, l2, modules}` 的 digest 引用，档位另由 `runtime.tier` 表达；参与者 tag 不在这里 | `scripts/image_manifest.py:145-151`；引用格式 `name@sha256:<64hex>`（`:10`） |
| manifest 的 `argv` 由 `runtime_argv()` 生成，只注入 `--tier`，镜像 digest 不进 argv | `scripts/build_worker.py:28-30`、`:120-140` |
| Client 的职责是“读清单，用其中的 `argv` 启动 Worker” | `docs/IMAGE_RELEASE.md:143-146` |
| Worker 在容器里必须带 `--sandbox-external`，否则拒绝启动 | `proofmesh/worker.py:162`（`require_l1_sandbox=not sandbox_external`）、`proofmesh/verifier.py:837-838` |

> 旧 `dev` 分支的 `deploy/Dockerfile.verifier` 既没有 `python3` 也没有 `ENTRYPOINT`，
> 也没有烘 `worker.pyz`。参与者镜像的这部分由 PR #474 补齐；容器部署按
> **已发布镜像**实现，不按 `dev` 的旧形态实现。

## 部署方怎么用这份镜像

容器部署不再由客户端生成：下载仓库的 [`deploy/verifier/`](../deploy/verifier/)，
填好 `.env` 后 `docker compose up -d`。

1. **镜像引用**：`compose.yml` 的 `image:` 默认
   `ghcr.io/proofmesh-org/proofmesh-verifier:participant-v1`；需要换版本或固定摘要时用
   `PROOFMESH_VERIFIER_IMAGE` 覆盖（`verifier-image-v1-<版本>` 或
   `name@sha256:<digest>`）。
2. **不挂载 worker.pyz**：镜像已有入口，`command` 只给 Worker 参数——
   `--url`、`--tier`、`--sandbox-external`、`--worker-id` 以及准入/范围开关。
3. **凭据**：token 只走 `.env` 的 `PROOFMESH_TOKEN`（`env_file: [.env]`，文件 0600）。
   compose 不声明任何 `volumes`，所以 token 既不落盘到容器可读的挂载点，也不出现在
   `docker compose config` 的 `command` 里。
4. **健康判定**：Compose healthcheck 用镜像自带的 `python3`（仅标准库）带 Bearer token
   请求 `{url}/api/verifiers`；`workers` 中存在 `worker_id == PROOFMESH_WORKER_ID` 且
   `status == "ONLINE"` 才 exit 0。`start_period: 300s` 是留给 Mathlib 自检的时间。
5. **升级**：改 `.env` 里的镜像 tag/digest 后 `docker compose up -d`。`worker update`
   只管理直接部署的 `worker.pyz`，不再碰容器，也不解析 `runtime.images`。

兼容形态示例：

旧制品可能在 `argv` 中带有 `--l1-image <digest>` 或 `--l2-image <digest>`。当前 Worker
在过渡期内仍接受这两个弃用参数。旧 bundle 应配套使用其发布版 Worker。用当前 Worker
更新制品时，从对应版本的生成器重新生成清单。

## 镜像验收条件

- 核对部署使用的镜像 digest 和档位。按镜像发布要求以非 root 用户运行，项目目录
  只读，且无需挂载 Docker socket。
- Worker 对照策略校验 `lean-toolchain`、`lake-manifest.json` 的 SHA-256，
  并在自身环境编译策略中的探针。`heavy` 档还需验证 L2 与证书导出所用环境。
- 镜像 PR 中记录构建命令、项目 commit、Lake 清单摘要、镜像 digest 和探针结果。

## 协作约定

- 镜像改动提交至 Engine 仓，并关联 [ProofMesh #274](https://github.com/ProofMesh-org/ProofMesh/issues/274)。
- 部署引用不可变的 `@sha256` 摘要。镜像重建后，用新的 `runtime.json` 重新生成
  `worker-bundle.json`。`baseline` 或 `probes` 有变更时，重新生成对应策略。
- 镜像构建和交接产物见 [Engine 发布指南](https://github.com/ProofMesh-org/ProofMesh/blob/dev/docs/IMAGE_RELEASE.md)。
