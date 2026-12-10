# Verifier 镜像协作说明

镜像由 **Engine 仓的镜像负责人**构建、推送和登记 digest；Client 不构建 Docker 镜像，只消费
`worker-bundle.json` 里的 `runtime.images`，把 digest 作为 Worker 启动参数。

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

镜像 digest 不能只写在文档里，必须进入 `worker-bundle.json`：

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
