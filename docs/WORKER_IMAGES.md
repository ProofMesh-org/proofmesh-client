# Verifier 镜像协作说明

> **状态（2026-12-11）**：Engine 已落地 A1/A2（容器即沙箱）：Worker 直接运行在
> `basic` / `heavy` 验证镜像内，启动参数改为 `--tier`，不再注入 `--l1-image` /
> `--l2-image`。Client 的 Docker 模式不再是“看起来装好了”：安装器在受管目录里生成
> Compose 项目、拉起容器并验证运行状态（见下方[容器部署契约](#容器部署契约)）；直接
> 部署（`--verifier-mode direct`）仍走本机 `worker.pyz` + systemd/计划任务。
>
> `worker update` 现在管理 OCI 镜像引用：Docker 模式按发布清单的 `runtime.images`
> 重新部署（`up -d --pull always`）。

镜像由 **Engine 仓的镜像负责人**构建、推送和登记 digest；Client 不构建 Docker 镜像。

## 分工

| 谁 | 负责 |
|---|---|
| Engine 镜像负责人 | `deploy/Dockerfile.verifier`、L1/L2/heavy 镜像、多架构、`lake build`、推送、digest、baseline |
| Worker 发布（本仓/Engine） | `worker.pyz`、`worker-bundle.json`、把 digest 写进 `argv`/`runtime`、SHA-256 |
| Host/运维 | admission policy：`baseline` + `images` + `probes` |
| Client | 下载 `worker.pyz`、校验 SHA、写 token、注册独立服务；Docker 模式下解析 `runtime.images` 并生成/拉起 Compose 项目；不构建镜像 |

## 镜像负责人需要交付

1. **L1 镜像 digest**
   ```text
   ghcr.io/org/proofmesh-verifier@sha256:...
   ```
2. **baseline 三元组**
   - `project_revision`：Lean 项目的 40 位 commit；
   - `lean_toolchain`：例如 `leanprover/lean4:v4.36.0`；
   - `lake_manifest_sha256`：构建上下文 `lake-manifest.json` 的 SHA-256。
3. **runtime JSON**（供 Worker bundle 合并）
   ```json
   {
     "backend": "docker",
     "lean_toolchain": "leanprover/lean4:v4.36.0",
     "baseline_id": "...",
     "images": {
       "l1": "ghcr.io/org/proofmesh-verifier@sha256:...",
       "l2": "ghcr.io/org/proofmesh-verifier-l2@sha256:...",
       "modules": "ghcr.io/org/proofmesh-verifier@sha256:..."
     }
   }
   ```
4. **admission policy 示例**（与镜像一起评审）
   ```json
   {
     "baseline": {
       "project_revision": "<40hex>",
       "lean_toolchain": "leanprover/lean4:v4.36.0",
       "lake_manifest_sha256": "<sha256>"
     },
     "images": ["<l1 digest>"],
     "probes": {"project": ["Mathlib", "Your.Module"]},
     "session_seconds": 3600
   }
   ```

## Worker bundle 需要长什么样

**A1/A2 之前（兼容形态）**：镜像 digest 进入 `argv`。

**A1/A2 之后（目标形态）**：`runtime.images` 只保留为元数据，`argv` 使用 `--tier`：

```json
"argv": [
  "{python}", "-I", "{artifact}",
  "--url", "{host}",
  "--token-file", "{token_file}",
  "--backend", "lean",
  "--tier", "basic"
]
```

Client 只做占位符替换；直接部署不解析 `runtime.images`，也不需要为 `--tier` 改代码。
Docker 模式额外按档位解析镜像引用（见下节）。

占位符有 `{python}`、`{artifact}`、`{host}`、`{token_file}`，以及只在直接部署
（`--verifier-mode direct`）时提供的 `{project_dir}`：客户端的 Lean 项目绝对路径。
Client 同时把它写成 systemd user unit 的 `WorkingDirectory=`；没有 systemd 的用户服务
（Windows / 手动启动）则以组件账本 `components.json` 里的 `project_dir` 为启动目录。
manifest 只有在 Worker 需要显式接收该目录时才写 `{project_dir}`。

## 容器部署契约

Engine 侧的镜像契约（`dev`，核对日期 2026-12-11）：

| 事实 | 证据 |
|---|---|
| 最终阶段 `verifier` 就是 `basic`，**没有** `ENTRYPOINT`/`CMD` | `deploy/Dockerfile.verifier:55`（最后一条指令是 `FROM basic AS verifier`） |
| 镜像**不烘** `worker.pyz`；`COPY --chown=1000:1000 . .` 复制的是外部 Lake 项目 | `deploy/Dockerfile.verifier:34` |
| 镜像内用户 `verifier`（uid 1000）、`WORKDIR /project`、Lean 在 `PATH`、`PROOFMESH_LEAN_PROJECT=/project` | `deploy/Dockerfile.verifier:28-35` |
| 镜像里**没有** Python 解释器（只装 `ca-certificates curl git zstd build-essential`） | `deploy/Dockerfile.verifier:16` |
| 镜像 tag 形态 `ghcr.io/<owner>/<image_name>:lean4-<toolchain>-basic-<build_key>`（heavy 另有 `-heavy-<arch>-<key>`，合并后再发布） | `.github/workflows/images.yml:212`、`:314`；`image_name` 默认 `proofmesh-verifier`（`:56-59`） |
| `runtime.images` 是 `{l1, l2, modules}` 的 digest 引用，档位另由 `runtime.tier` 表达 | `scripts/image_manifest.py:145-151`；引用格式 `name@sha256:<64hex>`（`:10`） |
| manifest 的 `argv` 由 `runtime_argv()` 生成，只注入 `--tier`，镜像 digest 不进 argv | `scripts/build_worker.py:28-30`、`:120-140` |
| Client 的职责是“读清单，用其中的 `argv` 启动 Worker” | `docs/IMAGE_RELEASE.md:143-146` |
| Worker 在容器里必须带 `--sandbox-external`，否则拒绝启动 | `proofmesh/worker.py:162`（`require_l1_sandbox=not sandbox_external`）、`proofmesh/verifier.py:837-838` |

由此 Client 的 Docker 模式这样部署（实现见
`proofmesh_client/verifier_container.py`）：

1. **镜像引用**：`--verifier-image <ref>` 优先；否则取 `runtime.images` 里与档位对应的
   key（`basic` → `l1`，`heavy` → `l2`）；两者都没有就报错退出，**不猜 tag**。
2. **受管目录**：`<XDG_CONFIG_HOME>/proofmesh/verifier/<name>/`（0700），里面放
   `compose.yml`、`token`、`worker.pyz`（均 0600）。
3. **挂载 + 显式启动命令**：镜像没有入口，所以 `worker.pyz` 以只读 bind mount 进
   `/opt/proofmesh/worker.pyz`，`entrypoint: ["python3"]`，`command` 来自清单 `argv`
   占位符替换（`--url`、`--token-file /run/secrets/proofmesh_token`、`--tier`），并补
   `--sandbox-external`。
4. **凭据**：token 走 Compose `secrets`（只读、不进 `environment`，因此不会出现在
   `docker compose config` 与容器环境里）。
5. **拉起与验证**：`docker compose -f <path> up -d --pull always`，然后轮询
   `docker compose ps --format json` 直到 `running`，超时 120s；失败时 `down` 清掉本次
   创建的容器。容器日志不原样输出（可能含凭据），只给 `docker compose logs` 指引。

> **镜像侧缺口（需 Engine 跟进）**：`Dockerfile.verifier` 目前只装 Lean 工具链，
> 没有 Python 解释器，而 `worker.pyz` 是 Python zipapp。挂载 Worker 后
> `python3 -I /opt/proofmesh/worker.pyz` 会在这种镜像里以 127 退出。可行的镜像修法是在
> `basic` 阶段加 `python3`（和可选的入口），或由运维用 `--verifier-image` 指定自带
> Python 的镜像。Client 的部署验证会把这个失败如实报出来（容器没有保持运行）。

兼容形态示例：

```json
{
  "schema": 1,
  "worker_version": "0.1.0",
  "artifact": "worker.pyz",
  "argv": [
    "{python}", "-I", "{artifact}",
    "--url", "{host}",
    "--token-file", "{token_file}",
    "--backend", "lean",
    "--l1-sandbox", "docker",
    "--l1-image", "ghcr.io/org/proofmesh-verifier@sha256:...",
    "--admission", "shared"
  ],
  "runtime": {
    "backend": "docker",
    "lean_toolchain": "leanprover/lean4:v4.36.0",
    "images": {"l1": "ghcr.io/org/proofmesh-verifier@sha256:..."}
  }
}
```

Client 只校验 `worker.pyz` 的 SHA-256；镜像 digest 由 Worker/`verify_image_baseline` 和 Host
admission policy 校验。L2 再加 `--l2-image`，并与 Host 的 `image_profiles` 对齐。

## 镜像验收条件

Host 的 `verify_image_baseline` 会检查：

- `org.opencontainers.image.revision` 等于 baseline revision；
- `RepoDigests` 包含 policy 里的 digest；
- 容器内非 root（uid 1000）、项目目录只读、无 Docker socket；
- `lean-toolchain` 匹配；
- `lake-manifest.json` SHA-256 匹配；
- `lake env lean --short-version` 匹配。

镜像负责人应在 PR 里贴：构建命令、上下文 commit、`lake-manifest` SHA、digest、探针结果。

## 协作约定

- 镜像工作走 Engine 仓 PR，Client 仓不改 `deploy/Dockerfile.verifier`。
- 镜像 PR 在 #274 留链接；Worker bundle/Client 适配由本仓负责。
- 不使用 `latest`；production 只用 `@sha256` digest。
- 镜像重建后 digest 变化，必须同步更新 `worker-bundle.json` 和 Host policy。
