"""Select cleanup files and report Verifier rollback outcomes."""

from .verifier_config import _format_cmd


def _cleanup_files(cand_pairs, commit_started):
    """Use the whole Compose file set or fall back to project-only cleanup."""
    cleanup_files = []
    for cand, final in cand_pairs:
        if cand.exists():
            cleanup_files.append(cand)
        elif commit_started and final.exists():
            cleanup_files.append(final)
    return cleanup_files if len(cleanup_files) == len(cand_pairs) else []


def _cleanup_result(project, down_ok, failed_files):
    files_ok = not failed_files
    if down_ok and files_ok:
        return ("cleaned", "")

    manual_down = _format_cmd(
        ["docker", "compose", "-p", project, "down", "--remove-orphans"]
    )
    fallback_ps = _format_cmd(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "-q",
        ]
    )
    failed_list = "、".join(str(p) for p in failed_files)
    if not down_ok and files_ok:
        return (
            "cleanup_failed",
            f"已清理本地配置文件，但未能自动停止/清理已启动的容器，请手动执行：{manual_down}"
            f"（如仍残留容器，可通过 {fallback_ps} 查出后执行 docker rm -f）",
        )
    if down_ok and not files_ok:
        return (
            "cleanup_failed",
            f"已停止并清理容器，但未能恢复或清理部分配置文件（{failed_list}），"
            "请手动删除残留配置文件后重试。",
        )
    return (
        "cleanup_failed",
        f"且未能自动清理已启动的容器与部分配置文件（{failed_list}），"
        f"请先手动执行：{manual_down}"
        f"（如仍残留容器，可通过 {fallback_ps} 查出后执行 docker rm -f），"
        "再手动清理残留配置文件后重试。",
    )


def _rollback_result(rb_ok, prev_image_id, restart_verifier, actual_image_id, running, manual_cmd):
    """Check both identity and running state when restoring a pinned image."""
    if not rb_ok:
        return _restart_failure(prev_image_id, manual_cmd)
    if not prev_image_id:
        return ("restored", "已恢复旧配置并重新启动旧 Verifier 服务。")

    if actual_image_id == prev_image_id and running == restart_verifier:
        if not running:
            return ("restored", "已恢复旧配置并核对旧镜像 ID，Verifier 容器保持停止。")
        return (
            "restored",
            "已恢复旧配置并重新启动旧 Verifier 服务（已按旧镜像 ID 核对并恢复旧容器）；"
            "若远程 participant-v3 存在异常，建议执行 --no-auto-upgrade 停用自动更新以防 Watchtower 再次升级到故障镜像。",
        )
    if actual_image_id == prev_image_id:
        reason = "旧镜像 ID 一致，但容器运行状态与回滚前不符"
    else:
        actual_desc = (actual_image_id[:19] + "...") if actual_image_id else "未知"
        reason = f"核对旧镜像 ID 失败（期望 {prev_image_id[:19]}...，实际 {actual_desc}）"
    return (
        "restore_failed",
        f"已执行回滚，{reason}；"
        f"若远程 participant-v3 存在异常，请立即执行 --no-auto-upgrade 切回固定版本，或手动核查：{manual_cmd}",
    )


def _restart_failure(prev_image_id, manual_cmd):
    if prev_image_id:
        return (
            "restore_failed",
            f"已恢复旧凭据与配置，但按旧镜像 ID（{prev_image_id[:19]}...）自动恢复旧服务失败；"
            f"若远程 participant-v3 存在异常，建议执行 --no-auto-upgrade 切回固定版本，或手动核查：{manual_cmd}",
        )
    return (
        "restore_failed",
        f"已恢复旧凭据与配置，但自动重启旧服务失败，请手动执行：{manual_cmd}",
    )
