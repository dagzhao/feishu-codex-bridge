"""飞书消息处理主逻辑与长连接服务入口。"""

import fcntl
import json
import logging
import os
import re
import threading
import time
import uuid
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

from .agy import select_active_model
from .backend import BACKENDS, Backend, get_backend, run_task
from .config import load_config, setup_logging
from .direct_commands import is_direct_command, run_direct_command
from .feishu import (
    DEFAULT_DOC_BUTTON_THRESHOLD,
    DEFAULT_DOC_THRESHOLD,
    _extract_doc_title,
    _format_duration_tag,
    add_reaction,
    build_cancel_queue_column,
    build_card_header,
    build_lark_client,
    build_retry_task_column,
    build_safe_doc_summary,
    build_session_action_elements,
    create_feishu_doc,
    delete_reaction,
    extract_text,
    is_allowed,
    is_allowed_ids,
    open_id_of,
    patch_interactive_card,
    push_follow_up,
    send_action_card,
    send_card,
    send_doc_card,
    send_text,
    short_model_name,
    update_cardkit_card,
    update_cardkit_settings,
)
from .media import (
    DEFAULT_MAX_DOWNLOAD_MB,
    DEFAULT_MAX_INBOX_MB,
    DEFAULT_MAX_SEND_PER_REPLY,
    DEFAULT_RETENTION_HOURS,
    build_prompt_with_attachments,
    cleanup_inbox,
    cleanup_outbox_paths,
    clear_inbox,
    download_event_attachments,
    extract_attachments,
    extract_outgoing_media,
    format_ack_summary,
    remove_files,
    send_image_by_key,
    send_outgoing_media,
    start_inbox_cleaner,
    upload_outgoing_images_for_card,
)
from .streaming import TaskStreamSession

LOGGER = logging.getLogger("feishu_codex_bridge")

_processed_messages: "OrderedDict[str, float]" = OrderedDict()
_DEDUPE_TTL_SEC = 600

_MIN_NOTIFY_DOWNTIME_SEC = 15.0
_STATE_FILE = Path(__file__).resolve().parent.parent / ".bridge_state.json"

_last_chat_id: Optional[str] = None
_last_chat_persisted: Optional[tuple[Path, str]] = None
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

_STOP_CMDS = (
    "/stop",
    "停止任务",
    "取消任务",
    "中止任务",
    "停止当前任务",
)

_STATUS_CMDS = (
    "/status",
    "任务状态",
    "当前状态",
    "查看状态",
)

_BEFORE_PREFIX_RE = re.compile(r"^/before(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_EXPLICIT_SEND_RE = re.compile(
    r"(?:发(?:给|送|我|一下|下|过来|出来|一个)|传(?:给|送|我|一下|下|过来|一个)|"
    r"分享|send\s+(?:me|the|this|that|it)|share\s+(?:the|this|that|it))",
    re.IGNORECASE,
)

_SESSION_MAP_FILE = Path(__file__).resolve().parent.parent / ".feishu_sessions.json"
_SESSIONS_KEY = "sessions"
_SHARED_SESSION_KEY = "shared"
_SHARED_ACTIVE_KEY = "shared_active_at"
_MAX_PREVIOUS_SESSIONS = 10

_PID_FILE = Path(__file__).resolve().parent.parent / ".bridge.pid"
_PID_LOCK_FH = None

_RUN_LOCK = threading.Lock()
_SESSION_FILE_LOCK = threading.Lock()
_STATE_FILE_LOCK = threading.Lock()
_TASK_STATE_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()

# 当前运行中的任务与排队中的任务（支持免锁 /status、/stop 与排队透明可视化）
_active_task: Optional[dict] = None
_queued_tasks: "OrderedDict[str, dict]" = OrderedDict()

# 按需「转存云文档」与重启自愈「重试原指令」的轻量 LRU 缓存
_DOC_CACHE: "OrderedDict[str, dict]" = OrderedDict()
_RETRY_CACHE: "OrderedDict[str, dict]" = OrderedDict()
_MAX_CACHE_ITEMS = 20


def set_instance(instance: str = "") -> None:
    """按实例名（如 'agy'）切换隔离的状态文件、pid 文件与会话文件路径。"""
    global _PID_FILE, _STATE_FILE, _SESSION_MAP_FILE
    suffix = f".{instance}" if instance else ""
    base = Path(__file__).resolve().parent.parent
    _PID_FILE = base / f".bridge{suffix}.pid"
    _STATE_FILE = base / f".bridge_state{suffix}.json"
    _SESSION_MAP_FILE = base / f".feishu_sessions{suffix}.json"


def _load_bridge_state() -> dict:
    """读取本地状态文件（兼容仅含 last_chat_id 的旧格式）。"""
    with _STATE_FILE_LOCK:
        try:
            data = json.loads(_STATE_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}


