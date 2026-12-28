"""飞书消息处理主逻辑与长连接服务入口。"""

import fcntl
import json
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

import lark_oapi as lark
from lark_oapi.api.im.v1.model.p2_im_message_receive_v1 import P2ImMessageReceiveV1
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    P2CardActionTrigger,
    P2CardActionTriggerResponse,
)
from lark_oapi.ws import Client as WSClient

from .backend import BACKENDS, Backend, get_backend, run_task
from .config import load_config, setup_logging
from .feishu import (
    build_lark_client,
    extract_text,
    is_allowed,
    is_allowed_ids,
    open_id_of,
    send_action_card,
    send_card,
    send_text,
)
from .media import (
    DEFAULT_MAX_DOWNLOAD_MB,
    DEFAULT_MAX_INBOX_MB,
    DEFAULT_MAX_SEND_PER_REPLY,
    DEFAULT_RETENTION_HOURS,
    build_prompt_with_attachments,
    cleanup_inbox,
    clear_inbox,
    download_event_attachments,
    extract_attachments,
    format_ack_summary,
    remove_files,
    send_outgoing_media,
    start_inbox_cleaner,
)

LOGGER = logging.getLogger("feishu_codex_bridge")

_processed_messages: "OrderedDict[str, float]" = OrderedDict()
_DEDUPE_TTL_SEC = 600

_MIN_NOTIFY_DOWNTIME_SEC = 15.0
_STATE_FILE = Path(__file__).resolve().parent.parent / ".bridge_state.json"

_last_chat_id: Optional[str] = None
_drop_started_at: Optional[float] = None
_reconnecting: bool = False
_warned_long_disconnect: bool = False
_LONG_DISCONNECT_WARN_SEC = 60.0

_CLEAR_CMDS = (
    "新会话",
    "新对话",
    "重置会话",
    "重置对话",
    "结束会话",
    "结束对话",
    "退出会话",
    "退出对话",
    "退出当前会话",
    "重新开始",
    "清空上下文",
    "清空会话",
    "清空对话",
    "/new",
    "/reset",
    "/clear",
)

_BEFORE_CMDS = (
    "/before",
    "上一个会话",
    "上一会话",
    "上一个对话",
    "上一对话",
    "回到上一个会话",
    "继续上一个会话",
    "恢复上一个会话",
    "恢复会话",
)

