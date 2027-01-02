"""Planner onboarding, opt-in applications and read-only member diagnostics."""

import re
import sys
import unicodedata
from datetime import UTC, datetime
from http.client import HTTPException
from urllib.error import HTTPError

from .http_transport import error_json

APPLY_PATH = "/api/me/planner/apply"
STATUS_PATH = "/api/me/planner/status"
FEEDBACK_PATH = "/api/me/feedback"
FEEDBACK_TAB = "/account?tab=feedback"
COOLDOWN_ERROR = "PLANNER_APPLY_COOLDOWN"
AUDIT_STATES = ("none", "provisional", "approved", "revoked")
TICKET_STATES = ("pending", "approved", "rejected", "resolved")
# Keep the Host's credential families in sync with pm-domain/account/tokens.rs.
# Only mask long generic pm_ values so ordinary names such as pm_host stay readable.
TOKEN_PATTERN = re.compile(
    # Mask the whole quoted header, including JSON escapes such as \t and \/.
    r"""["']?authorization["']?\s*[:=]\s*(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')"""
    r"""|(?:bearer|["']?authorization["']?\s*[:=]\s*["']?(?:basic|token|bearer))\s+"""
    r"""["']?[A-Za-z0-9._~+/=-]+["']?"""
    r"|(?:pm[txi]_|pm_(?:device|dev|setup|recovery|web|agent|inst)_|gh[pousr]_|github_pat_)[A-Za-z0-9_-]+"
    r"|pm_[A-Za-z0-9_-]{24,}",
    re.I,
)
# Replies may quote a config snippet, e.g. PROOFMESH_TOKEN=... or JSON
# "access_token": "...". Mask those after headers so token=Bearer ... is safe.
TOKEN_ASSIGNMENT = re.compile(
    r"""token["']?\s*[:=]\s*(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^\s,;&]+)""",
    re.I,
)


def _cooldown_message(url, value):
    try:
        if type(value) is int:
            until = datetime.fromtimestamp(value, UTC)
        elif isinstance(value, str):
            until = datetime.fromisoformat(value)
            until = until.replace(tzinfo=UTC) if until.tzinfo is None else until.astimezone(UTC)
        else:
            raise ValueError
        ends = until.strftime("%Y-%m-%d %H:%M:%S UTC")
        return f"Planner 申请冷却结束时间 {ends}。可前往 {url + FEEDBACK_TAB} 申诉。"
    except (OSError, OverflowError, ValueError):
        return f"Planner 申请处于冷却期。请在 {url}/account 查看结束时间，或前往 {url + FEEDBACK_TAB} 申诉。"


def onboarding_message(url, cooldown=None):
    if cooldown is not None:
        return _cooldown_message(url, cooldown.get("cooldown_until"))
    return (
        f"Planner，当前账号未获授权。请用同一 GitHub 账号打开 {url}/account，"
        "选择「一键开通 Planner（先通后审）」，再重新运行此命令签发 Planner 凭据。"
        "已有本站 Prover 凭据时，也可在终端追加 --apply-planner-with <Prover 凭据文件>，确认后申请。"
        f"如处于冷却期，页面会显示结束时间，申诉入口为 {url + FEEDBACK_TAB}。"
        "若此站尚未提供自助开通，请联系管理员授权。"
    )


def startup_prompt(url, service):
    return f"""
Planner 启动提示词
---------------- Planner 提示词复制开始 ----------------
我已连接 Planner MCP 服务 {service}。请先读取 initialize 指引和 tools/list，再按以下流程协作。
可精确写成 Lean 陈述时使用 Lean 黑板。先与我确认课题，核对站点允许建题且有配额后，
用 manage_task(action="create") 建题，用 inspect_task(view="summary") 读取根节点。
认领后优先直接证明，确需拆分时用 decompose_node。用 list_work、task_notes 和 inspect_task 巡检，
用 update_node 更新指导，复核后再用 replan_node 重规划。开放式探索、反例或人工复核请使用 v4 研究台。
非管理员的建题上限 k 按最近一小时滚动计算，以当前账号配置为准，请从 initialize 指引读取有效配额和剩余次数。
站点关闭建题时只处理已有课题。若 result.structuredContent.error 为 PLANNER_TASK_RATE_LIMITED，
请停止重试并告知我 retry_after_seconds 指定的等待时长。k=0 表示暂停建题，没有定时恢复。
请引导我前往 {url + FEEDBACK_TAB} 申请提额或恢复配额。
---------------- Planner 提示词复制结束 ----------------"""


