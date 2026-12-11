# Verifier 镜像协作说明

Engine 的 A1/A2（容器即沙箱）已在 `dev` 落地。Worker 直接运行在 `basic` 或 `heavy`
验证镜像中。镜像由 Engine 仓构建和发布，部署方按镜像 digest 选择运行环境。Client
按 `worker-bundle.json` 提供的启动参数管理独立的 `worker.pyz` 制品。

## 分工

| 谁 | 负责 |
|---|---|
| Engine 镜像负责人 | 构建和推送 `basic` / `heavy` 多架构镜像，发布 digest、`runtime.json` 和 `admission-policy.json` |
| Engine Worker 发布方 | 用 `runtime.json` 生成 `worker.pyz`、`worker-bundle.json` 和 SHA-256 摘要 |
| Verifier 运维 | 按 digest 部署镜像，核对档位、工具链和准入探针 |
| Client | 下载 `worker.pyz`、校验制品、写私有 token、注册独立服务 |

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

Client 只做占位符替换；它不解析 `runtime.images`，也不需要为 `--tier` 改代码。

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
