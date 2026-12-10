# Verifier 镜像协作说明

> **状态（2026-12-10）**：Engine 正在推进 A1/A2（容器即沙箱）：Worker 直接运行在
> `basic` / `heavy` 验证镜像内，启动参数将改为 `--tier`，不再注入 `--l1-image` /
> `--l2-image`。本文下方带镜像 digest 的 `argv` 是 **A1/A2 之前的兼容形态**；Client
> 的核心契约始终是“消费 `worker-bundle.json` 的 `argv`”，不硬编码镜像参数。
>
> 如果生产 Worker 改为容器/运维管理，Client 的 `worker.pyz` 安装路径将只保留为
> 本地/开发用途；`worker update` 是否管理 OCI 镜像要等部署模型拍板。

镜像由 **Engine 仓的镜像负责人**构建、推送和登记 digest；Client 不构建 Docker 镜像。

## 分工

| 谁 | 负责 |
|---|---|
| Engine 镜像负责人 | `deploy/Dockerfile.verifier`、L1/L2/heavy 镜像、多架构、`lake build`、推送、digest、baseline |
| Worker 发布（本仓/Engine） | `worker.pyz`、`worker-bundle.json`、把 digest 写进 `argv`/`runtime`、SHA-256 |
| Host/运维 | admission policy：`baseline` + `images` + `probes` |
| Client | 下载 `worker.pyz`、校验 SHA、写 token、注册独立服务；不解析/不重建镜像 |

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

Client 只做占位符替换；它不解析 `runtime.images`，也不需要为 `--tier` 改代码。

占位符有 `{python}`、`{artifact}`、`{host}`、`{token_file}`，以及只在直接部署
（`--verifier-mode direct`）时提供的 `{project_dir}`：客户端的 Lean 项目绝对路径。
Client 同时把它写成 systemd user unit 的 `WorkingDirectory=`；没有 systemd 的用户服务
（Windows / 手动启动）则以组件账本 `components.json` 里的 `project_dir` 为启动目录。
manifest 只有在 Worker 需要显式接收该目录时才写 `{project_dir}`。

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