def available(runtime):
    capabilities = runtime.get("capabilities")
    return isinstance(capabilities, list) and "planner_flow" in capabilities


def _get(url, path, token, request):
    try:
        result = request(url, path, token)
    except HTTPError as exc:
        exc.close()
        return None, f"HTTP {exc.code}"
    except (OSError, HTTPException, ValueError, RecursionError):
        return None, "连接失败或响应无效"
    if not isinstance(result, dict):
        return None, "响应无效"
    return result, None


def _count(value):
    return str(value) if type(value) is int and 0 <= value <= 2**63 - 1 else "未知"


def _reply_summary(reply, token):
    if not isinstance(reply, str):
        return ""
    # Strip terminal controls and keep the diagnostic on one line.
    reply = "".join(ch if ch.isspace() or not unicodedata.category(ch).startswith("C") else ""
                    for ch in reply)
    reply = TOKEN_PATTERN.sub("[已隐藏]", reply.replace(token, "[已隐藏]"))
    reply = TOKEN_ASSIGNMENT.sub("[已隐藏]", reply)
    return " ".join(reply.split())[:160]


def apply_for_login(url, token, expected_member, request):
    """Bind an explicit application and subsequent device login to one account."""
    if not sys.stdin or not sys.stdin.isatty():
        raise ValueError(f"开通 Planner 需要在交互终端确认，也可前往 {url}/account 自助开通。")
    if not re.fullmatch(r"pmt_[A-Za-z0-9_-]+", token):
        raise ValueError("请指定本站 Prover 的个人凭据文件")
    health, error = _get(url, "/api/health", token, request)
    if error:
        raise ValueError(f"无法核验申请凭据（{error}），请检查站点和 Prover 凭据。")
    member = health.get("member_id")
    if (health.get("ok") is not True or health.get("role") not in ("prover", "planner", "admin")
            or not isinstance(member, str) or not member or _reply_summary(member, token) != member):
        raise ValueError("需要具名 Prover 凭据，验证者凭据不能申请 Planner。")
    if expected_member is not None and expected_member != member:
        raise ValueError("申请凭据与本机设备账号不一致，请核对账号。")
    status, error = _get(url, STATUS_PATH, token, request)
    if error:
        raise ValueError(f"Planner 状态暂不可用（{error}），请前往 {url}/account 核对权限。")
    if status.get("member_id") != member:
        raise ValueError("Planner 状态与申请账号不一致，请核对账号。")
    state = status.get("audit_status")
    if status.get("is_planner") is True and state in ("approved", "provisional"):
        return member
    if status.get("is_planner") is not False or state not in ("none", "revoked"):
        raise ValueError("Planner 申请状态无效，请先在个人中心核对。")
    roles = status.get("roles")
    if not isinstance(roles, list) or not any(role in ("prover", "member") for role in roles):
        raise ValueError("账号当前没有 Prover 权限，无法申请 Planner。")
    until = status.get("cooldown_until")
    if until is not None and (type(until) is not int or until > datetime.now(UTC).timestamp()):
        raise ValueError(_cooldown_message(url, until))
    try:
        answer = input(f"为 {url} 的成员 {member} 申请开通 Planner（先通后审），并继续设备授权？[y/N] ")
    except EOFError:
        answer = ""
    if answer.strip().lower() not in ("y", "yes", "是"):
        raise ValueError("已取消 Planner 申请")
    try:
        result = request(url, APPLY_PATH, token, b"{}")
    except HTTPError as exc:
        with exc:
            data = error_json(exc)
            if exc.code == 403 and data.get("error") == COOLDOWN_ERROR:
                raise ValueError(_cooldown_message(url, data.get("cooldown_until"))) from None
        raise ValueError(f"Planner 申请失败（HTTP {exc.code}），请前往 {url}/account 核对权限。") from None
    except (OSError, HTTPException, ValueError, RecursionError):
        raise ValueError(f"Planner 申请结果未知，请在 {url}/account 核对后再继续。") from None
    if (not isinstance(result, dict) or result.get("member_id") != member
            or result.get("is_planner") is not True or result.get("audit_status") not in ("provisional", "approved")):
        raise ValueError(f"无法确认 Planner 开通结果，请在 {url}/account 核对权限。")
    print(f"Planner 已开通（{result['audit_status']}），请用同一 GitHub 账号完成设备授权。")
    return member