_BEFORE_PREFIX_RE = re.compile(r"^/before(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)

_SESSION_MAP_FILE = Path(__file__).resolve().parent.parent / ".feishu_sessions.json"
_SESSIONS_KEY = "sessions"
_SHARED_SESSION_KEY = "shared"
_SHARED_ACTIVE_KEY = "shared_active_at"

_PID_FILE = Path(__file__).resolve().parent.parent / ".bridge.pid"
_PID_LOCK_FH = None

_RUN_LOCK = threading.Lock()
_SESSION_FILE_LOCK = threading.Lock()


def set_instance(instance: str = "") -> None:
    """按实例名（如 'agy'）切换隔离的状态文件、pid 文件与会话文件路径。"""
    global _PID_FILE, _STATE_FILE, _SESSION_MAP_FILE
    suffix = f".{instance}" if instance else ""
    base = Path(__file__).resolve().parent.parent
    _PID_FILE = base / f".bridge{suffix}.pid"
    _STATE_FILE = base / f".bridge_state{suffix}.json"
    _SESSION_MAP_FILE = base / f".feishu_sessions{suffix}.json"


def _load_last_chat_id() -> Optional[str]:
    """读取最近聊天的 chat_id（持久化在本地状态文件）。"""
    try:
        data = json.loads(_STATE_FILE.read_text(encoding="utf-8"))
        return data.get("last_chat_id") or None
    except (OSError, json.JSONDecodeError):
        return None


def _remember_chat(chat_id: str) -> None:
    """记录最近聊天的 chat_id，用于连接状态通知。"""
    global _last_chat_id
    if not chat_id:
        return
    _last_chat_id = chat_id
    try:
        _STATE_FILE.write_text(
            json.dumps({"last_chat_id": chat_id}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        LOGGER.exception("保存最近会话失败")


def _send_notice(client: lark.Client, text: str) -> None:
    """向最近聊天的会话发送连接状态通知（无会话记录时跳过）。"""
    chat_id = _last_chat_id or _load_last_chat_id()
    if not chat_id:
        LOGGER.info("没有可通知的会话，跳过连接状态通知")
        return
    try:
        send_text(client, chat_id, text)
    except Exception:
        LOGGER.exception("发送连接状态通知失败")


def _notify_connection(client: lark.Client) -> None:
    """断线恢复后按需通知用户，避免消息悄悄丢失而不自知。"""
    downtime = time.monotonic() - _drop_started_at if _drop_started_at else 0.0
    secs = int(downtime)
    if secs < _MIN_NOTIFY_DOWNTIME_SEC:
        LOGGER.info("连接仅中断 %s 秒，不打扰用户", secs)
        return
    _send_notice(
        client,
        f"🔌 飞书连接刚恢复（中断约 {secs} 秒）。\n"
        "如果刚才发的消息没有收到回复，请重发一次。",
    )


def _warn_if_still_down(client: lark.Client) -> None:
    """断线超过 1 分钟仍未恢复时，主动提醒用户（只提醒一次）。"""
    time.sleep(_LONG_DISCONNECT_WARN_SEC)
    global _warned_long_disconnect
    if _reconnecting and not _warned_long_disconnect:
        _warned_long_disconnect = True
        _send_notice(
            client,
            "⚠️ 飞书连接已断开超过 1 分钟，正在自动重连…\n"
            "如果刚发了消息，可能没收到；恢复后我会通知你。",
        )



def _mark_processed(message_id: str) -> bool:
    """记录消息 ID；返回 True 表示该消息已处理过（重复投递）。"""
    now = time.time()
    while _processed_messages and next(iter(_processed_messages.values())) < now - _DEDUPE_TTL_SEC:
        _processed_messages.popitem(last=False)
    if message_id in _processed_messages:
        return True
    _processed_messages[message_id] = now
    return False


def _load_session_map() -> dict:
    """读取会话映射文件（缺失/损坏 → 空 dict）。"""
    try:
        data = json.loads(_SESSION_MAP_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    return data if isinstance(data, dict) else {}


def _save_session_map(data: dict) -> None:
    tmp = _SESSION_MAP_FILE.with_name(f"{_SESSION_MAP_FILE.name}.tmp.{os.getpid()}")
    try:
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp, _SESSION_MAP_FILE)
    except OSError:
        LOGGER.exception("保存会话映射失败")
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _clean_session_title(text: Optional[str], max_len: int = 40) -> str:
    """把消息正文整理成单行简短摘要，用于 /before 提示。"""
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    if not cleaned:
        return ""
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1] + "…"
    return cleaned


def _make_session_ref(
    backend: Backend,
    sid: Optional[str],
    active_at: Optional[float] = None,
    title: Optional[str] = None,
) -> Optional[dict]:
    """把合法会话元信息规范化为单条引用字典；无效 id 返回 None。"""
    sid_str = str(sid or "").strip()
    if not sid_str or not backend.looks_like(sid_str):
        return None
    item: dict = {"id": sid_str}
    if active_at is not None:
        item["active_at"] = active_at
    cleaned_title = _clean_session_title(title)
    if cleaned_title:
        item["title"] = cleaned_title
    return item


def _normalize_previous(entry: object, backend: Backend) -> Optional[dict]:
    """读取后端分区里的「上一个会话」（仅保留最近 1 条，兼容旧 history 字段迁移）。"""
    if not isinstance(entry, dict):
        return None
    raw = entry.get("previous")
    if isinstance(raw, str):
        return _make_session_ref(backend, raw)
    if isinstance(raw, dict):
        return _make_session_ref(
            backend, raw.get("id"), raw.get("active_at"), raw.get("title")
        )
    # 兼容从旧版 history 列表平滑迁移：只取最近 1 条合法会话
    legacy_history = entry.get("history")
    if isinstance(legacy_history, list):
        for item in reversed(legacy_history):
            if isinstance(item, str):
                ref = _make_session_ref(backend, item)
            elif isinstance(item, dict):
                ref = _make_session_ref(
                    backend, item.get("id"), item.get("active_at"), item.get("title")
                )
            else:
                ref = None
            if ref is not None:
                return ref
    return None


def _format_session_entry(
    sid: str,
    active_at: Optional[float],
    title: Optional[str],
    previous: Optional[dict],
) -> dict:
    """构造单后端的会话映射条目（仅保存当前会话与最近 1 个上一个会话）。"""
    entry: dict = {"id": sid, "active_at": active_at}
    cleaned_title = _clean_session_title(title)
    if cleaned_title:
        entry["title"] = cleaned_title
    if previous and previous.get("id") and previous.get("id") != sid:
        entry["previous"] = previous
    return entry


def _format_session_hint(
    sid: str,
    active_at: Optional[float] = None,
    title: Optional[str] = None,
) -> str:
    """把会话元信息格式化为飞书可读提示。"""
    short_id = sid if len(sid) <= 24 else f"{sid[:8]}…"
    time_part = ""
    if active_at is not None:
        try:
            time_part = f"（{datetime.fromtimestamp(float(active_at)).strftime('%m-%d %H:%M')}）"
        except (TypeError, ValueError, OSError):
            time_part = ""
    lines = [f"• 会话 ID：{short_id}{time_part}"]
    cleaned_title = _clean_session_title(title)
    if cleaned_title:
        lines.append(f"• 最近消息：{cleaned_title}")
    return "\n".join(lines)


def _migrate_legacy_map(data: dict) -> dict:
    """旧版 flat 格式（shared/shared_active_at）→ 按后端分区的新格式。

    按各后端的 id 格式把旧共用 id 归入对应分区（例如
    ``session-feishu-xxx`` 归 dsh 分区，UUID 归 claude 分区）；无法识别
    则丢弃该 id（等同新会话）。已有 ``sessions`` 键则原样返回。
    """
    if _SESSIONS_KEY in data:
        return data
    sessions: dict = {}
    sid = data.get(_SHARED_SESSION_KEY)
    if sid:
        for backend in BACKENDS.values():
            if backend.looks_like(str(sid)):
                sessions[backend.name] = {
                    "id": str(sid),
                    "active_at": data.get(_SHARED_ACTIVE_KEY),
                }
                break
    return {_SESSIONS_KEY: sessions}


def _shared_session_id(
    backend: Backend,
    idle_timeout_sec: Optional[float] = None,
    *,
    on_rotate: Optional[Callable[[], None]] = None,
    title: Optional[str] = None,
) -> str:
    """读取（或创建）当前后端共用的固定会话 id。

    idle_timeout_sec 非空时：距上次消息超过该时长 → 把旧会话记为 previous
    并自动轮换到全新会话 id（旧会话结束，并触发 on_rotate 回调清理临时附件）；
    未超时 → 沿用并刷新 active_at。为 None 则永不因空闲轮换（只有「新会话」
    命令强制重置）。分区内格式不符当前后端的脏数据视为无效并重建。调用方需
    持有 _RUN_LOCK（同一会话不能并发写）。
    """
    rotated = False
    with _SESSION_FILE_LOCK:
        data = _migrate_legacy_map(_load_session_map())
        sessions = data.setdefault(_SESSIONS_KEY, {})
        now = time.time()
        entry = sessions.get(backend.name)
        sid = None
        last = None
        old_title = ""
        previous: Optional[dict] = None
        if isinstance(entry, dict):
            sid = entry.get("id")
            last = entry.get("active_at")
            old_title = _clean_session_title(entry.get("title"))
            previous = _normalize_previous(entry, backend)
        if sid and not backend.looks_like(str(sid)):
            LOGGER.warning("会话 id %r 不符合 %s 后端格式，视为无效并重建", sid, backend.name)
            sid = None
            old_title = ""
        if sid and idle_timeout_sec and last is not None:
            try:
                idle = now - float(last)
            except (TypeError, ValueError):
                idle = 0.0
            if idle > idle_timeout_sec:
                LOGGER.info("会话空闲 %.0f 秒（>%.0f），自动开启新会话", idle, idle_timeout_sec)
                previous = _make_session_ref(backend, str(sid), last, old_title) or previous
                sid = None
                old_title = ""
                rotated = True
        if not sid:
            sid = backend.new_session_id()
            cur_title = _clean_session_title(title)
        else:
            cur_title = _clean_session_title(title) or old_title
        sessions[backend.name] = _format_session_entry(sid, now, cur_title, previous)
        _save_session_map(data)
    if rotated and on_rotate is not None:
        try:
            on_rotate()
        except Exception:
            LOGGER.exception("会话轮换回调执行失败")
    return sid


def _update_session_id(backend: Backend, sid: str) -> None:
    """后端回传真实会话 id 时更新映射，同时保留 previous 与标题。"""
    sid_str = str(sid or "").strip()
    if not sid_str:
        return
    with _SESSION_FILE_LOCK:
        data = _migrate_legacy_map(_load_session_map())
        sessions = data.setdefault(_SESSIONS_KEY, {})
        entry = sessions.get(backend.name)
        old_sid = None
        old_active = None
        old_title = ""
        previous: Optional[dict] = None
        if isinstance(entry, dict):
            old_sid = entry.get("id")
            old_active = entry.get("active_at")
            old_title = _clean_session_title(entry.get("title"))
            previous = _normalize_previous(entry, backend)
        if old_sid == sid_str:
            return
        old_ref = _make_session_ref(backend, old_sid, old_active, old_title)
        if old_ref is not None:
            previous = old_ref
        if previous and previous.get("id") == sid_str:
            previous = None
        sessions[backend.name] = _format_session_entry(
            sid_str, time.time(), old_title, previous
        )
        _save_session_map(data)


def _reset_shared_session(backend: Backend) -> None:
    """重置当前后端的共用会话映射（把当前会话记为 previous）；其它后端分区保留。

    旧会话文件（claude 在 ~/.claude/projects，dsh 在 ~/.dsh/sessions）
    由各自侧管理，桥接层不删任何会话文件。
    """
    with _SESSION_FILE_LOCK:
        data = _migrate_legacy_map(_load_session_map())
        sessions = data.setdefault(_SESSIONS_KEY, {})
        entry = sessions.get(backend.name)
        previous: Optional[dict] = None
        if isinstance(entry, dict):
            previous = _normalize_previous(entry, backend)
            old_ref = _make_session_ref(
                backend, entry.get("id"), entry.get("active_at"), entry.get("title")
            )
            if old_ref is not None:
                previous = old_ref
        if previous is not None:
            sessions[backend.name] = _format_session_entry("", None, "", previous)
        else:
            sessions.pop(backend.name, None)
        data[_SESSIONS_KEY] = sessions
        _save_session_map(data)


def _restore_previous_session(
    backend: Backend,
    idle_timeout_sec: Optional[float] = None,
) -> Optional[dict]:
    """在当前会话与上一个会话之间轮换切换。

    两种场景自动适配：
    1. 当前会话已超过 idle_timeout_sec（惰性过期，尚未真正轮换）：
       当前会话本身即「刚结束的上一个会话」，刷新其 active_at 重新激活；
    2. 否则把当前会话与 previous 互换（再次发 /before 可切回原会话）。
    返回包含 id / active_at / title / mode 的字典；无可恢复会话时返回 None。
    """
    with _SESSION_FILE_LOCK:
        data = _migrate_legacy_map(_load_session_map())
        sessions = data.setdefault(_SESSIONS_KEY, {})
        entry = sessions.get(backend.name)
        if not isinstance(entry, dict):
            return None
        cur_sid = str(entry.get("id") or "").strip()
        cur_active = entry.get("active_at")
        cur_title = _clean_session_title(entry.get("title"))
        previous = _normalize_previous(entry, backend)
        now = time.time()

        if cur_sid and not backend.looks_like(cur_sid):
            cur_sid = ""

        # 场景 1：当前会话已因空闲超时在逻辑上结束 → 重新激活它
        if cur_sid and idle_timeout_sec and cur_active is not None:
            try:
                idle = now - float(cur_active)
            except (TypeError, ValueError):
                idle = 0.0
            if idle > idle_timeout_sec:
                sessions[backend.name] = _format_session_entry(
                    cur_sid, now, cur_title, previous
                )
                _save_session_map(data)
                return {
                    "id": cur_sid,
                    "active_at": cur_active,
                    "title": cur_title,
                    "mode": "reactivated",
                }

        # 场景 2：当前会话与 previous 互换（仅在最近两个会话之间轮换）
        if previous is None or previous["id"] == cur_sid:
            return None
        next_previous = _make_session_ref(backend, cur_sid, cur_active, cur_title)
        prev_sid = previous["id"]
        prev_active = previous.get("active_at")
        prev_title = _clean_session_title(previous.get("title"))
        sessions[backend.name] = _format_session_entry(
            prev_sid, now, prev_title, next_previous
        )
        _save_session_map(data)
        return {
            "id": prev_sid,
            "active_at": prev_active,
            "title": prev_title,
            "mode": "restored",
        }


def _media_settings(config: dict) -> dict:
    """读取图片/文件收发与自动清理配置项（全部有安全默认值）。"""
    return {
        "retention_hours": float(config.get("media_retention_hours", DEFAULT_RETENTION_HOURS)),
        "max_inbox_mb": float(config.get("media_max_inbox_mb", DEFAULT_MAX_INBOX_MB)),
        "max_download_mb": float(config.get("media_max_download_mb", DEFAULT_MAX_DOWNLOAD_MB)),
        "max_send_per_reply": int(config.get("media_max_send_per_reply", DEFAULT_MAX_SEND_PER_REPLY)),
        "auto_send": bool(config.get("media_auto_send", True)),
    }


def _parse_before_command(prompt: str) -> tuple[bool, str]:
    """解析 /before 及中文别名命令，返回 (是否命中, 附带的续聊正文)。"""
    stripped = (prompt or "").strip()
    if not stripped:
        return False, ""
    if stripped.lower() in _BEFORE_CMDS:
        return True, ""
    m = _BEFORE_PREFIX_RE.match(stripped)
    if m:
        return True, (m.group(1) or "").strip()
    return False, ""


def _format_before_reply(
    restored: Optional[dict],
    *,
    has_follow_up: bool = False,
) -> str:
    """生成 /before 命令的飞书反馈文案。"""
    if restored is None:
        if has_follow_up:
            return "ℹ️ 当前没有可切换的上一个会话记录，本次消息未发送。"
        return "ℹ️ 当前没有可切换的上一个会话记录。"
    header = (
        "🔄 已恢复上一个会话（此前因空闲超时已结束，现已重新激活）："
        if restored.get("mode") == "reactivated"
        else "🔄 已切回上一个会话："
    )
    details = _format_session_hint(
        restored["id"], restored.get("active_at"), restored.get("title")
    )
    footer = (
        "正在该会话上下文中继续处理你的消息…"
        if has_follow_up
        else "接下来的消息将继续该会话上下文。"
    )
    return f"{header}\n{details}\n{footer}"


def handle_commands(
    prompt: str,
    backend: Backend,
    workdir: Optional[str] = None,
    idle_timeout_sec: Optional[float] = None,
) -> Optional[str]:
    """处理会话管理命令；返回回复文本，非命令消息返回 None。

    - 「新会话」/ `/new`：把当前会话记为上一个会话并清空当前会话映射，同时
      清空该工作区的飞书临时附件缓存，下次对话走全新上下文；旧会话文件由
      各自后端侧保留，桥接层不删任何会话。
    - `/before` / 「上一个会话」：在当前会话与上一个会话之间轮换切换（若当前
      会话已空闲超时尚未轮换，则先重新激活），后续消息继续对应会话上下文。
    """
    prompt = prompt.strip()
    if prompt.lower() in _CLEAR_CMDS:
        _reset_shared_session(backend)
        if workdir:
            clear_inbox(workdir)
        return "🆕 已开启新会话：下次对话将使用全新上下文。"
    is_before, rest = _parse_before_command(prompt)
    if is_before and not rest:
        restored = _restore_previous_session(
            backend, idle_timeout_sec=idle_timeout_sec
        )
        return _format_before_reply(restored)
    return None


def handle_message(event: P2ImMessageReceiveV1, config: dict, client: lark.Client) -> None:
    chat_id = event.event.message.chat_id or ""
    text = extract_text(event)
    attachments = extract_attachments(event)
    if not text and not attachments:
        # 曾经这里直接 return，导致空/不支持消息静默丢失、用户以为机器人挂了
        msg_type = str(getattr(event.event.message, "message_type", "") or "unknown")
        LOGGER.warning(
            "消息无可读内容，已忽略: message_id=%s type=%s",
            getattr(event.event.message, "message_id", ""),
            msg_type,
        )
        send_text(
            client,
            chat_id,
            f"⚠️ 这条消息里没有可读文字或支持的图片/文件（类型：{msg_type}）。\n"
            "目前支持纯文字、富文本、图片和文件（含 PDF/Office）；语音等请转成文字再发。",
        )
        return
    if not is_allowed(event, config):
        send_text(client, chat_id, "❌ 你没有权限使用此机器人。")
        return
    _remember_chat(chat_id)

    backend = get_backend(config)
    open_id = open_id_of(event)
    workdir = config.get("workdir", "")

    # 默认永不因空闲自动轮换（session_idle_timeout_min 配置 > 0 时才按
    # 分钟数空闲轮换）；只有「新会话」等命令才强制轮换全新上下文。
    idle_min = float(config.get("session_idle_timeout_min", 0) or 0)
    idle_sec = idle_min * 60 if idle_min > 0 else None

    if not attachments:
        command_reply = handle_commands(
            text, backend, workdir=workdir, idle_timeout_sec=idle_sec
        )
        if command_reply is not None:
            LOGGER.info("命令处理: open_id=%s 命令=%s", open_id, text.strip()[:50])
            send_text(client, chat_id, command_reply)
            return

    is_before, follow_up = _parse_before_command(text)
    if is_before and (follow_up or attachments):
        restored = _restore_previous_session(backend, idle_timeout_sec=idle_sec)
        send_text(client, chat_id, _format_before_reply(restored, has_follow_up=True))
        if restored is None:
            return
        LOGGER.info(
            "命令处理: open_id=%s 命令=/before(续聊) target=%s",
            open_id,
            restored["id"],
        )
        text = follow_up

    media_cfg = _media_settings(config)
    downloaded = []
    download_errors: list[str] = []
    if attachments:
        if workdir:
            cleanup_inbox(
                workdir,
                max_age_hours=media_cfg["retention_hours"],
                max_total_mb=media_cfg["max_inbox_mb"],
            )
        downloaded, download_errors = download_event_attachments(
            client,
            event,
            attachments,
            workdir or ".",
            max_download_mb=media_cfg["max_download_mb"],
        )
        if not downloaded and not text:
            err_detail = download_errors[0] if download_errors else "未知错误"
            send_text(
                client,
                chat_id,
                f"❌ 附件下载失败：{err_detail}\n"
                "（如提示权限不足，请在飞书开放平台为机器人开通 im:resource 权限并发布新版本。）",
            )
            return
        prompt = build_prompt_with_attachments(text, downloaded, download_errors)
        ack_summary = format_ack_summary(text, downloaded)
    else:
        prompt = text
        ack_summary = text[:500]

    send_text(client, chat_id, f"🧠 收到指令，{backend.label} 开始处理：\n{ack_summary}")

    def _send_progress(msg: str) -> None:
        try:
            send_text(client, chat_id, msg)
        except Exception:
            LOGGER.exception("发送过程提示失败")

    # 所有消息共用同一会话，串行执行避免并发写入互相覆盖上下文。
    def _on_session_id(sid: str) -> None:
        _update_session_id(backend, sid)

    downloaded_paths = [d.path for d in downloaded]

    def _on_session_rotate() -> None:
        if workdir:
            clear_inbox(workdir, keep_paths=downloaded_paths)

    with _RUN_LOCK:
        try:
            result = run_task(
                backend,
                config,
                prompt,
                workdir=workdir,
                timeout=int(config.get("task_timeout_sec", 300)),
                on_progress=_send_progress,
                progress_interval=float(config.get("progress_interval_sec", 10)),
                session_id=_shared_session_id(
                    backend,
                    idle_timeout_sec=idle_sec,
                    on_rotate=_on_session_rotate,
                    title=text or ack_summary,
                ),
                on_session_id=_on_session_id,
            )
        finally:
            if downloaded_paths:
                if media_cfg["retention_hours"] <= 0:
                    remove_files(downloaded_paths, workdir=workdir)
                elif workdir:
                    cleanup_inbox(
                        workdir,
                        max_age_hours=media_cfg["retention_hours"],
                        max_total_mb=media_cfg["max_inbox_mb"],
                        keep_paths=downloaded_paths,
                    )

    send_card(
        client,
        chat_id,
        result,
        title=f"🤖 {backend.label} 执行结果",
        open_id=open_id,
        config=config,
    )

    if media_cfg["auto_send"]:
        _, media_errors = send_outgoing_media(
            client,
            chat_id,
            result,
            workdir=workdir,
            exclude_paths=downloaded_paths,
            max_items=media_cfg["max_send_per_reply"],
        )
        if media_errors:
            send_text(
                client,
                chat_id,
                "⚠️ 部分图片/文件回传失败：\n"
                + "\n".join(f"- {err}" for err in media_errors[:3])
                + "\n（如提示权限不足，请在飞书开放平台开通 im:resource 权限并发布新版本。）",
            )


def _toast_response(toast_type: str, content: str) -> P2CardActionTriggerResponse:
    """构造飞书卡片回调 toast 响应。"""
    return P2CardActionTriggerResponse(
        {"toast": {"type": toast_type, "content": content}}
    )


def handle_card_action(
    event: P2CardActionTrigger, config: dict, client: lark.Client
) -> P2CardActionTriggerResponse:
    """处理消息卡片底部按钮回传事件（card.action.trigger）。

    同步完成毫秒级会话状态更新并立即返回 toast，避免触发飞书 3 秒回调超时；
    附件清理与状态回执卡片放入后台线程异步发送。
    """
    ev = getattr(event, "event", None)
    operator = getattr(ev, "operator", None)
    context = getattr(ev, "context", None)
    action = getattr(ev, "action", None)

    open_id = str(getattr(operator, "open_id", "") or "")
    chat_id = str(getattr(context, "open_chat_id", "") or "")
    if not is_allowed_ids(open_id, chat_id, config):
        return _toast_response("error", "你没有权限操作此机器人")
    if chat_id:
        _remember_chat(chat_id)

    action_value = getattr(action, "value", None)
    cmd = ""
    if isinstance(action_value, dict):
        cmd = str(action_value.get("cmd") or "").strip().lower()

    backend = get_backend(config)
    workdir = config.get("workdir", "")
    idle_min = float(config.get("session_idle_timeout_min", 0) or 0)
    idle_sec = idle_min * 60 if idle_min > 0 else None

    if cmd in _CLEAR_CMDS:
        _reset_shared_session(backend)
        LOGGER.info("卡片按钮命令: open_id=%s cmd=%s", open_id, cmd)

        def _after_new() -> None:
            if workdir:
                try:
                    clear_inbox(workdir)
                except Exception:
                    LOGGER.exception("清理附件缓存失败")
            if chat_id:
                try:
                    send_action_card(
                        client,
                        chat_id,
                        "🆕 已开启新会话：下次对话将使用全新上下文。",
                        include_new=False,
                        include_before=True,
                    )
                except Exception:
                    LOGGER.exception("发送新会话确认卡片失败")

        threading.Thread(target=_after_new, daemon=True).start()
        return _toast_response("success", "已开启新会话")

    if cmd in _BEFORE_CMDS:
        restored = _restore_previous_session(backend, idle_timeout_sec=idle_sec)
        if restored is None:
            LOGGER.info("卡片按钮命令: open_id=%s cmd=%s 无可恢复会话", open_id, cmd)
            return _toast_response("warning", "当前没有可切换的上一个会话记录")

        LOGGER.info(
            "卡片按钮命令: open_id=%s cmd=%s target=%s mode=%s",
            open_id,
            cmd,
            restored["id"],
            restored.get("mode"),
        )
        reply_text = _format_before_reply(restored)

        def _after_before() -> None:
            if chat_id:
                try:
                    send_action_card(
                        client,
                        chat_id,
                        reply_text,
                        include_new=True,
                        include_before=True,
                    )
                except Exception:
                    LOGGER.exception("发送会话切换确认卡片失败")

        threading.Thread(target=_after_before, daemon=True).start()
        toast_msg = (
            "已重新激活上一个会话"
            if restored.get("mode") == "reactivated"
            else "已切回上一个会话"
        )
        return _toast_response("success", toast_msg)

    LOGGER.warning("收到未知卡片按钮指令: open_id=%s value=%r", open_id, action_value)
    return _toast_response("warning", "不支持的操作")


def make_card_action_handler(config: dict, client: lark.Client):
    """构造飞书 card.action.trigger 回调分发函数（含幂等去重与异常兜底）。"""
    def on_card_action(event: P2CardActionTrigger) -> P2CardActionTriggerResponse:
        header = getattr(event, "header", None)
        event_id = str(getattr(header, "event_id", "") or "")
        if event_id and _mark_processed(f"card:{event_id}"):
            LOGGER.info("跳过重复卡片回调: event_id=%s", event_id)
            return _toast_response("info", "操作已处理")
        try:
            return handle_card_action(event, config, client)
        except Exception:
            LOGGER.exception("处理卡片按钮回调失败")
            return _toast_response("error", "操作失败，请稍后重试")

    return on_card_action


def make_handler(config: dict, client: lark.Client):
    def on_event(event: P2ImMessageReceiveV1):
        message_id = event.event.message.message_id
        if _mark_processed(message_id):
            LOGGER.info("跳过重复投递: message_id=%s", message_id)
            return
        LOGGER.info("收到消息: message_id=%s", message_id)
        threading.Thread(
            target=_safe_handle, args=(event, config, client), daemon=True
        ).start()

    return on_event


def _safe_handle(event: P2ImMessageReceiveV1, config: dict, client: lark.Client) -> None:
    """后台线程处理消息，让事件确认立即返回，避免飞书重试导致重复执行。"""
    try:
        handle_message(event, config, client)
    except Exception as exc:
        LOGGER.exception("处理消息失败")
        try:
            send_text(client, event.event.message.chat_id, f"❌ 桥接服务出错：{exc}")
        except Exception:
            LOGGER.exception("发送错误提示失败")


def _acquire_single_instance() -> None:
    """单实例保护：flock 原子锁 + pidfile，防止误起多个桥接进程。

    锁随进程持有（fd 保存在 _PID_LOCK_FH），第二个进程拿不到锁即退出，
    无 TOCTOU 竞态。
    """
    global _PID_LOCK_FH
    try:
        fh = open(_PID_FILE, "a+", encoding="utf-8")
    except OSError:
        return
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        LOGGER.error("另一个桥接进程已在运行，拒绝重复启动")
        raise SystemExit(1)
    _PID_LOCK_FH = fh  # 保持引用，锁随进程生命周期持有
    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()


def main(cli_args: Optional[list[str]] = None) -> None:
    from .config import get_config_path, get_instance_name
    config_path = get_config_path(cli_args)
    config = load_config(config_path)
    instance = get_instance_name(config, config_path)
    set_instance(instance)
    setup_logging(config, instance=instance)
    _acquire_single_instance()
    LOGGER.info(
        "飞书桥接服务启动: instance=%s app_id=%s backend=%s config=%s",
        instance or "(default)",
        config["app_id"],
        config.get("backend"),
        config_path.name,
    )
    client = build_lark_client(config)
    workdir = config.get("workdir")
    if workdir:
        media_cfg = _media_settings(config)
        cleanup_inbox(
            workdir,
            max_age_hours=media_cfg["retention_hours"],
            max_total_mb=media_cfg["max_inbox_mb"],
        )
        start_inbox_cleaner(
            workdir,
            max_age_hours=media_cfg["retention_hours"],
            max_total_mb=media_cfg["max_inbox_mb"],
        )

    def _on_reconnecting() -> None:
        global _drop_started_at, _reconnecting, _warned_long_disconnect
        _drop_started_at = time.monotonic()
        _reconnecting = True
        _warned_long_disconnect = False
        LOGGER.warning("飞书连接断开，开始自动重连")
        threading.Thread(
            target=_warn_if_still_down, args=(client,), daemon=True
        ).start()

    def _on_reconnected() -> None:
        global _reconnecting
        _reconnecting = False
        LOGGER.info("飞书连接已恢复")
        try:
            threading.Thread(
                target=_notify_connection, args=(client,), daemon=True
            ).start()
        except Exception:
            LOGGER.exception("连接恢复通知失败")

    handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(make_handler(config, client))
        .register_p2_card_action_trigger(make_card_action_handler(config, client))
        .build()
    )
    ws_client = WSClient(
        app_id=config["app_id"],
        app_secret=config["app_secret"],
        event_handler=handler,
    )
    ws_client.on_reconnecting = _on_reconnecting
    ws_client.on_reconnected = _on_reconnected
    if _load_last_chat_id():
        def _send_startup_notice() -> None:
            chat_id = _last_chat_id or _load_last_chat_id()
            if not chat_id:
                return
            try:
                if config.get("card_session_actions"):
                    send_action_card(client, chat_id, "✅ 桥接服务已启动，正在连接飞书…")
                else:
                    send_text(client, chat_id, "✅ 桥接服务已启动，正在连接飞书…")
            except Exception:
                LOGGER.exception("发送启动通知失败")

        threading.Thread(target=_send_startup_notice, daemon=True).start()
    ws_client.start()
