# Participant 候选同步

`participant-smoke` 在 [CI](../.github/workflows/ci.yml) 中以两处完整的静态 SHA 检出 Engine 和独立 Verifier。Verifier 必须同时匹配该 Engine 的工作台清单和发布 BOM。源码和离线 zipapp 的 Compose 都要逐字节匹配 Engine，随后用候选 Worker、固定项目基线和真实 Host 做 E2E。`engine-smoke` 单独保留兼容版本。

1. 在 Engine 的 `release/v*` 分支确认最新的候选提交 E。下载该提交的 `participant-candidate-<E>` 构件，或按 [Engine 发布指南](https://github.com/ProofMesh-org/ProofMesh/blob/dev/docs/IMAGE_RELEASE.md) 离线生成。补丁只是一份提案，不代表已通过验收或已发布。
2. 在与摘要中 Client 基线匹配的干净分支检查补丁。运行 `git apply --check participant-candidate.patch` 和 `git apply participant-candidate.patch`。核对 `git diff` 只涉及上述两个静态引用和 `proofmesh_client/installers/compose.yml` 的必要变化。基线变化时重新生成。
3. 通过 Client PR 运行完整 CI，审核通过且提交进入 Client main 历史后，才将该提交回填 Engine 的正式 BOM。DEV 安装器另锁 Client dev，预发和正式 origin 沿用各自的构建参数。若模板结构变化，单独验证 DEV 包。
4. 候选失败时修复后重试，保留上一个已审核组合。未发布时可一起回退两个引用及模板。正式发布和回滚由 Engine 管理。