def rate_limit_message(url, data):
    if data.get("error") != "PLANNER_TASK_RATE_LIMITED":
        return None
    limit = _count(data.get("limit_per_hour"))
    wait = _count(data.get("retry_after_seconds"))
    if limit == "0":
        detail = "建题配额为 0，已暂停建题，请申请恢复配额"
    elif wait not in ("0", "未知"):
        quota = "" if limit == "未知" else f" {limit}"
        detail = f"已达到每小时建题上限{quota}，请等待 {wait} 秒，或申请提额"
    else:
        detail = "已达到建题上限，请查看配额或申请提额"
    return f"Host HTTP 429 (PLANNER_TASK_RATE_LIMITED) {detail}。反馈入口 {url + FEEDBACK_TAB}"


def _quota_summary(status, role, url):
    if role == "admin":
        return "管理员凭据免建题限额"
    used = _count(status.get("used_in_last_hour"))
    limit = _count(status.get("hourly_task_limit"))
    remaining = _count(status.get("remaining_this_hour"))
    quota = f"近 1 小时已用 {used} / 上限 {limit} | 剩余 {remaining}"
    override = status.get("hourly_task_limit_overridden", status.get("is_custom_limit"))
    reset = _count(status.get("next_reset_in_secs"))
    if type(override) is bool:
        quota += " | 个人配额" if override else " | 站点默认配额"
    if limit == "0":
        quota += f" | 暂停建题，申请恢复配额 {url + FEEDBACK_TAB}"
    elif remaining == "0" and reset not in ("0", "未知"):
        quota += f" | {reset} 秒后可用，申请提额 {url + FEEDBACK_TAB}"
    return quota


def show_status(url, token, request, *, role=None):
    status, error = _get(url, STATUS_PATH, token, request)
    if error:
        print(f"Planner 状态暂不可用（{error}）。")
    else:
        is_planner = status.get("is_planner")
        label = "已开通" if is_planner is True else "未开通" if is_planner is False else "未知"
        state = status.get("audit_status")
        state = state if state in AUDIT_STATES else "未知"
        print(f"Planner 角色 {label} | 后审 {state} | {_quota_summary(status, role, url)}")
        if role in ("trusted_verifier", "draft_verifier"):
            print("验证者凭据可查询本人状态和反馈，不能用于开通 Planner 或建题。")
        elif role == "prover" and is_planner is True:
            print("当前为 Prover 凭据，请另行签发 Planner 设备凭据后建题。")
        if state == "revoked" and status.get("cooldown_until") is not None:
            print(_cooldown_message(url, status["cooldown_until"]))

    feedback, error = _get(url, FEEDBACK_PATH, token, request)
    tickets = feedback.get("tickets") if feedback is not None else None
    if not isinstance(tickets, list):
        print(f"反馈工单暂不可用（{error or '响应无效'}）。")
    elif not tickets:
        print("最近反馈工单：无")
    else:
        for ticket in tickets[:3]:
            if not isinstance(ticket, dict):
                continue
            state = ticket.get("status")
            state = state if state in TICKET_STATES else "未知"
            reply = _reply_summary(ticket.get("admin_reply"), token)
            granted = _count(ticket.get("granted_hourly_limit"))
            suffix = f" | 批复每小时上限 {granted}" if granted != "未知" else ""
            print(f"最近反馈工单：{state} | 管理员回复：{reply or '暂无'}{suffix}")