def _save_bridge_state(data: dict) -> None:
    with _STATE_FILE_LOCK:
        tmp = _STATE_FILE.with_name(f"{_STATE_FILE.name}.tmp.{os.getpid()}")
        try:
            tmp.write_text(
                json.dumps(data, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp, _STATE_FILE)
        except OSError:
            LOGGER.exception("保存桥接状态失败")
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def _load_last_chat_id() -> Optional[str]:
    """读取最近聊天的 chat_id（持久化在本地状态文件）。"""
    return _load_bridge_state().get("last_chat_id") or None


def _remember_chat(chat_id: str) -> None:
    """记录最近聊天的 chat_id，用于连接状态通知（同一状态文件与 chat_id 跳过重复磁盘读写）。"""
    global _last_chat_id, _last_chat_persisted
    if not chat_id:
        return
    _last_chat_id = chat_id
    state_key = (_STATE_FILE, chat_id)
    if _last_chat_persisted == state_key and _STATE_FILE.exists():
        return
    data = _load_bridge_state()
    if data.get("last_chat_id") != chat_id:
        data["last_chat_id"] = chat_id
        _save_bridge_state(data)
    _last_chat_persisted = state_key


def _save_active_card_state(
    chat_id: str,
    message_id: Optional[str],
    card_id: Optional[str],
    prompt: str,
    open_id: str = "",
) -> None:
    """持久化当前运行中任务的卡片信息，供服务重启时自动自愈，消灭僵尸处理中卡片。"""
    if not chat_id or (not message_id and not card_id):
        return
    data = _load_bridge_state()
    data["last_chat_id"] = chat_id
    data["active_card"] = {
        "chat_id": chat_id,
        "message_id": message_id or "",
        "card_id": card_id or "",
        "prompt": prompt[:2000],
        "open_id": open_id,
        "started_at": time.time(),
    }
    _save_bridge_state(data)


def _clear_active_card_state() -> None:
    data = _load_bridge_state()
    if "active_card" in data:
        data.pop("active_card", None)
        _save_bridge_state(data)


def _cache_doc_payload(title: str, text: str, open_id: str) -> str:
    key = uuid.uuid4().hex[:10]
    with _CACHE_LOCK:
        _DOC_CACHE[key] = {"title": title, "text": text, "open_id": open_id}
        while len(_DOC_CACHE) > _MAX_CACHE_ITEMS:
            _DOC_CACHE.popitem(last=False)
    return key


def _get_doc_payload(key: str) -> Optional[dict]:
    with _CACHE_LOCK:
        item = _DOC_CACHE.get(key)
        return dict(item) if item else None


def _cache_retry_payload(prompt: str, chat_id: str, open_id: str) -> str:
    key = uuid.uuid4().hex[:10]
    with _CACHE_LOCK:
        _RETRY_CACHE[key] = {"prompt": prompt, "chat_id": chat_id, "open_id": open_id}
        while len(_RETRY_CACHE) > _MAX_CACHE_ITEMS:
            _RETRY_CACHE.popitem(last=False)
    return key


def _get_retry_payload(key: str) -> Optional[dict]:
    with _CACHE_LOCK:
        item = _RETRY_CACHE.get(key)
        return dict(item) if item else None


def _recover_orphaned_card(client: lark.Client) -> None:
    """启动自愈：若上次进程重启/崩溃时留有运行中卡片，将其更新为中断态并附重试按钮。"""
    data = _load_bridge_state()
    orphan = data.get("active_card")
    if not isinstance(orphan, dict):
        return
    chat_id = str(orphan.get("chat_id") or "")
    message_id = str(orphan.get("message_id") or "")
    card_id = str(orphan.get("card_id") or "")
    prompt = str(orphan.get("prompt") or "").strip()
    open_id = str(orphan.get("open_id") or "")
    _clear_active_card_state()

    extra_cols = []
    if prompt and chat_id:
        retry_key = _cache_retry_payload(prompt, chat_id, open_id)
        extra_cols.append(build_retry_task_column(retry_key))

    preview = _clean_session_title(prompt, max_len=40)
    md = "⚠️ **桥接服务已重启，该任务已中断。**"
    if preview:
        md += f"\n\n> 原指令：{preview}"
    md += "\n\n点击下方按钮可重新执行原指令，或直接发送新消息。"
    card = {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": "fill", "streaming_mode": False},
        "header": build_card_header("⚠️ 任务已中断", template="orange"),
        "body": {
            "elements": [
                {"tag": "markdown", "content": md},
                *build_session_action_elements(include_new=False, extra_columns=extra_cols),
            ]
        },
    }
    try:
        updated = False
        if card_id:
            update_cardkit_settings(client, card_id, {"streaming_mode": False}, 9998)
            updated = update_cardkit_card(client, card_id, card, 9999)
        if not updated and message_id:
            patch_interactive_card(client, message_id, card)
    except Exception:
        LOGGER.exception("恢复中断卡片失败")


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
    with _CACHE_LOCK:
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


_PLACEHOLDER_TITLE_RE = re.compile(r"^\[[^\]]+\]$")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_HEADING_PREFIX_RE = re.compile(r"^\s*#{1,6}\s+")
_MD_QUOTE_PREFIX_RE = re.compile(r"^\s*(?:>\s*)+")
_MD_BULLET_PREFIX_RE = re.compile(r"^\s*[-*+•·]\s+")
_MD_ORDERED_LIST_RE = re.compile(r"^\s*\d+[.、)）]\s*")
_REPLY_SKIP_PREFIXES = ("❌", "⏱️", "⚠️", "✅ 处理完成")


def _clean_session_title(text: Optional[str], max_len: int = 40) -> str:
    """把消息正文整理成单行简短摘要，用于 /before 提示。"""
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    if not cleaned:
        return ""
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1] + "…"
    return cleaned


def _is_placeholder_title(title: Optional[str]) -> bool:
    """判断会话标题是否为空或纯附件占位（如 [图片 x1]）。"""
    cleaned = _clean_session_title(title)
    return not cleaned or bool(_PLACEHOLDER_TITLE_RE.match(cleaned))


def _extract_reply_summary(reply: Optional[str], max_len: int = 40) -> str:
    """当首轮无用户文字（如纯图片/文件）时，从 AI 回复的标题或首句提取会话摘要。"""
    text = (reply or "").strip()
    if not text:
        return ""
    non_empty_lines: list[str] = []
    in_code_block = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("```"):
            in_code_block = not in_code_block
            continue
        if in_code_block:
            continue
        if re.fullmatch(r"[-=*_|: ]+", line):
            continue
        non_empty_lines.append(line)
        if len(non_empty_lines) >= 8:
            break

    if not non_empty_lines:
        return ""

    # 优先取靠前的 Markdown 标题行，否则取首行正文
    candidate = next(
        (ln for ln in non_empty_lines[:5] if ln.startswith("#")),
        non_empty_lines[0],
    )
    if any(candidate.startswith(prefix) for prefix in _REPLY_SKIP_PREFIXES):
        return ""
    candidate = _MD_LINK_RE.sub(r"\1", candidate)
    prev = None
    while prev != candidate:
        prev = candidate
        candidate = _MD_QUOTE_PREFIX_RE.sub("", candidate)
        candidate = _MD_HEADING_PREFIX_RE.sub("", candidate)
        candidate = _MD_BULLET_PREFIX_RE.sub("", candidate)
        candidate = _MD_ORDERED_LIST_RE.sub("", candidate)
    candidate = candidate.replace("**", "").replace("__", "").replace("`", "")
    candidate = candidate.strip().rstrip("：: -—")
    return _clean_session_title(candidate, max_len=max_len)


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


def _session_time_key(item: dict) -> tuple[int, float]:
    """排序键：有合法时间戳的排在前面，按时间戳由新到旧排序。"""
    ts = item.get("active_at")
    if ts is None:
        return (0, 0.0)
    try:
        return (1, float(ts))
    except (TypeError, ValueError):
        return (0, 0.0)


def _effective_active_at(entry: object) -> Optional[float]:
    """计算用于空闲超时判定的活跃时间（取 active_at 与 switched_at 的较大值）。"""
    if not isinstance(entry, dict):
        return None
    vals: list[float] = []
    for key in ("active_at", "switched_at"):
        raw = entry.get(key)
        if raw is not None:
            try:
                vals.append(float(raw))
            except (TypeError, ValueError):
                pass
    return max(vals) if vals else None


def _parse_session_ref(item: object, backend: Backend) -> Optional[dict]:
    """把原始会话项（str 或 dict）解析为合法引用字典。"""
    if isinstance(item, str):
        return _make_session_ref(backend, item)
    if isinstance(item, dict):
        return _make_session_ref(
            backend, item.get("id"), item.get("active_at"), item.get("title")
        )
    return None


def _sort_previous_by_time(
    items: list[dict], *, exclude_id: str = ""
) -> list[dict]:
    """去重、排除当前会话，按时间由新到旧保留最多 _MAX_PREVIOUS_SESSIONS 条。"""
    deduped: list[dict] = []
    seen: set[str] = set()
    if exclude_id:
        seen.add(exclude_id)
    for item in items:
        sid = item.get("id")
        if not sid or sid in seen:
            continue
        seen.add(sid)
        deduped.append(item)
    deduped.sort(key=_session_time_key, reverse=True)
    return deduped[:_MAX_PREVIOUS_SESSIONS]


