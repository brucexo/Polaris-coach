#!/usr/bin/env python3
"""Reliable outbound delivery for the morning workflow.

WeChat is the primary channel. Feishu is the outbound-only fallback channel.
The module deliberately distinguishes transient network failures from WeChat's
``prepare failed`` response: network failures receive bounded retries, while a
stale context token is retried only after a new inbound WeChat message.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import json
import os
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator

from _paths import env_or_dotenv  # noqa: E402


def resolve_weixin_account_id(
    *,
    state_dir: Path | None = None,
    explicit_account: str | None = None,
) -> str:
    """Resolve the credential-backed WeChat account used by standalone sends."""
    if explicit_account is None:
        explicit_account = os.environ.get("OPENCLAW_WEIXIN_ACCOUNT_ID", "")
    if explicit_account.strip():
        return explicit_account.strip()

    if state_dir is None:
        configured_state_dir = (
            os.environ.get("OPENCLAW_STATE_DIR", "").strip()
            or os.environ.get("CLAWDBOT_STATE_DIR", "").strip()
        )
        state_dir = Path(configured_state_dir) if configured_state_dir else Path.home() / ".openclaw"

    weixin_dir = state_dir / "openclaw-weixin"
    try:
        account_ids = json.loads((weixin_dir / "accounts.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return "main"
    if not isinstance(account_ids, list):
        return "main"

    configured_accounts: list[str] = []
    for value in account_ids:
        account_id = str(value or "").strip()
        if not account_id:
            continue
        try:
            account = json.loads(
                (weixin_dir / "accounts" / f"{account_id}.json").read_text(encoding="utf-8")
            )
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            continue
        if isinstance(account, dict) and str(account.get("token") or "").strip():
            configured_accounts.append(account_id)

    if "main" in configured_accounts:
        return "main"
    if len(configured_accounts) == 1:
        return configured_accounts[0]
    return "main"


# 2026-11-01 推送搬家（博哥 10:48 拍板「定时推送改走飞书」）：主投递从微信切飞书。
# PRIMARY 是全管线总开关——晨间候选、台账回执、收拢/缺件/revise 提示、ack 抄送
# 全走 send_or_queue→send_with_recovery_notice→PRIMARY/FALLBACK。微信版见备份
# morning_delivery.py.bak-20261101-120139-feishu-primary；微信通道修复后可切回。
PRIMARY = {
    "channel": "feishu",
    # 2026-11-29 修：feishu 渠道账号是 default（"main" 是微信时代残留；当晚 20:04-20:08
    # 升级/配置迁移移除 weixin 渠道后 CLI 严格校验 account，初始投递必败 Unknown account）
    "account": "default",
    # 收件人 open_id 不入库：$MORNING_PRIMARY_TARGET（为空退回 ~/.openclaw/.env）；正式投递时以状态文件里的 ownerSenderId 为准
    "target": env_or_dotenv("MORNING_PRIMARY_TARGET"),
}


def origin_session_key(channel: dict[str, str]) -> str:
    """构造渠道对应会话的 sessionKey，统一小写。

    晨间 V2 注入白名单（hook-adapter.mjs）两侧规范化后比较：本函数写入
    originSessionKeys，钩子侧 toLowerCase() 比对。大小写必须统一——同一微信
    会话在 cron 记录里全小写、运行时混合大小写（2026-10-10 实锤），严格
    字符串比较会把发起会话自己也挡在门外，晨间定稿直接失灵。
    """
    target = str(channel.get("target") or "").strip().lower()
    return f"agent:main:{channel.get('channel')}:direct:{target}"
# 主渠道切飞书后，兑底提醒改走 Telegram（CLI 实测可送达，2026-10-31 Message ID 1740）：
# 主渠道故障时经**不同**通道提醒博哥去主渠道唤醒，避免同渠道双打必双败。
FALLBACK = {
    "channel": "telegram",
    "account": "default",
    # Telegram chat id 不入库：$MORNING_FALLBACK_TARGET（为空退回 ~/.openclaw/.env）
    "target": env_or_dotenv("MORNING_FALLBACK_TARGET"),
}
NETWORK_RETRY_DELAYS = (30.0, 150.0)  # 共3次尝试跨约3分钟：8-27 晚间实测失败窗口分钟级（四连败跨71秒），秒级密间隔会整组栽进同一窗口
CLI_TIMEOUT_SECONDS = 120
MEDIA_CLI_TIMEOUT_SECONDS = 120
DELIVERY_RECONCILE_SECONDS = 5.0
OUTPUT_LIMIT = 500
TRACE_MARKER = "运行机制｜"
TERMINAL_STATUSES = {"applied", "expired", "stale", "failed", "finalized"}
TERMINAL_RECOVERY_PURPOSES = {
    "晨间完成回执",
    "晨间日记文件",
    "晨间执行摘要",
    "晨间异常停止回执",
}

AttemptCallback = Callable[[dict[str, Any]], None]
WORKSPACE = Path(__file__).resolve().parents[2]
DELIVERY_LEDGER = WORKSPACE / "state" / "morning" / "weixin-delivery-events.jsonl"


def now_iso() -> str:
    zone = dt.timezone(dt.timedelta(hours=8))
    return dt.datetime.now(zone).replace(microsecond=0).isoformat()


def runtime_trace(purpose: str) -> str:
    """Explain which fixed workflow components produced the outgoing message."""
    is_recovery = purpose.endswith("_recovery")
    base = purpose.removesuffix("_recovery")

    if "wechat_recovery_notice" in base:
        return f"`morning_delivery.py` 检测主渠道（{PRIMARY['channel']}）异常、保留待发内容并经兑底通道（{FALLBACK['channel']}）发送本条提醒"
    if base in {"morning_initial", "晨间候选"}:
        parts = ["`morning-flow.lobster` 启动", "`morning_collect.py` 生成候选", "`planka_morning_snapshot.py` 读取看板"]
        if is_recovery:
            parts.append("V2 钩子触发补发")
        parts.append("`morning_delivery.py` 投递并记账")
        return " → ".join(parts)
    if base == "晨间收拢通知":
        return "钩子内防抖计时器 90 秒触发 → `normalizer.py` 冻结草案生成待确认稿 → `morning_delivery.py` 投递并记账"
    if base == "晨间即时收件回执":
        return "V2 钩子登记 → Main Agent 对话确认 → `normalizer.py` 整理状态 → `morning_delivery.py` 投递并记账"
    if base == "晨间最终复述":
        return "钩子内防抖计时器 90 秒触发 → `normalizer.py` 冻结草案生成待确认稿 → `morning_delivery.py` 投递并记账"
    if base == "晨间明确确认提示":
        return "V2 钩子识别确认不足 → `normalizer.py` 生成提示 → `morning_delivery.py` 投递并记账"
    if base in {"晨间完成回执", "晨间日记文件", "晨间执行摘要"}:
        action = {"晨间完成回执": "校验、写入、审计并生成行动摘要", "晨间日记文件": "核对并准备日记文件", "晨间执行摘要": "生成行动摘要"}[base]
        return f"V2 插件绑定确认版本 → `morning_pending_processor.py` {action} → `morning_delivery.py` 投递并记账"
    if base == "晨间异常停止回执":
        return "`morning_pending_processor.py` 安全检查并停止风险写入 → `morning_delivery.py` 投递并记账"
    return "`morning_delivery.py` 投递本条消息并记账"


def with_runtime_trace(message: str, purpose: str) -> str:
    if not message or TRACE_MARKER in message:
        return message
    return f"{message.rstrip()}\n\n---\n{TRACE_MARKER}{runtime_trace(purpose)}"


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@contextlib.contextmanager
def directory_lock(path: Path, suffix: str, timeout_seconds: float = 5.0) -> Iterator[None]:
    lock_dir = Path(f"{path}.{suffix}-lock")
    deadline = time.monotonic() + timeout_seconds
    while True:
        try:
            lock_dir.mkdir()
            break
        except FileExistsError:
            try:
                if time.time() - lock_dir.stat().st_mtime > 120:
                    lock_dir.rmdir()
                    continue
            except (FileNotFoundError, OSError):
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError(f"timed out waiting for lock: {lock_dir}")
            time.sleep(0.02)
    try:
        yield
    finally:
        try:
            lock_dir.rmdir()
        except FileNotFoundError:
            pass


@contextlib.contextmanager
def pending_state_lock(path: Path) -> Iterator[None]:
    with directory_lock(path, "state"):
        yield


def _limited(value: Any) -> str:
    return str(value or "").strip()[:OUTPUT_LIMIT]


def _parse_timestamp(value: Any) -> dt.datetime | None:
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)
    except (TypeError, ValueError):
        return None


def reconcile_delivery_event(
    channel: dict[str, str],
    outgoing_message: str,
    started_at: str,
    *,
    wait_seconds: float = DELIVERY_RECONCILE_SECONDS,
) -> dict[str, Any] | None:
    """Resolve an ambiguous WeChat CLI result from the message:sent ledger."""
    if channel.get("channel") != "openclaw-weixin":
        return None
    content_hash = hashlib.sha256(outgoing_message.encode("utf-8")).hexdigest()
    started = _parse_timestamp(started_at)
    deadline = time.monotonic() + max(wait_seconds, 0)
    while True:
        try:
            rows = DELIVERY_LEDGER.read_text(encoding="utf-8").splitlines()
        except OSError:
            rows = []
        for raw in reversed(rows):
            try:
                record = json.loads(raw)
            except json.JSONDecodeError:
                continue
            recorded = _parse_timestamp(record.get("recordedAt"))
            if (
                record.get("channel") == channel.get("channel")
                and str(record.get("target") or "") == str(channel.get("target") or "")
                and record.get("contentHash") == content_hash
                and (not started or not recorded or recorded >= started - dt.timedelta(seconds=2))
            ):
                return record
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.1)


def classify_failure(return_code: int | None, stdout: str, stderr: str, error: str = "") -> tuple[str, bool]:
    combined = " ".join((stdout, stderr, error)).lower()
    if "prepare failed" in combined or "ret=-2" in combined:
        # 2026-08-27 维护窗口：ret=-2 实为腾讯侧「通道准备失败」偶发拒绝（调研
        # 证实插件只透传、官方零记载）——改名 channel_prepare_failed，不再伪装
        # 成令牌过期；有界重试（博哥决策）。
        return "channel_prepare_failed", True

    if "unknown channel" in combined:
        # 2026-09-04：2026.8.1 CLI 的 message send 用静态渠道枚举，不认插件
        # 渠道（工作板 0aaf6d02）——确定性失败，CLI 重试无意义；由
        # deliver_pending/send_or_queue 转会话补发（trigger_main_agent_recovery）。
        return "cli_channel_unsupported", False

    network_markers = (
        "timed out",
        "timeout",
        "econnreset",
        "econnrefused",
        "enotfound",
        "fetch failed",
        "network error",
        "socket hang up",
        "gateway closed",
        "temporarily unavailable",
        "service unavailable",
        "bad gateway",
        " 502",
        " 503",
        " 504",
    )
    if any(marker in combined for marker in network_markers):
        return "network", True
    if return_code is None:
        return "execution_error", False
    return "permanent", False


GATEWAY_SEND_SCRIPT = Path(__file__).resolve().parent / "gateway_send.mjs"
GATEWAY_SEND_TIMEOUT_SECONDS = 60
GATEWAY_NETWORK_MARKERS = ("timeout", "ws error", "econnrefused", "econnreset", "enotfound", "fetch failed")


def _run_once_via_gateway(
    channel: dict[str, str],
    message: str,
    purpose: str,
    attempt_number: int,
    *,
    media: str | None = None,
) -> dict[str, Any]:
    """openclaw-weixin 渠道走 Gateway 内部 WS 通道（gateway_send.mjs）。

    背景（工作板 1d9bc99d）：CLI message send 用静态渠道枚举，不认插件渠道，
    每日初次投递必败（cli_channel_unsupported）。gateway 进程加载了插件，直接
    RPC 发送——与 message 工具同路，2026-09-05 实测文本+附件均 sent。
    返回结构与 _run_once 完全一致，上层 send_channel/排队/恢复逻辑零改动。
    """
    started_at = now_iso()
    outgoing_message = with_runtime_trace(message, purpose)
    command = [
        "node",
        str(GATEWAY_SEND_SCRIPT),
        "--to",
        channel["target"],
        "--channel",
        channel["channel"],
        "--account",
        channel["account"],
    ]
    if outgoing_message:
        command.extend(["--message", outgoing_message])
    if media:
        command.extend(["--media", media])
    try:
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=GATEWAY_SEND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        # gateway 侧结果不明：media 不可自动重发，文本按网络失败有界重试
        if media:
            failure_class, retryable = "delivery_unknown", False
        else:
            failure_class, retryable = "network", True
        return {
            "purpose": purpose,
            "channel": channel["channel"],
            "account": channel["account"],
            "target": channel["target"],
            "attempt": attempt_number,
            "startedAt": started_at,
            "completedAt": now_iso(),
            "ok": False,
            "returnCode": None,
            "classification": failure_class,
            "retryable": retryable,
            "error": f"gateway send timed out after {GATEWAY_SEND_TIMEOUT_SECONDS}s",
        }
    stdout = _limited(result.stdout)
    stderr = _limited(result.stderr)
    try:
        payload = json.loads(stdout.strip().splitlines()[-1]) if stdout.strip() else {}
    except (ValueError, IndexError):
        payload = {}
    if result.returncode == 0 and payload.get("ok"):
        return {
            "purpose": purpose,
            "channel": channel["channel"],
            "account": channel["account"],
            "target": channel["target"],
            "attempt": attempt_number,
            "startedAt": started_at,
            "completedAt": now_iso(),
            "ok": True,
            "returnCode": result.returncode,
            "classification": "weixin_api_success",
            "retryable": False,
            "stdout": stdout,
            "stderr": stderr,
        }
    error = str(payload.get("error") or stderr or "gateway send failed")
    lowered = error.lower()
    if any(marker in lowered for marker in GATEWAY_NETWORK_MARKERS):
        # 与 CLI 路径同一语义：网络类失败有界重试；media ack 不明不自动重发
        if media:
            failure_class, retryable = "delivery_unknown", False
        else:
            failure_class, retryable = "network", True
    else:
        failure_class, retryable = "permanent", False
    return {
        "purpose": purpose,
        "channel": channel["channel"],
        "account": channel["account"],
        "target": channel["target"],
        "attempt": attempt_number,
        "startedAt": started_at,
        "completedAt": now_iso(),
        "ok": False,
        "returnCode": result.returncode,
        "classification": failure_class,
        "retryable": retryable,
        "stdout": stdout,
        "stderr": stderr,
        "error": error,
    }


def _run_once(
    channel: dict[str, str],
    message: str,
    purpose: str,
    attempt_number: int,
    *,
    media: str | None = None,
) -> dict[str, Any]:
    if channel["channel"] == "openclaw-weixin":
        # 2026-09-05 改造（工作板 1d9bc99d）：微信主投递改走 gateway 内部通道，
        # 拆掉 CLI 静态枚举不认插件渠道的死路；feishu 等其他渠道仍走 CLI。
        return _run_once_via_gateway(channel, message, purpose, attempt_number, media=media)
    started_at = now_iso()
    outgoing_message = with_runtime_trace(message, purpose)
    timeout_seconds = MEDIA_CLI_TIMEOUT_SECONDS if media else CLI_TIMEOUT_SECONDS
    command = [
        "openclaw",
        "message",
        "send",
        "--channel",
        channel["channel"],
        "--account",
        channel["account"],
        "--target",
        channel["target"],
    ]
    if outgoing_message:
        command.extend(["--message", outgoing_message])
    if media:
        command.extend(["--media", media])
    command.append("--json")
    try:
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
        stdout = _limited(result.stdout)
        stderr = _limited(result.stderr)
        failure_class, retryable = classify_failure(result.returncode, stdout, stderr)
        if media and failure_class == "network":
            # For media, a network-class acknowledgement failure is ambiguous:
            # WeChat may already have received the document. Never auto-resend.
            failure_class, retryable = "delivery_unknown", False
        ok = result.returncode == 0 and failure_class not in {
            "channel_prepare_failed",
            "network",
            "delivery_unknown",
        }
        return {
            "purpose": purpose,
            "channel": channel["channel"],
            "account": channel["account"],
            "target": channel["target"],
            "attempt": attempt_number,
            "startedAt": started_at,
            "completedAt": now_iso(),
            "ok": ok,
            "returnCode": result.returncode,
            "classification": (
                "weixin_api_success"
                if ok and channel["channel"] == "openclaw-weixin"
                else "accepted_by_cli" if ok else failure_class
            ),
            "retryable": False if ok else retryable,
            "stdout": stdout,
            "stderr": stderr,
        }
    except subprocess.TimeoutExpired as exc:
        error = f"command timed out after {timeout_seconds}s"
        event = reconcile_delivery_event(channel, outgoing_message, started_at)
        if event and event.get("success") is True:
            return {
                "purpose": purpose,
                "channel": channel["channel"],
                "account": channel["account"],
                "target": channel["target"],
                "attempt": attempt_number,
                "startedAt": started_at,
                "completedAt": now_iso(),
                "ok": True,
                "returnCode": None,
                "classification": "weixin_api_success",
                "retryable": False,
                "confirmationSource": "message_sent_hook",
                "cliResult": "timed_out",
            }
        if event:
            failure_class, retryable = classify_failure(None, "", "", str(event.get("error") or "send failed"))
        elif channel["channel"] == "openclaw-weixin":
            failure_class, retryable = "delivery_unknown", False
        else:
            failure_class, retryable = classify_failure(
                None,
                _limited(exc.stdout),
                _limited(exc.stderr),
                error,
            )
        if media and failure_class == "network":
            # 2026-11-29 修复：CLI 发文件超时同样是「不确定」（文件可能已送达），
            # 与上面返回码路径保持同一规则——绝不自动重发，交由用户显式要求补发。
            failure_class, retryable = "delivery_unknown", False
        return {
            "purpose": purpose,
            "channel": channel["channel"],
            "account": channel["account"],
            "target": channel["target"],
            "attempt": attempt_number,
            "startedAt": started_at,
            "completedAt": now_iso(),
            "ok": False,
            "returnCode": None,
            "classification": failure_class,
            "retryable": retryable,
            "error": error,
        }
    except Exception as exc:  # pragma: no cover - defensive boundary around the CLI
        error = _limited(exc)
        failure_class, retryable = classify_failure(None, "", "", error)
        return {
            "purpose": purpose,
            "channel": channel["channel"],
            "account": channel["account"],
            "target": channel["target"],
            "attempt": attempt_number,
            "startedAt": started_at,
            "completedAt": now_iso(),
            "ok": False,
            "returnCode": None,
            "classification": failure_class,
            "retryable": retryable,
            "error": error,
        }


def send_channel(
    channel: dict[str, str],
    message: str,
    purpose: str,
    *,
    media: str | None = None,
    on_attempt: AttemptCallback | None = None,
) -> dict[str, Any]:
    attempts: list[dict[str, Any]] = []
    max_attempts = 1 + len(NETWORK_RETRY_DELAYS)
    for attempt_number in range(1, max_attempts + 1):
        attempt = _run_once(channel, message, purpose, attempt_number, media=media)
        attempts.append(attempt)
        if on_attempt:
            on_attempt(dict(attempt))
        if attempt["ok"] or not attempt["retryable"]:
            break
        if attempt_number < max_attempts:
            time.sleep(NETWORK_RETRY_DELAYS[attempt_number - 1])

    last = attempts[-1]
    return {
        "ok": bool(last["ok"]),
        "channel": channel["channel"],
        "account": channel["account"],
        "target": channel["target"],
        "classification": last["classification"],
        "attemptCount": len(attempts),
        "attempts": attempts,
    }


def trigger_ask_user_questions(path: Path, state: dict[str, Any]) -> dict[str, Any]:
    """2026-10-10 ask-user 升级：候选文本送达后，唤醒主会话用 ask_user 出选择题。

    博哥在 App（Control UI/iOS/Android）上直接点选；飞书/微信端无按钮、降级为
    可读文本照样可答（官方 ask-user.md 分层；10-10 00:56 已实测文字形态）。
    纯追加层：本触发失败不影响候选已送达与 V2 文字流程——askUserTriggered
    标记幂等，防重复出题。
    """
    session_key = origin_session_key(PRIMARY)
    instruction = (
        "【晨间选择题｜系统触发，非博哥消息】\n"
        f"刚向本会话投递了今天的晨间候选文本。今天是文字直答模式（2026-11-03 面板认领故障后的稳妥方案，博哥已拍板「直接修，明早看实际效果」）：\n"
        f"1. 读取状态文件 {path}，看 proposal 各槽位（frog/p2/p3）的候选选项；\n"
        "2. 不要主动调用 ask_user 出面板——面板挂起期会把博哥在飞书直接发的文字吞掉（2026-11-03 实锤：caller policy 拒收英文报错+原文不进会话）；\n"
        "3. 只回一条简短引导（不复述候选全文）：「早，候选已发你。直接打字答就行：回『1A 2B 3C』或像聊天一样说哪三件；想要点选面板就回『出题』两个字。」；\n"
        "4. 博哥打字答题 → 按已注入的晨间 V2 协议正常落契约处理；\n"
        "5. 博哥回「出题」→ 立即用 ask_user 出题：只对有多个候选的槽位出题、每题单选、不要自动加额外固定选项；label 用任务名短写（label 过长整单被拒）；timeoutSeconds 设 180；出完只回一句「面板已出，请点选作答；面板挂着时打字会卡住（2026-11-03 22:07 实测），要打字就等面板超时（3分钟）后发」。拿到答案按协议落契约；\n"
        f"6. 落契约入账成功后，立刻用 message 工具向主渠道发一条「台账回执」（这是博哥的当日记录，必发，不依赖任何钩子）："
        f"channel={PRIMARY['channel']}，target=状态文件里的 ownerSenderId，内容=「三件选好了：第一件<入账原文>、第二件<入账原文>、第三件<入账原文/不安排>——90秒内想改随时说」；"
        "若有槽位缺失，照实写缺哪件。发送失败就重试一次，仍失败则在回复里明说「回执未发出」。"
    )
    try:
        log_handle = open("/tmp/morning-askuser.log", "ab")
    except Exception:
        log_handle = None
    proc = subprocess.Popen(
        ["openclaw", "agent", "--session-key", session_key, "-m", instruction],
        stdout=log_handle if log_handle else subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    if log_handle:
        log_handle.close()
    return {"ok": True, "mode": "async-detached", "pid": proc.pid, "sessionKey": session_key}


def trigger_main_agent_recovery(path: Path, channel: dict[str, str]) -> dict[str, Any]:
    """CLI 投递失败后的兜底：唤醒网关内主会话 Agent，由其经会话通道补发队列。

    背景（工作板 5fe89b24 / claw-doctor 2026-09-02 诊断合流）：2026.8.1 核心
    CLI 的 message send 引导未注册外置渠道（openclaw-weixin 报 Unknown
    channel，被分类为 permanent），插件侧无解；而会话通道全天实测可用。
    本触发器走 Gateway RPC 的 agent turn（面向会话控制，不受该回归影响），
    由主会话 Agent 用 message 工具按队列补发——与对话消息同路。
    """
    if channel.get("channel") != "openclaw-weixin":
        return {"ok": False, "skipped": True, "reason": "session-fallback-only-for-weixin"}
    target = str(channel.get("target") or "").strip()
    if not target:
        return {"ok": False, "skipped": True, "reason": "missing-target"}
    session_key = origin_session_key(channel)
    instruction = (
        "【晨间队列自动补发｜系统触发，非博哥消息】\n"
        "CLI 投递失败，按工作板 5fe89b24 方案执行会话补发：\n"
        f"1. 读取 {path}\n"
        "2. 对 outboundQueue 中 status != delivered 的条目，用 message 工具逐条原样发送"
        "（带 media 的条目附附件），全部发送成功后把条目标记 status=delivered 并加 deliveredAt；\n"
        "3. 若主 status 为 awaiting_delivery，改为 awaiting_user；\n"
        "4. 只回一句补发结果（几条成功/失败），不要复述正文，不要写日记。\n"
        "若队列没有待发条目，只回一句“队列空，无需补发”。"
    )
    # 异步触发：主会话上下文大，同步等待必然超时；补发结果由唤醒的 Agent 自行记账
    try:
        log_handle = open("/tmp/morning-agent-flush.log", "ab")
    except Exception:
        log_handle = None
    proc = subprocess.Popen(
        ["openclaw", "agent", "--session-key", session_key, "-m", instruction],
        stdout=log_handle if log_handle else subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    if log_handle:
        log_handle.close()
    time.sleep(5)
    early = proc.poll()
    if early is not None and early != 0:
        return {
            "ok": False,
            "sessionKey": session_key,
            "reason": f"agent-trigger-exited-immediately(rc={early})，详见 /tmp/morning-agent-flush.log",
        }
    return {"ok": True, "mode": "async-detached", "pid": proc.pid, "sessionKey": session_key}


def recovery_notice(proposal_id: str | None, purpose: str) -> str:
    # 2026-11-01 推送搬家：主渠道切飞书后，本提醒经 FALLBACK（Telegram）送达，
    # 指引去主渠道唤醒；渠道名从 PRIMARY 动态取，不再写死微信（旧文案会反向指路）。
    primary_label = "飞书" if PRIMARY["channel"] == "feishu" else PRIMARY["channel"]
    return "\n".join(
        [
            f"### 【晨间计划｜{primary_label}通道等待恢复】",
            "",
            f"博哥，今天的晨间内容已经生成，但暂时无法主动发送到{primary_label}。内容仍安全保留在系统中。",
            "",
            f"请打开{primary_label}，给 OpenClaw 发送：“恢复晨间消息”。",
            "",
            "这条消息只用于刷新会话和补发积压内容，不会被当作选择、修改或确认。",
        ]
    )


def send_with_recovery_notice(
    message: str,
    purpose: str,
    *,
    proposal_id: str | None = None,
) -> dict[str, Any]:
    """Try WeChat; on failure, send only a recovery notice to Feishu."""
    primary = send_channel(PRIMARY, message, purpose)
    if primary["ok"]:
        return {
            "ok": True,
            "route": "primary",
            "completedAt": now_iso(),
            "primary": primary,
            "reminder": None,
        }

    if primary["classification"] == "delivery_unknown":
        return {
            "ok": False,
            "route": "delivery_unknown",
            "completedAt": now_iso(),
            "primary": primary,
            "reminder": None,
            "requiresExplicitResend": True,
        }

    reminder = send_channel(
        FALLBACK,
        recovery_notice(proposal_id, purpose),
        f"{purpose}_wechat_recovery_notice",
    )
    return {
        # A Feishu reminder is not delivery of the business message.
        "ok": False,
        "route": "awaiting_wechat_recovery" if reminder["ok"] else "unnotified_wechat_recovery",
        "completedAt": now_iso(),
        "primary": primary,
        "reminder": reminder,
    }


def queue_outbound_message(
    path: Path,
    message: str,
    purpose: str,
    delivery: dict[str, Any],
    *,
    media: str | None = None,
) -> str:
    """Persist an undelivered WeChat message without copying it to Feishu."""
    with pending_state_lock(path):
        state = read_json(path)
        queue = state.get("outboundQueue") if isinstance(state.get("outboundQueue"), list) else []
        for item in queue:
            if (
                isinstance(item, dict)
                and item.get("status") == "awaiting_wechat_recovery"
                and item.get("purpose") == purpose
                and item.get("message") == message
                and item.get("media") == media
            ):
                item["lastDelivery"] = delivery
                write_json_atomic(path, state)
                return str(item.get("id"))

        message_id = f"outbound-{uuid.uuid4().hex[:12]}"
        queue.append(
            {
                "id": message_id,
                "purpose": purpose,
                "message": message,
                "media": media,
                "createdAt": now_iso(),
                "status": "awaiting_wechat_recovery",
                "lastDelivery": delivery,
                "recoveryAttempts": [],
            }
        )
        state["outboundQueue"] = queue
        write_json_atomic(path, state)
        return message_id


def send_or_queue(path: Path, message: str, purpose: str) -> dict[str, Any]:
    state = read_json(path)
    result = send_with_recovery_notice(
        message,
        purpose,
        proposal_id=str(state.get("proposalId") or "") or None,
    )
    if not result["ok"] and result.get("route") != "delivery_unknown":
        result["outboundId"] = queue_outbound_message(path, message, purpose, result)
        # CLI 失败（permanent/Unknown channel）时立即触发主会话补发，不再等恢复消息
        result["sessionRecovery"] = trigger_main_agent_recovery(path, PRIMARY)
    return result


def send_media_or_queue(
    path: Path,
    media: Path,
    message: str,
    purpose: str,
) -> dict[str, Any]:
    state = read_json(path)
    media_path = str(media)
    primary = send_channel(PRIMARY, message, purpose, media=media_path)
    if primary["ok"]:
        return {
            "ok": True,
            "route": "primary",
            "completedAt": now_iso(),
            "primary": primary,
            "reminder": None,
        }
    if primary["classification"] == "delivery_unknown":
        # Do not send a second copy automatically and do not put an ambiguous
        # file into the inbound-triggered recovery queue. The user can request
        # an explicit resend if the first copy is genuinely absent.
        return {
            "ok": False,
            "route": "delivery_unknown",
            "completedAt": now_iso(),
            "primary": primary,
            "reminder": None,
            "requiresExplicitResend": True,
        }
    reminder = send_channel(
        FALLBACK,
        recovery_notice(str(state.get("proposalId") or "") or None, purpose),
        f"{purpose}_wechat_recovery_notice",
    )
    result = {
        "ok": False,
        "route": "awaiting_wechat_recovery" if reminder["ok"] else "unnotified_wechat_recovery",
        "completedAt": now_iso(),
        "primary": primary,
        "reminder": reminder,
    }
    result["outboundId"] = queue_outbound_message(
        path,
        message,
        purpose,
        result,
        media=media_path,
    )
    result["sessionRecovery"] = trigger_main_agent_recovery(path, PRIMARY)
    return result


def _append_pending_attempt(path: Path, attempt: dict[str, Any], delivery_kind: str) -> None:
    with pending_state_lock(path):
        state = read_json(path)
        field = "recoveryDeliveries" if delivery_kind == "recovery" else "initialDelivery"
        if field == "recoveryDeliveries":
            deliveries = state.get(field) if isinstance(state.get(field), list) else []
            if not deliveries or deliveries[-1].get("runId") != attempt.get("runId"):
                deliveries.append({"runId": attempt.get("runId"), "startedAt": attempt.get("startedAt"), "attempts": []})
            deliveries[-1]["attempts"].append(attempt)
            state[field] = deliveries
        else:
            delivery = state.get(field) if isinstance(state.get(field), dict) else {}
            history = delivery.get("attempts") if isinstance(delivery.get("attempts"), list) else []
            history.append(attempt)
            delivery["attempts"] = history
            delivery["lastAttemptAt"] = attempt.get("completedAt")
            state[field] = delivery
        write_json_atomic(path, state)


def deliver_pending(path: Path, *, primary_only: bool = False, recovery: bool = False) -> dict[str, Any]:
    """Deliver the prompt stored in a pending file and update its state."""
    run_id = f"delivery-{os.getpid()}-{time.time_ns()}"
    with directory_lock(path, "delivery"):
        with pending_state_lock(path):
            state = read_json(path)
            prompt = str(state.get("prompt") or "").strip()
            if not prompt:
                raise ValueError("pending prompt is missing")
            existing = state.get("initialDelivery") if isinstance(state.get("initialDelivery"), dict) else {}
            if not recovery and existing.get("ok"):
                return dict(existing)
            if not recovery and existing.get("route") == "delivery_unknown":
                return {**existing, "skipped": True, "reason": "previous_delivery_unknown"}
            queued = state.get("outboundQueue") if isinstance(state.get("outboundQueue"), list) else []
            if (
                not recovery
                and existing.get("route") in {"awaiting_wechat_recovery", "unnotified_wechat_recovery"}
                and any(
                    isinstance(item, dict) and item.get("status") == "awaiting_wechat_recovery"
                    for item in queued
                )
            ):
                return {**existing, "skipped": True, "reason": "already_waiting_for_wechat_recovery"}
            if state.get("status") != "awaiting_delivery":
                return {
                    "ok": bool(existing.get("ok")),
                    "route": existing.get("route") or "skipped",
                    "skipped": True,
                    "reason": f"state_is_{state.get('status')}",
                }
            if not recovery:
                state["initialDelivery"] = {
                    **existing,
                    "status": "sending",
                    "startedAt": existing.get("startedAt") or now_iso(),
                    "attempts": existing.get("attempts") if isinstance(existing.get("attempts"), list) else [],
                }
                write_json_atomic(path, state)

        def record(attempt: dict[str, Any]) -> None:
            attempt["runId"] = run_id
            attempt["deliveryKind"] = "recovery" if recovery else "initial"
            _append_pending_attempt(path, attempt, "recovery" if recovery else "initial")

        primary = send_channel(PRIMARY, prompt, "morning_initial", on_attempt=record)
        reminder: dict[str, Any] | None = None
        route = (
            "primary"
            if primary["ok"]
            else "delivery_unknown"
            if primary["classification"] == "delivery_unknown"
            else "none"
        )
        if not primary["ok"] and primary["classification"] != "delivery_unknown" and not primary_only:
            reminder = send_channel(
                FALLBACK,
                recovery_notice(str(state.get("proposalId") or "") or None, "晨间候选"),
                "morning_initial_wechat_recovery_notice",
                on_attempt=record,
            )
            route = "awaiting_wechat_recovery" if reminder["ok"] else "unnotified_wechat_recovery"

        ok = bool(primary["ok"])
        result = {
            "ok": ok,
            "route": route,
            "completedAt": now_iso(),
            "primary": primary,
            "reminder": reminder,
        }

        if not ok and route != "delivery_unknown" and not recovery:
            result["outboundId"] = queue_outbound_message(
                path,
                prompt,
                "晨间候选",
                result,
            )
            # 2026-09-04 修复（工作板 0aaf6d02/1d6b69dd）：初始投递失败与
            # send_or_queue 对齐——立即触发主会话补发，不再等博哥手动发
            # “恢复晨间消息”（今早 8:03 晨间候选就是这么卡住的）。
            result["sessionRecovery"] = trigger_main_agent_recovery(path, PRIMARY)

        with pending_state_lock(path):
            state = read_json(path)
            if recovery:
                deliveries = state.get("recoveryDeliveries") if isinstance(state.get("recoveryDeliveries"), list) else []
                if deliveries and deliveries[-1].get("runId") == run_id:
                    deliveries[-1].update(result)
                state["recoveryDeliveries"] = deliveries
            else:
                attempts = (
                    state.get("initialDelivery", {}).get("attempts", [])
                    if isinstance(state.get("initialDelivery"), dict)
                    else []
                )
                state["initialDelivery"] = {**result, "attempts": attempts}
            if state.get("status") == "awaiting_delivery":
                state["status"] = "awaiting_user" if ok else "awaiting_delivery"
            if ok and not state.get("originSessionKeys"):
                # 注入白名单门卡（2026-10-10 注入范围修复 S1）：首次投递成功时
                # 记录实际送达的会话；幂等守卫防止恢复轮次覆盖已记录的名单。
                state["originSessionKeys"] = [origin_session_key(PRIMARY)]
            if ok and state.get("status") == "awaiting_user" and not state.get("askUserTriggered"):
                # 2026-10-10 ask-user 升级：首次投递成功后唤醒主会话出选择题
                # （App 直选，微信文字照旧）。标记幂等，触发失败不阻塞主流程。
                state["askUserTriggered"] = True
                state["askUserTrigger"] = trigger_ask_user_questions(path, state)
            write_json_atomic(path, state)
        return result


def recover_outbound_queue(path: Path) -> dict[str, Any]:
    """Replay queued business messages to WeChat after a fresh inbound message."""
    run_id = f"recovery-{os.getpid()}-{time.time_ns()}"
    recovered: list[str] = []
    failed: str | None = None
    with directory_lock(path, "delivery"):
        with pending_state_lock(path):
            state = read_json(path)
            default_prompt = str(state.get("prompt") or "")
            queue = state.get("outboundQueue") if isinstance(state.get("outboundQueue"), list) else []
            if state.get("status") in TERMINAL_STATUSES:
                closed_at = now_iso()
                for item in queue:
                    if (
                        isinstance(item, dict)
                        and item.get("status") == "awaiting_wechat_recovery"
                        and item.get("purpose") not in TERMINAL_RECOVERY_PURPOSES
                    ):
                        item["status"] = "superseded_terminal"
                        item["closedAt"] = closed_at
                        item["closedByStatus"] = state.get("status")
                        item["closedReason"] = "terminal_state_recovery_guard"
                state["outboundQueue"] = queue
                write_json_atomic(path, state)
            active = [
                dict(item)
                for item in queue
                if isinstance(item, dict)
                and item.get("status") == "awaiting_wechat_recovery"
                and (
                    state.get("status") not in TERMINAL_STATUSES
                    or item.get("purpose") in TERMINAL_RECOVERY_PURPOSES
                )
            ]

        for snapshot in active:
            item_id = str(snapshot.get("id") or "")
            message = str(snapshot.get("message") or "")
            media_value = snapshot.get("media")
            media = str(media_value).strip() if media_value else None
            if not message and snapshot.get("messageRef") == "prompt":
                message = default_prompt
            purpose = str(snapshot.get("purpose") or "morning_recovery")
            if not item_id or (not message and not media):
                continue
            result = send_channel(PRIMARY, message, f"{purpose}_recovery", media=media)
            result["runId"] = run_id
            result["completedAt"] = now_iso()
            with pending_state_lock(path):
                state = read_json(path)
                queue = state.get("outboundQueue") if isinstance(state.get("outboundQueue"), list) else []
                for item in queue:
                    if isinstance(item, dict) and item.get("id") == item_id:
                        attempts = item.get("recoveryAttempts") if isinstance(item.get("recoveryAttempts"), list) else []
                        attempts.append(result)
                        item["recoveryAttempts"] = attempts
                        item["lastRecoveryAt"] = result["completedAt"]
                        if result["ok"]:
                            item["status"] = "delivered_to_wechat"
                            item["deliveredAt"] = result["completedAt"]
                        break
                state["outboundQueue"] = queue
                deliveries = state.get("recoveryDeliveries") if isinstance(state.get("recoveryDeliveries"), list) else []
                deliveries.append({"outboundId": item_id, **result})
                state["recoveryDeliveries"] = deliveries
                write_json_atomic(path, state)
            if result["ok"]:
                recovered.append(item_id)
            else:
                failed = item_id
                break

        with pending_state_lock(path):
            state = read_json(path)
            queue = state.get("outboundQueue") if isinstance(state.get("outboundQueue"), list) else []
            remaining = [
                item
                for item in queue
                if isinstance(item, dict) and item.get("status") == "awaiting_wechat_recovery"
            ]
            if not remaining and state.get("status") == "awaiting_delivery":
                state["status"] = "awaiting_user"
            if not remaining and not state.get("originSessionKeys"):
                # 恢复重放完成同样补记门卡（正文经恢复队列送达微信会话）。
                state["originSessionKeys"] = [origin_session_key(PRIMARY)]
            write_json_atomic(path, state)
        if remaining:
            # CLI 恢复失败：唤醒网关内主会话 Agent 走会话通道补发（工作板 5fe89b24）
            session_recovery = trigger_main_agent_recovery(path, PRIMARY)
            with pending_state_lock(path):
                state = read_json(path)
                state["lastSessionRecovery"] = {
                    "triggeredAt": now_iso(),
                    **session_recovery,
                }
                write_json_atomic(path, state)

    return {
        "ok": not failed and not remaining,
        "runId": run_id,
        "recovered": recovered,
        "failedOutboundId": failed,
        "remainingCount": len(remaining),
        "completedAt": now_iso(),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("pending_path", type=Path)
    parser.add_argument("--primary-only", action="store_true")
    parser.add_argument("--recovery", action="store_true")
    parser.add_argument("--recover-queue", action="store_true")
    args = parser.parse_args()
    if args.recover_queue:
        result = recover_outbound_queue(args.pending_path)
    else:
        result = deliver_pending(
            args.pending_path,
            primary_only=args.primary_only,
            recovery=args.recovery,
        )
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") or result.get("skipped") else 1


if __name__ == "__main__":
    raise SystemExit(main())