def _normalize_previous_list(entry: object, backend: Backend) -> list[dict]:
    """读取后端分区里的历史会话列表（最多 10 条，兼容单条 previous 与旧 history 字段）。"""
    if not isinstance(entry, dict):
        return []
    raw = entry.get("previous")
    refs: list[dict] = []
    if isinstance(raw, list):
        seen: set[str] = set()
        for item in raw:
            ref = _parse_session_ref(item, backend)
            if ref is None or ref["id"] in seen:
                continue
            seen.add(ref["id"])
            refs.append(ref)
            if len(refs) >= _MAX_PREVIOUS_SESSIONS:
                break
        return refs
    if isinstance(raw, (str, dict)):
        ref = _parse_session_ref(raw, backend)
        return [ref] if ref is not None else []
    # 兼容从旧版 history 列表平滑迁移（旧版按时间由旧到新追加）
    legacy_history = entry.get("history")
    if isinstance(legacy_history, list):
        for item in reversed(legacy_history):
            ref = _parse_session_ref(item, backend)
            if ref is not None:
                refs.append(ref)
        return _sort_previous_by_time(refs)
    return []


def _format_session_entry(
    sid: str,
    active_at: Optional[float],
    title: Optional[str],
    previous: list[dict],
    *,
    switched_at: Optional[float] = None,
) -> dict:
    """构造单后端的会话映射条目（当前会话 + 最多 10 个历史会话）。"""
    entry: dict = {"id": sid, "active_at": active_at}
    if switched_at is not None:
        entry["switched_at"] = switched_at
    cleaned_title = _clean_session_title(title)
    if cleaned_title:
        entry["title"] = cleaned_title
    cleaned_prev: list[dict] = []
    seen: set[str] = {sid} if sid else set()
    for item in previous:
        item_id = item.get("id")
        if not item_id or item_id in seen:
            continue
        seen.add(item_id)
        cleaned_prev.append(item)
        if len(cleaned_prev) >= _MAX_PREVIOUS_SESSIONS:
            break
    if cleaned_prev:
        entry["previous"] = cleaned_prev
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
        lines.append(f"• 会话摘要：{cleaned_title}")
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

    idle_timeout_sec 非空时：距上次消息超过该时长 → 把旧会话按时间顺序记入
    previous（最多保留 10 条）并自动轮换到全新会话 id（旧会话结束，并触发
    on_rotate 回调清理临时附件）；未超时 → 沿用并刷新 active_at。为 None 则
    永不因空闲轮换（只有「新会话」命令强制重置）。分区内格式不符当前后端的
    脏数据视为无效并重建。调用方需持有 _RUN_LOCK（同一会话不能并发写）。
    """
    rotated = False
    with _SESSION_FILE_LOCK:
        data = _migrate_legacy_map(_load_session_map())
        sessions = data.setdefault(_SESSIONS_KEY, {})
        now = time.time()
        entry = sessions.get(backend.name)
        sid = None
        last = None
        effective_last = None
        old_title = ""
        previous: list[dict] = []
        if isinstance(entry, dict):
            sid = entry.get("id")
            last = entry.get("active_at")
            effective_last = _effective_active_at(entry)
            old_title = _clean_session_title(entry.get("title"))
            previous = _normalize_previous_list(entry, backend)
        if sid and not backend.looks_like(str(sid)):
            LOGGER.warning("会话 id %r 不符合 %s 后端格式，视为无效并重建", sid, backend.name)
            sid = None
            old_title = ""
        if sid and idle_timeout_sec and effective_last is not None:
            idle = now - effective_last
            if idle > idle_timeout_sec:
                LOGGER.info("会话空闲 %.0f 秒（>%.0f），自动开启新会话", idle, idle_timeout_sec)
                old_ref = _make_session_ref(backend, str(sid), last, old_title)
                if old_ref is not None:
                    previous = [old_ref] + previous
                sid = None
                old_title = ""
                rotated = True
        if not sid:
            sid = backend.new_session_id()
            cur_title = _clean_session_title(title)
        else:
            incoming_title = _clean_session_title(title)
            if _is_placeholder_title(old_title) and not _is_placeholder_title(incoming_title):
                cur_title = incoming_title
            else:
                cur_title = old_title or incoming_title
        previous = _sort_previous_by_time(previous, exclude_id=sid)
        sessions[backend.name] = _format_session_entry(sid, now, cur_title, previous)
        _save_session_map(data)
    if rotated and on_rotate is not None:
        try:
            on_rotate()
        except Exception:
            LOGGER.exception("会话轮换回调执行失败")
    return sid


def _backfill_session_title(
    backend: Backend,
    reply_text: Optional[str],
    *,
    session_id: Optional[str] = None,
) -> None:
    """当目标会话仍为当前会话且标题为空/占位时，用 AI 回复的标题/首句补填摘要。"""
    expected_sid = str(session_id or "").strip()
    if not expected_sid:
        return
    summary = _extract_reply_summary(reply_text)
    if not summary or _is_placeholder_title(summary):
        return
    with _SESSION_FILE_LOCK:
        data = _migrate_legacy_map(_load_session_map())
        sessions = data.setdefault(_SESSIONS_KEY, {})
        entry = sessions.get(backend.name)
        if not isinstance(entry, dict):
            return
        if str(entry.get("id") or "").strip() != expected_sid:
            return
        if not _is_placeholder_title(entry.get("title")):
            return
        entry["title"] = summary
        sessions[backend.name] = entry
        _save_session_map(data)


def _update_session_id(backend: Backend, sid: str) -> None:
    """后端回传真实会话 id 时更新映射，同时按时间顺序保留 previous 与标题。"""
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
        previous: list[dict] = []
        if isinstance(entry, dict):
            old_sid = entry.get("id")
            old_active = entry.get("active_at")
            old_title = _clean_session_title(entry.get("title"))
            previous = _normalize_previous_list(entry, backend)
        if old_sid == sid_str:
            return
        old_ref = _make_session_ref(backend, old_sid, old_active, old_title)
        if old_ref is not None:
            previous = [old_ref] + previous
        previous = _sort_previous_by_time(previous, exclude_id=sid_str)
        sessions[backend.name] = _format_session_entry(
            sid_str, time.time(), old_title, previous
        )
        _save_session_map(data)


def _reset_shared_session(backend: Backend) -> None:
    """重置当前后端的共用会话映射（按时间顺序把当前会话记入 previous，最多 10 条）；其它后端分区保留。

    旧会话文件（claude 在 ~/.claude/projects，dsh 在 ~/.dsh/sessions）
    由各自侧管理，桥接层不删任何会话文件。
    """
    with _SESSION_FILE_LOCK:
        data = _migrate_legacy_map(_load_session_map())
        sessions = data.setdefault(_SESSIONS_KEY, {})
        entry = sessions.get(backend.name)
        previous: list[dict] = []
        if isinstance(entry, dict):
            previous = _normalize_previous_list(entry, backend)
            old_ref = _make_session_ref(
                backend, entry.get("id"), entry.get("active_at"), entry.get("title")
            )
            if old_ref is not None:
                previous = [old_ref] + previous
            previous = _sort_previous_by_time(previous)
        if previous:
            sessions[backend.name] = _format_session_entry("", None, "", previous)
        else:
            sessions.pop(backend.name, None)
        data[_SESSIONS_KEY] = sessions
        _save_session_map(data)


def _restore_previous_session(
    backend: Backend,
    idle_timeout_sec: Optional[float] = None,
) -> Optional[dict]:
    """在当前会话与前 10 个历史会话之间按时间顺序循环切换。

    两种场景自动适配：
    1. 当前会话已超过 idle_timeout_sec（惰性过期，尚未真正轮换）：
       当前会话本身即「刚结束的上一个会话」，刷新其 switched_at 重新激活；
    2. 否则切换到 previous 队首会话，并把当前会话追加到队尾实现循环切换
       （保留各会话原有 active_at，避免纯切换打乱时间顺序）。
    返回包含 id / active_at / title / mode / position / total 的字典；
    无可恢复会话时返回 None。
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
        effective_last = _effective_active_at(entry)
        previous = _normalize_previous_list(entry, backend)
        now = time.time()

        if cur_sid and not backend.looks_like(cur_sid):
            cur_sid = ""

        # 非连续切换状态时，确保历史队列严格按时间由新到旧排列
        if entry.get("switched_at") is None:
            previous = _sort_previous_by_time(previous, exclude_id=cur_sid)
        else:
            previous = [item for item in previous if item["id"] != cur_sid]

        # 场景 1：当前会话已因空闲超时在逻辑上结束 → 重新激活它
        if cur_sid and idle_timeout_sec and effective_last is not None:
            idle = now - effective_last
            if idle > idle_timeout_sec:
                previous = _sort_previous_by_time(previous, exclude_id=cur_sid)
                sessions[backend.name] = _format_session_entry(
                    cur_sid,
                    cur_active,
                    cur_title,
                    previous,
                    switched_at=now,
                )
                _save_session_map(data)
                return {
                    "id": cur_sid,
                    "active_at": cur_active,
                    "title": cur_title,
                    "mode": "reactivated",
                    "position": 1,
                    "total": 1 + len(previous),
                }

        # 场景 2：从 previous 队首取出目标会话，当前会话追加到队尾形成循环
        if not previous:
            return None
        target = previous[0]
        remaining = previous[1:]
        cur_ref = _make_session_ref(backend, cur_sid, cur_active, cur_title)
        next_previous = remaining + [cur_ref] if cur_ref is not None else remaining

        target_sid = target["id"]
        target_active = target.get("active_at")
        target_title = _clean_session_title(target.get("title"))
        sessions[backend.name] = _format_session_entry(
            target_sid,
            target_active,
            target_title,
            next_previous,
            switched_at=now,
        )
        _save_session_map(data)

        all_refs = [target] + next_previous
        ordered = sorted(all_refs, key=_session_time_key, reverse=True)
        total = len(ordered)
        position = next(
            (idx + 1 for idx, item in enumerate(ordered) if item["id"] == target_sid),
            1,
        )
        return {
            "id": target_sid,
            "active_at": target_active,
            "title": target_title,
            "mode": "restored",
            "position": position,
            "total": total,
        }


def _list_session_history_options(backend: Backend) -> list[dict]:
    """生成卡片「历史会话」下拉单选框的选项列表（按时间由新到旧，最多当前 + 前 10 个）。"""
    with _SESSION_FILE_LOCK:
        data = _migrate_legacy_map(_load_session_map())
        sessions = data.get(_SESSIONS_KEY) or {}
        entry = sessions.get(backend.name)
        if not isinstance(entry, dict):
            return []
        cur_ref = _make_session_ref(
            backend, entry.get("id"), entry.get("active_at"), entry.get("title")
        )
        previous = _normalize_previous_list(entry, backend)

    all_refs: list[dict] = []
    seen: set[str] = set()
    for ref in ([cur_ref] if cur_ref is not None else []) + previous:
        sid = ref["id"]
        if sid in seen:
            continue
        seen.add(sid)
        all_refs.append(ref)

    # 仅存在 1 个正在活跃的会话且无其他历史时，不渲染多余的下拉框
    if cur_ref is not None and len(all_refs) <= 1:
        return []
    if not all_refs:
        return []

    all_refs.sort(key=_session_time_key, reverse=True)
    options: list[dict] = []
    for idx, item in enumerate(all_refs, start=1):
        sid = item["id"]
        snippet = _clean_session_title(item.get("title"), max_len=20)
        if not snippet:
            snippet = sid if len(sid) <= 12 else f"{sid[:8]}…"
        options.append({"label": f"{idx}. {snippet}", "value": sid})
    return options


def _switch_to_session(backend: Backend, target_sid: str) -> Optional[dict]:
    """按指定 session_id 直接切换会话（供卡片「历史会话」下拉框调用）。"""
    wanted = str(target_sid or "").strip()
    if not wanted or not backend.looks_like(wanted):
        return None
    with _SESSION_FILE_LOCK:
        data = _migrate_legacy_map(_load_session_map())
        sessions = data.setdefault(_SESSIONS_KEY, {})
        entry = sessions.get(backend.name)
        if not isinstance(entry, dict):
            return None
        cur_sid = str(entry.get("id") or "").strip()
        cur_active = entry.get("active_at")
        cur_title = _clean_session_title(entry.get("title"))
        if cur_sid and not backend.looks_like(cur_sid):
            cur_sid = ""
        previous = _normalize_previous_list(entry, backend)
        previous = [item for item in previous if item["id"] != cur_sid]
        now = time.time()

        if wanted == cur_sid:
            sorted_prev = _sort_previous_by_time(previous, exclude_id=cur_sid)
            sessions[backend.name] = _format_session_entry(
                cur_sid, cur_active, cur_title, sorted_prev, switched_at=now
            )
            _save_session_map(data)
            cur_ref = _make_session_ref(backend, cur_sid, cur_active, cur_title)
            all_refs = ([cur_ref] if cur_ref else []) + sorted_prev
            ordered = sorted(all_refs, key=_session_time_key, reverse=True)
            total = len(ordered)
            position = next(
                (i + 1 for i, it in enumerate(ordered) if it["id"] == cur_sid), 1
            )
            return {
                "id": cur_sid,
                "active_at": cur_active,
                "title": cur_title,
                "mode": "already_current",
                "position": position,
                "total": total,
            }

        target = next((item for item in previous if item["id"] == wanted), None)
        if target is None:
            return None
        remaining = [item for item in previous if item["id"] != wanted]
        cur_ref = _make_session_ref(backend, cur_sid, cur_active, cur_title)
        next_previous = _sort_previous_by_time(
            ([cur_ref] if cur_ref is not None else []) + remaining,
            exclude_id=wanted,
        )
        target_active = target.get("active_at")
        target_title = _clean_session_title(target.get("title"))
        sessions[backend.name] = _format_session_entry(
            wanted, target_active, target_title, next_previous, switched_at=now
        )
        _save_session_map(data)

        all_refs = [target] + next_previous
        ordered = sorted(all_refs, key=_session_time_key, reverse=True)
        total = len(ordered)
        position = next(
            (i + 1 for i, it in enumerate(ordered) if it["id"] == wanted), 1
        )
        return {
            "id": wanted,
            "active_at": target_active,
            "title": target_title,
            "mode": "switched",
            "position": position,
            "total": total,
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


def _is_explicit_send_request(prompt: str) -> bool:
    """判断用户是否明确要求把已有本地图片/文件发回来（用于允许回传历史档案文件）。"""
    return bool(prompt and _EXPLICIT_SEND_RE.search(prompt))


def _format_before_toast(restored: dict) -> str:
    """生成会话切换卡片交互的 Toast 提示文案（附带最多 20 字会话摘要）。"""
    position = restored.get("position")
    total = restored.get("total")
    pos_suffix = f"（{position}/{total}）" if position and total and total > 1 else ""
    mode = restored.get("mode")
    if mode == "reactivated":
        header = "已重新激活上一个会话"
    elif mode == "already_current":
        header = f"当前已在该会话{pos_suffix}"
    elif mode == "switched":
        header = f"已切换会话{pos_suffix}"
    else:
        header = f"已切回上一个会话{pos_suffix}"
    snippet = _clean_session_title(restored.get("title"), max_len=20)
    return f"{header}\n{snippet}" if snippet else header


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
    position = restored.get("position")
    total = restored.get("total")
    pos_suffix = f"（{position}/{total}）" if position and total and total > 1 else ""
    header = (
        "🔄 已恢复上一个会话（此前因空闲超时已结束，现已重新激活）："
        if restored.get("mode") == "reactivated"
        else f"🔄 已切回上一个会话{pos_suffix}："
    )
    details = _format_session_hint(
        restored["id"], restored.get("active_at"), restored.get("title")
    )
    if has_follow_up:
        footer = "正在该会话上下文中继续处理你的消息…"
    elif total and total > 1:
        footer = "接下来的消息将继续该会话上下文（可继续发 /before 循环切换，或在卡片「历史会话」下拉框直接选择）。"
    else:
        footer = "接下来的消息将继续该会话上下文。"
    return f"{header}\n{details}\n{footer}"


def _format_status_reply() -> str:
    """生成免锁 /status 命令的实时状态报告。"""
    with _TASK_STATE_LOCK:
        active = dict(_active_task) if _active_task else None
        queued = list(_queued_tasks.values())

    if active is None:
        return "✅ 当前空闲，没有正在执行的任务。"

    elapsed = _format_duration_tag(max(0.0, time.monotonic() - float(active.get("started_at", time.monotonic()))))
    session = active.get("stream_session")
    action = getattr(session, "current_action", "") if session is not None else ""
    step_count = len(getattr(session, "steps", []) or []) if session is not None else 0
    lines = [
        f"🔄 **当前有任务正在执行**（已耗时 `{elapsed}`）",
        f"• 指令：{active.get('preview') or '-'}",
    ]
    if action:
        lines.append(f"• 当前进度：{action}")
    if step_count:
        lines.append(f"• 已记录步骤：{step_count} 步")
    if queued:
        lines.append(f"• 排队等待中：{len(queued)} 条消息")
    lines.append("发送 `/stop` 或点击卡片底部「停止任务」可随时中止。")
    return "\n".join(lines)


def _set_active_task_stop_confirming(
    confirming: bool,
    *,
    expected_task_id: str = "",
) -> tuple[bool, str]:
    """异步切换当前运行中任务进度卡的两段式停止确认栏（毫秒级返回不阻塞卡片回调）。"""
    with _TASK_STATE_LOCK:
        active = _active_task
        if active is None:
            return False, "当前没有正在执行的任务"
        if expected_task_id and active.get("task_id") != expected_task_id:
            return False, "该任务已结束"
        sess = active.get("stream_session")
    if sess is not None and hasattr(sess, "set_stop_confirming"):
        threading.Thread(
            target=sess.set_stop_confirming,
            args=(confirming,),
            daemon=True,
        ).start()
    if confirming:
        return True, "请点击右侧「确认停止」，或点击「继续运行」取消"
    return True, "已取消，任务继续运行"


def _cancel_active_task(expected_task_id: str = "") -> tuple[bool, str]:
    """中止当前运行中的任务；返回 (是否成功触发停止, 提示文案)。"""
    with _TASK_STATE_LOCK:
        active = _active_task
        if active is None:
            return False, "当前没有正在执行的任务"
        if expected_task_id and active.get("task_id") != expected_task_id:
            return False, "该任务已结束"
        ev = active.get("cancel_event")
        if ev is not None:
            ev.set()
        return True, "已发送停止指令，正在中止任务…"


def _cancel_queued_task(queue_id: str) -> tuple[bool, Optional[dict]]:
    """取消等待队列中的某条任务；返回 (是否取消成功, 队列项快照)。"""
    with _TASK_STATE_LOCK:
        item = _queued_tasks.get(queue_id)
        if item is None:
            return False, None
        ev = item.get("cancel_event")
        if ev is not None:
            ev.set()
        return True, dict(item)


def _infer_result_status(result_text: str, *, cancelled: bool = False) -> str:
    if cancelled:
        return "stopped"
    s = (result_text or "").lstrip()
    if s.startswith("⏹"):
        return "stopped"
    if s.startswith("⏱️") or "未完成，已终止" in s[:80]:
        return "timeout"
    if s.startswith("❌"):
        return "error"
    if s.startswith("⚠️"):
        return "warning"
    return "success"


def _build_follow_up_suggestions(result_text: str, status: str) -> list[str]:
    """根据答复状态生成单聊悬浮跟随气泡（仅内容追问，不混入已常驻卡片底栏的「新会话」）。"""
    if status in ("stopped", "timeout"):
        # 卡片底部已有「🔄 接着继续」按钮，不再重复推送同义气泡
        return []
    if status == "error":
        return ["重新尝试一次"]
    if len(result_text or "") >= 600:
        return ["总结成 3 条要点", "展开更多细节"]
    return ["继续展开说明"]


def handle_commands(
    prompt: str,
    backend: Backend,
    workdir: Optional[str] = None,
    idle_timeout_sec: Optional[float] = None,
    config: Optional[dict] = None,
) -> Optional[str]:
    """处理会话与任务控制命令；返回回复文本，非命令消息返回 None。

    - 「新会话」/ `/new`：把当前会话按时间顺序记入历史（最多保留 10 条）并清空当前
      会话映射，同时清空该工作区的飞书临时附件缓存，下次对话走全新上下文。
    - `/before` / 「上一个会话」：在当前会话与前 10 个历史会话之间按时间顺序循环切换。
    - `/stop` / 「停止任务」：免锁中止当前运行中的任务。
    - `/status` / 「任务状态」：免锁查看当前任务进度与排队情况。
    - 常用 Skill 免模型直通命令（`配额` / `分析网络` / `网络巡检` / `查温度` / `查功耗` /
      `查无线` / `信道扫描` / `在线设备` / `查设备 <IP|MAC>` / `生成YYYYMM发票` / `快捷命令`）：
      直接跑本地脚本，零 token、不带历史包袱。
    """
    prompt = prompt.strip()
    low = prompt.lower()
    if low in _STOP_CMDS:
        ok, msg = _cancel_active_task()
        return f"⏹ {msg}" if ok else f"ℹ️ {msg}。"
    if low in _STATUS_CMDS:
        return _format_status_reply()
    direct_reply = run_direct_command(prompt, backend, config=config)
    if direct_reply is not None:
        return direct_reply
    if low in _CLEAR_CMDS:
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


def _execute_prompt(
    *,
    client: lark.Client,
    config: dict,
    backend: Backend,
    chat_id: str,
    open_id: str,
    prompt: str,
    title_text: str,
    ack_summary: str,
    workdir: str,
    idle_sec: Optional[float],
    downloaded_paths: list[Path],
    downloaded_hashes: list[str] | tuple[str, ...] = (),
    media_cfg: dict,
    user_message_id: str = "",
    chat_type: str = "",
) -> None:
    """执行单轮 AI 任务并走完整飞书卡片生命周期（排队可视化 → 流式/原位更新 → 交付与收尾）。"""
    global _active_task

    enable_reactions = bool(config.get("enable_reactions", True))
    streaming_enabled = bool(config.get("streaming_enabled", True))
    embed_images = bool(config.get("embed_images_in_card", True))
    enable_follow_up = bool(config.get("enable_follow_up", True))

    reaction_id: Optional[str] = None
    if enable_reactions and user_message_id and hasattr(client, "im"):
        reaction_id = add_reaction(client, user_message_id, "Typing")

    # 兼容：仅在显式关闭流式和 Reaction 时才发送旧版纯文本“收到指令”
    if not streaming_enabled and not enable_reactions:
        send_text(client, chat_id, f"🧠 收到指令，{backend.label} 开始处理：\n{ack_summary}")

    # 1) 尝试获取全局串行锁；若被占用则展示「⏳ 排队中」卡片并允许随时取消排队
    queue_id = ""
    queued_msg_id: Optional[str] = None
    queue_cancel = threading.Event()
    acquired = _RUN_LOCK.acquire(blocking=False)

    if not acquired:
        queue_id = uuid.uuid4().hex[:10]
        with _TASK_STATE_LOCK:
            front = dict(_active_task) if _active_task else None
            _queued_tasks[queue_id] = {
                "queue_id": queue_id,
                "preview": ack_summary,
                "cancel_event": queue_cancel,
                "chat_id": chat_id,
                "message_id": "",
            }
            pos = len(_queued_tasks)

        front_desc = ""
        if front:
            front_elapsed = _format_duration_tag(
                max(0.0, time.monotonic() - float(front.get("started_at", time.monotonic())))
            )
            front_desc = f"\n前方任务「{front.get('preview') or '处理中'}」已运行 `{front_elapsed}`。"
        if hasattr(client, "im"):
            queued_msg_id = send_action_card(
                client,
                chat_id,
                f"⏳ **已加入队列（第 {pos} 位）**{front_desc}\n> 你的指令：{ack_summary}",
                include_new=False,
                extra_columns=[build_cancel_queue_column(queue_id)],
                title=f"⏳ {backend.label} 排队中",
                template="grey",
                reply_to_message_id=user_message_id,
            )
            with _TASK_STATE_LOCK:
                if queue_id in _queued_tasks and queued_msg_id:
                    _queued_tasks[queue_id]["message_id"] = queued_msg_id

        try:
            while not acquired:
                if queue_cancel.is_set():
                    if queued_msg_id and hasattr(client, "im"):
                        patch_interactive_card(
                            client,
                            queued_msg_id,
                            {
                                "schema": "2.0",
                                "config": {"update_multi": True, "width_mode": "fill"},
                                "body": {
                                    "elements": [
                                        {
                                            "tag": "markdown",
                                            "content": f"✕ 已取消排队：`{ack_summary}`",
                                        }
                                    ]
                                },
                            },
                        )
                    if reaction_id:
                        delete_reaction(client, user_message_id, reaction_id)
                    return
                acquired = _RUN_LOCK.acquire(timeout=0.3)
        finally:
            with _TASK_STATE_LOCK:
                _queued_tasks.pop(queue_id, None)

    task_id = uuid.uuid4().hex[:10]
    cancel_event = threading.Event()
    active_task_sid = [""]

    def _on_session_id(sid: str) -> None:
        sid_str = str(sid or "").strip()
        if sid_str:
            active_task_sid[0] = sid_str
        _update_session_id(backend, sid)

    def _on_session_rotate() -> None:
        if workdir:
            clear_inbox(workdir, keep_paths=downloaded_paths)

    def _send_progress(msg: str) -> None:
        try:
            send_text(client, chat_id, msg)
        except Exception:
            LOGGER.exception("发送过程提示失败")

    theme_color = str(config.get("card_theme_color") or backend.theme_color or "blue")
    initial_model = config.get(backend.model_key) if backend.model_key else ""
    if backend.name == "agy":
        initial_model, _ = select_active_model(
            config.get("agy_model"), config.get("agy_fallback_model")
        )
    stream_session = TaskStreamSession(
        client,
        chat_id,
        backend_label=backend.label,
        task_id=task_id,
        prompt_preview=ack_summary,
        config=config,
        reply_to_message_id=user_message_id,
        existing_message_id=queued_msg_id,
        on_card_ready=lambda mid, cid: _save_active_card_state(
            chat_id, mid, cid, prompt, open_id=open_id
        ),
        theme_color=theme_color,
        model_label=short_model_name(initial_model),
    )

    with _TASK_STATE_LOCK:
        _active_task = {
            "task_id": task_id,
            "preview": ack_summary,
            "started_at": time.monotonic(),
            "cancel_event": cancel_event,
            "stream_session": stream_session,
        }

    result = ""
    task_started_at = time.time()
    try:
        try:
            stream_session.start()
            task_sid = _shared_session_id(
                backend,
                idle_timeout_sec=idle_sec,
                on_rotate=_on_session_rotate,
                title=title_text or ack_summary,
            )
            active_task_sid[0] = task_sid
            result = run_task(
                backend,
                config,
                prompt,
                workdir=workdir,
                timeout=int(config.get("task_timeout_sec", 300)),
                on_progress=_send_progress,
                progress_interval=float(config.get("progress_interval_sec", 10)),
                session_id=task_sid,
                on_session_id=_on_session_id,
                on_event=stream_session.handle_event if streaming_enabled else None,
                cancel_event=cancel_event,
            )
        finally:
            with _TASK_STATE_LOCK:
                if _active_task and _active_task.get("task_id") == task_id:
                    _active_task = None
            _clear_active_card_state()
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
    finally:
        _RUN_LOCK.release()

    try:
        _backfill_session_title(backend, result, session_id=active_task_sid[0])
    except Exception:
        LOGGER.exception("补填会话摘要失败")

    result_status = _infer_result_status(result, cancelled=cancel_event.is_set())
    history_options = (
        _list_session_history_options(backend)
        if config.get("card_session_actions")
        else None
    )

    # 2) 全文单次扫描提取出站媒体：图片预上传内嵌进卡片，剩余文件后续直接复用候选列表（避免二次正则扫描）
    allow_existing_media = _is_explicit_send_request(title_text)
    media_min_mtime = None if allow_existing_media else task_started_at
    outgoing_candidates = (
        extract_outgoing_media(
            result,
            workdir=workdir,
            exclude_paths=downloaded_paths,
            exclude_hashes=downloaded_hashes,
            min_mtime=media_min_mtime,
            max_items=media_cfg["max_send_per_reply"],
        )
        if media_cfg["auto_send"]
        else []
    )
    embedded_images: list[dict] = []
    uploaded_img_paths: list[Path] = []
    embed_img_errors: list[str] = []
    if (
        outgoing_candidates
        and embed_images
        and hasattr(client, "im")
        and result_status == "success"
    ):
        embedded_images, uploaded_img_paths, embed_img_errors = (
            upload_outgoing_images_for_card(
                client,
                result,
                workdir=workdir,
                exclude_paths=downloaded_paths,
                exclude_hashes=downloaded_hashes,
                min_mtime=media_min_mtime,
                max_items=media_cfg["max_send_per_reply"],
                preextracted=outgoing_candidates,
            )
        )

    # 3) 中长文缓存供按需「📄 转存云文档」按钮使用
    doc_threshold = int(config.get("doc_threshold", DEFAULT_DOC_THRESHOLD))
    doc_btn_threshold = int(config.get("doc_button_threshold", DEFAULT_DOC_BUTTON_THRESHOLD))
    save_doc_key = ""
    if (
        result_status == "success"
        and doc_btn_threshold > 0
        and doc_btn_threshold <= len(result) <= doc_threshold
    ):
        doc_title = _extract_doc_title(result, default=f"🤖 {backend.label} 执行结果")
        save_doc_key = _cache_doc_payload(doc_title, result, open_id)

    delivery_info: dict = {"images_embedded": False}
    final_msg_id = stream_session.finish(
        result,
        title=f"🤖 {backend.label} 执行结果",
        open_id=open_id,
        status=result_status,
        history_options=history_options,
        images=embedded_images or None,
        save_doc_key=save_doc_key,
        include_continue_button=result_status in ("stopped", "timeout"),
        send_card_fn=send_card,
        delivery_info=delivery_info,
    )

    if reaction_id:
        delete_reaction(client, user_message_id, reaction_id)

    # 若走了云文档/分卡/卡片降级纯文本路径导致预上传图片未内嵌，用已上传的 image_key 补发，绝不漏图！
    media_errors: list[str] = list(embed_img_errors)
    delivered_img_paths: list[Path] = []
    if embedded_images:
        if delivery_info.get("images_embedded"):
            delivered_img_paths = list(uploaded_img_paths)
        else:
            for img, path in zip(embedded_images, uploaded_img_paths):
                try:
                    send_image_by_key(client, chat_id, img["img_key"])
                    delivered_img_paths.append(path)
                except Exception as exc:
                    LOGGER.warning("补发预上传图片失败: name=%s err=%s", img.get("name"), exc)
                    media_errors.append(f"{img.get('name', '图片')}：{exc}")
    if delivered_img_paths:
        cleanup_outbox_paths(delivered_img_paths, workdir=workdir)

    # 4) 回传剩余的非图片交付文件（PDF / Office / ZIP 等；复用单次扫描结果，已投递图片自动跳过）
    if media_cfg["auto_send"]:
        if outgoing_candidates:
            sent_extra_paths, file_errors = send_outgoing_media(
                client,
                chat_id,
                result,
                workdir=workdir,
                exclude_paths=list(downloaded_paths) + uploaded_img_paths,
                exclude_hashes=downloaded_hashes,
                min_mtime=media_min_mtime,
                max_items=max(0, media_cfg["max_send_per_reply"] - len(uploaded_img_paths)),
                preextracted=outgoing_candidates,
            )
            # 若预上传失败的图片在重试补发阶段成功送达，过滤掉对应的旧错误提示，避免误报失败
            if sent_extra_paths and media_errors:
                sent_names = {p.name for p in sent_extra_paths}
                media_errors = [
                    err
                    for err in media_errors
                    if not any(err.startswith(f"{name}：") for name in sent_names)
                ]
            media_errors.extend(file_errors)
        if media_errors:
            send_text(
                client,
                chat_id,
                "⚠️ 部分图片/文件回传失败：\n"
                + "\n".join(f"- {err}" for err in media_errors[:3])
                + "\n（如提示权限不足，请在飞书开放平台开通 im:resource 权限并发布新版本。）",
            )

    # 5) 单聊结尾附加轻量 Follow-up 悬浮追问气泡
    if (
        enable_follow_up
        and chat_type == "p2p"
        and final_msg_id
        and final_msg_id != "ok"
        and hasattr(client, "im")
    ):
        push_follow_up(
            client,
            final_msg_id,
            _build_follow_up_suggestions(result, result_status),
        )


def handle_message(event: P2ImMessageReceiveV1, config: dict, client: lark.Client) -> None:
    msg_obj = event.event.message
    chat_id = msg_obj.chat_id or ""
    user_message_id = str(getattr(msg_obj, "message_id", "") or "")
    chat_type = str(getattr(msg_obj, "chat_type", "") or "")
    text = extract_text(event)
    attachments = extract_attachments(event)
    if not text and not attachments:
        msg_type = str(getattr(msg_obj, "message_type", "") or "unknown")
        LOGGER.warning(
            "消息无可读内容，已忽略: message_id=%s type=%s",
            user_message_id,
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

    idle_min = float(config.get("session_idle_timeout_min", 0) or 0)
    idle_sec = idle_min * 60 if idle_min > 0 else None

    if not attachments:
        cmd_reaction: Optional[str] = None
        if (
            is_direct_command(text)
            and bool(config.get("enable_reactions", True))
            and user_message_id
            and hasattr(client, "im")
        ):
            cmd_reaction = add_reaction(client, user_message_id, "Typing")
        try:
            command_reply = handle_commands(
                text, backend, workdir=workdir, idle_timeout_sec=idle_sec, config=config
            )
        finally:
            if cmd_reaction:
                delete_reaction(client, user_message_id, cmd_reaction)
        if command_reply is not None:
            LOGGER.info("命令处理: open_id=%s 命令=%s", open_id, text.strip()[:50])
            if config.get("card_session_actions") and hasattr(client, "im"):
                send_action_card(
                    client,
                    chat_id,
                    command_reply,
                    include_new=text.strip().lower() not in _CLEAR_CMDS,
                    history_options=_list_session_history_options(backend),
                    reply_to_message_id=user_message_id,
                )
            else:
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
    else:
        prompt = text
    ack_summary = format_ack_summary(text, downloaded)
    downloaded_paths = [d.path for d in downloaded]
    downloaded_hashes = [d.sha256 for d in downloaded if d.sha256]

    _execute_prompt(
        client=client,
        config=config,
        backend=backend,
        chat_id=chat_id,
        open_id=open_id,
        prompt=prompt,
        title_text=text,
        ack_summary=ack_summary,
        workdir=workdir,
        idle_sec=idle_sec,
        downloaded_paths=downloaded_paths,
        downloaded_hashes=downloaded_hashes,
        media_cfg=media_cfg,
        user_message_id=user_message_id,
        chat_type=chat_type,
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

    同步完成毫秒级状态更新并立即返回 toast，避免触发飞书 3 秒回调超时；
    耗时操作（云文档生成、断点续跑、重试、附件清理）放入后台线程异步执行。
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
    action_tag = str(getattr(action, "tag", "") or "").strip().lower()
    action_option = str(getattr(action, "option", "") or "").strip()
    cmd = ""
    if isinstance(action_value, dict):
        cmd = str(action_value.get("cmd") or "").strip().lower()

    backend = get_backend(config)
    workdir = config.get("workdir", "")
    idle_min = float(config.get("session_idle_timeout_min", 0) or 0)
    idle_sec = idle_min * 60 if idle_min > 0 else None

    if cmd == "/stop_ask":
        task_id = str(action_value.get("task_id") or "") if isinstance(action_value, dict) else ""
        ok, msg = _set_active_task_stop_confirming(True, expected_task_id=task_id)
        LOGGER.info("卡片请求停止确认: open_id=%s task_id=%s ok=%s", open_id, task_id, ok)
        return P2CardActionTriggerResponse({}) if ok else _toast_response("info", msg)

    if cmd == "/stop_cancel":
        task_id = str(action_value.get("task_id") or "") if isinstance(action_value, dict) else ""
        ok, msg = _set_active_task_stop_confirming(False, expected_task_id=task_id)
        LOGGER.info("卡片取消停止: open_id=%s task_id=%s ok=%s", open_id, task_id, ok)
        return P2CardActionTriggerResponse({}) if ok else _toast_response("info", msg)

    if cmd == "/stop_confirm" or cmd in _STOP_CMDS:
        task_id = str(action_value.get("task_id") or "") if isinstance(action_value, dict) else ""
        ok, msg = _cancel_active_task(expected_task_id=task_id)
        LOGGER.info("卡片停止任务: open_id=%s task_id=%s ok=%s", open_id, task_id, ok)
        return P2CardActionTriggerResponse({}) if ok else _toast_response("info", msg)

    if cmd == "/cancel_queue":
        qid = str(action_value.get("queue_id") or "") if isinstance(action_value, dict) else ""
        ok, _ = _cancel_queued_task(qid)
        LOGGER.info("卡片取消排队: open_id=%s queue_id=%s ok=%s", open_id, qid, ok)
        return _toast_response("success" if ok else "info", "已取消排队" if ok else "该消息已开始处理或已取消")

    if cmd == "/save_doc":
        doc_key = str(action_value.get("doc_key") or "") if isinstance(action_value, dict) else ""
        payload = _get_doc_payload(doc_key)
        if not payload:
            return _toast_response("warning", "该回复缓存已过期，无法转存云文档")

        def _do_save_doc() -> None:
            try:
                doc_id, doc_url = create_feishu_doc(
                    client,
                    payload["title"],
                    payload["text"],
                    open_id=open_id or payload.get("open_id", ""),
                )
                summary = build_safe_doc_summary(payload["text"])
                send_doc_card(
                    client,
                    chat_id,
                    doc_url,
                    payload["title"],
                    summary,
                    show_session_actions=bool(config.get("card_session_actions")),
                    history_options=_list_session_history_options(backend)
                    if config.get("card_session_actions")
                    else None,
                    theme_color=str(config.get("card_theme_color") or backend.theme_color or "turquoise"),
                )
                LOGGER.info("按需转存云文档成功: doc_id=%s", doc_id)
            except Exception as exc:
                LOGGER.exception("按需转存云文档失败")
                if chat_id:
                    send_text(client, chat_id, f"❌ 转存飞书云文档失败：{exc}")

        threading.Thread(target=_do_save_doc, daemon=True).start()
        return _toast_response("info", "正在生成飞书云文档…")

    if cmd == "/continue":
        if not chat_id:
            return _toast_response("error", "无法获取会话信息")
        continue_prompt = "请接着刚才中断的地方继续完成，并给出完整结果。"

        def _do_continue() -> None:
            try:
                _execute_prompt(
                    client=client,
                    config=config,
                    backend=backend,
                    chat_id=chat_id,
                    open_id=open_id,
                    prompt=continue_prompt,
                    title_text=continue_prompt,
                    ack_summary="继续未完成任务",
                    workdir=workdir,
                    idle_sec=idle_sec,
                    downloaded_paths=[],
                    media_cfg=_media_settings(config),
                    chat_type="p2p",
                )
            except Exception as exc:
                LOGGER.exception("断点续跑失败")
                send_text(client, chat_id, f"❌ 继续任务失败：{exc}")

        threading.Thread(target=_do_continue, daemon=True).start()
        return _toast_response("info", "正在沿用当前会话继续执行…")

    if cmd == "/retry":
        retry_key = str(action_value.get("retry_key") or "") if isinstance(action_value, dict) else ""
        payload = _get_retry_payload(retry_key)
        if not payload:
            return _toast_response("warning", "原指令缓存已过期，请直接重发消息")

        def _do_retry() -> None:
            try:
                p = payload["prompt"]
                _execute_prompt(
                    client=client,
                    config=config,
                    backend=backend,
                    chat_id=chat_id or payload["chat_id"],
                    open_id=open_id or payload.get("open_id", ""),
                    prompt=p,
                    title_text=p,
                    ack_summary=format_ack_summary(p, []),
                    workdir=workdir,
                    idle_sec=idle_sec,
                    downloaded_paths=[],
                    media_cfg=_media_settings(config),
                    chat_type="p2p",
                )
            except Exception as exc:
                LOGGER.exception("重试原指令失败")
                send_text(client, chat_id or payload["chat_id"], f"❌ 重试失败：{exc}")

        threading.Thread(target=_do_retry, daemon=True).start()
        return _toast_response("info", "正在重新执行原指令…")

    if cmd in _CLEAR_CMDS:
        _reset_shared_session(backend)
        history_options = _list_session_history_options(backend)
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
                        history_options=history_options,
                    )
                except Exception:
                    LOGGER.exception("发送新会话确认卡片失败")

        threading.Thread(target=_after_new, daemon=True).start()
        return _toast_response("success", "已开启新会话")

    if cmd == "/switch" or (action_tag == "select_static" and action_option):
        switched = _switch_to_session(backend, action_option)
        if switched is None:
            LOGGER.info(
                "卡片下拉切换: open_id=%s option=%s 未找到对应会话",
                open_id,
                action_option,
            )
            return _toast_response("warning", "该历史会话已过期或不存在")
        LOGGER.info(
            "卡片下拉切换: open_id=%s target=%s mode=%s",
            open_id,
            switched["id"],
            switched.get("mode"),
        )
        return _toast_response("success", _format_before_toast(switched))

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
        return _toast_response("success", _format_before_toast(restored))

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
            try:
                _recover_orphaned_card(client)
            except Exception:
                LOGGER.exception("启动恢复中断卡片失败")
            chat_id = _last_chat_id or _load_last_chat_id()
            if not chat_id:
                return
            try:
                if config.get("card_session_actions"):
                    send_action_card(
                        client,
                        chat_id,
                        "✅ 桥接服务已启动，正在连接飞书…",
                        history_options=_list_session_history_options(get_backend(config)),
                    )
                else:
                    send_text(client, chat_id, "✅ 桥接服务已启动，正在连接飞书…")
            except Exception:
                LOGGER.exception("发送启动通知失败")

        threading.Thread(target=_send_startup_notice, daemon=True).start()
    ws_client.start()
