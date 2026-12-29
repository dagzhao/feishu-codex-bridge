"""单卡原位演变与 CardKit 2.0 纯事件驱动流式会话管理（严格 Append-Only 步骤与正文 + 自动降级 patch）。"""

from __future__ import annotations

import logging
import re
import threading
import time
import unicodedata
from datetime import datetime
from typing import Callable, Optional

import lark_oapi as lark

from .feishu import (
    DEFAULT_DOC_BUTTON_THRESHOLD,
    DEFAULT_DOC_THRESHOLD,
    DEFAULT_LONG_CODE_LINES,
    _extract_doc_title,
    _format_duration_tag,
    _sanitize_card_markdown,
    _send_interactive_card,
    _serialize_card_and_check_limits,
    build_card_header,
    build_continue_task_column,
    build_doc_card,
    build_result_card,
    build_safe_doc_summary,
    build_save_doc_column,
    build_session_action_elements,
    build_stop_confirm_columns,
    build_stop_task_column,
    create_cardkit_card,
    create_feishu_doc,
    insert_cardkit_elements,
    patch_interactive_card,
    send_card,
    send_cardkit_message,
    send_doc_card,
    short_model_name,
    stream_cardkit_element_content,
    update_cardkit_card,
    update_cardkit_element,
    update_cardkit_settings,
)

LOGGER = logging.getLogger("feishu_codex_bridge.streaming")

ACTIVE_STEP_ELEMENT_ID = "active_step_md"
STREAM_ELEMENT_ID = "stream_md"
STOP_ACTIONS_ELEMENT_ID = "stop_actions_row"
STOP_CONFIRM_TIMEOUT_SEC = 10.0

DEFAULT_LONG_TASK_NOTIFY_SEC = 60.0
MAX_RECORDED_STEPS = 40
# 进度卡最多动态插入的已完成步骤行（每行含嵌套文本/图标共 8 个 tag 组件，20 行=160，留足 200 上限余量）
MAX_DISPLAYED_STEP_ROWS = 20
# CardKit 动态插行连续失败上限：超限后改一次性全量同步并停用插行，避免长任务期间无限重试
MAX_INSERT_FAILURES = 3
# 流式预览正文字数上限：超限时仅在末尾追加一次提示并冻结该元素，严格保持 Append-Only 前缀不变
MAX_STREAM_PREVIEW_CHARS = 3800
_STREAM_CAPPED_NOTICE = "\n\n…（内容较长，正在继续生成，完成后将呈现完整排版）"
# 进度卡步骤行纯文本最大宽度安全上限（客户端通过 div.text.lines=1 按屏幕实际像素自动单行省略）
MAX_STEP_PLAIN_WIDTH = 120
# 活动状态行（markdown）最大视觉宽度：去掉冗余钟点后手机端仍有充裕单行空间
MAX_ACTIVE_STEP_DISPLAY_WIDTH = 34
# 单行命令参数最大视觉宽度（ASCII 计 1，中文全角计 2），供 Markdown 折叠轨迹与兼容场景使用
MAX_TOOL_DETAIL_DISPLAY_WIDTH = 24
# 单行工具标签整体视觉宽度上限（含中文工具名前缀与反引号）
MAX_TOOL_LABEL_DISPLAY_WIDTH = 26

_LEADING_CD_RE = re.compile(r"^\s*cd\s+(?:\"[^\"]+\"|'[^']+'|\S+)\s*&&\s*")
_MD_INLINE_ESCAPE_RE = re.compile(r"([\\*_~`\[\]<>])")

# 常用工具名 -> 简洁中文动作描述
_TOOL_LABELS = {
    "run_command": "执行命令",
    "bash": "执行命令",
    "shell": "执行命令",
    "read_file": "读取文件",
    "view_file": "读取文件",
    "read": "读取文件",
    "edit_file": "编辑文件",
    "replace_file_content": "编辑文件",
    "multi_replace_file_content": "编辑文件",
    "edit": "编辑文件",
    "apply_patch": "应用补丁",
    "write_file": "写入文件",
    "write_to_file": "写入文件",
    "write": "写入文件",
    "grep_search": "搜索代码",
    "grep": "搜索代码",
    "glob": "查找文件",
    "find_by_name": "查找文件",
    "list_dir": "查看目录",
    "ls": "查看目录",
    "search_web": "联网搜索",
    "websearch": "联网搜索",
    "web_search": "联网搜索",
    "webfetch": "读取网页",
    "web_fetch": "读取网页",
    "read_url_content": "读取网页",
    "invoke_subagent": "调用子代理",
    "agent": "调用子代理",
    "subagent": "调用子代理",
    "update_steps": "更新任务清单",
    "todo_write": "更新任务清单",
    "manage_task": "管理后台任务",
    "send_message": "发送消息",
    "schedule": "调度任务",
    "ask_question": "确认问题",
}


def _char_display_width(ch: str) -> int:
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _truncate_display_width(text: str, max_width: int = MAX_TOOL_DETAIL_DISPLAY_WIDTH) -> str:
    """按视觉宽度（全角中文=2、ASCII=1）截断，超出部分以 `...` 结尾，兼顾手机与电脑单行排版。"""
    total = sum(_char_display_width(ch) for ch in text)
    if total <= max_width:
        return text
    budget = max(1, max_width - 3)
    out: list[str] = []
    used = 0
    for ch in text:
        w = _char_display_width(ch)
        if used + w > budget:
            break
        out.append(ch)
        used += w
    return "".join(out).rstrip().rstrip(".") + "..."


def _clean_tool_detail(tool_name: str, detail: str = "") -> tuple[str, str, str]:
    """规范化工具键名、中文动作名与参数摘要（命令自动剥离冗余 `cd ... &&` 前缀）。"""
    key = (tool_name or "").strip().lower()
    label = _TOOL_LABELS.get(key) or tool_name or "执行操作"
    clean_detail = " ".join((detail or "").split()).strip()
    if key in ("run_command", "bash", "shell") and clean_detail:
        stripped = _LEADING_CD_RE.sub("", clean_detail).strip()
        if stripped:
            clean_detail = stripped
    return key, label, clean_detail


def _format_tool_variants(tool_name: str, detail: str = "") -> tuple[str, str, str]:
    """一次清洗工具参数并派生三种展示文案：(markdown 折叠标签, 进度卡纯文本标签, 活动行截断标签)。"""
    key, label, clean_detail = _clean_tool_detail(tool_name, detail)
    if not clean_detail:
        return label, label, label

    is_cmd = key in ("run_command", "bash", "shell")
    md_detail = clean_detail.replace("`", "'")
    if is_cmd:
        md_label = f"`{_truncate_display_width(md_detail, MAX_TOOL_DETAIL_DISPLAY_WIDTH)}`"
        plain_label = _truncate_display_width(clean_detail, MAX_STEP_PLAIN_WIDTH)
        active_label = _truncate_display_width(clean_detail, MAX_ACTIVE_STEP_DISPLAY_WIDTH)
        return md_label, plain_label, active_label

    prefix = f"{label}："
    prefix_width = sum(_char_display_width(ch) for ch in prefix)
    detail_budget = max(
        4,
        min(
            MAX_TOOL_DETAIL_DISPLAY_WIDTH,
            MAX_TOOL_LABEL_DISPLAY_WIDTH - prefix_width - 2,
        ),
    )
    md_label = f"{prefix}`{_truncate_display_width(md_detail, detail_budget)}`"
    plain_full = f"{label} · {clean_detail}"
    plain_label = _truncate_display_width(plain_full, MAX_STEP_PLAIN_WIDTH)
    active_label = _truncate_display_width(plain_full, MAX_ACTIVE_STEP_DISPLAY_WIDTH)
    return md_label, plain_label, active_label


def format_step_plain_label(
    tool_name: str,
    detail: str = "",
    *,
    max_width: int = MAX_STEP_PLAIN_WIDTH,
) -> str:
    """生成用于进度卡原生单行省略（`div` + `plain_text` + `lines: 1`）的纯净步骤文案。"""
    key, label, clean_detail = _clean_tool_detail(tool_name, detail)
    if not clean_detail:
        return label
    if key in ("run_command", "bash", "shell"):
        return _truncate_display_width(clean_detail, max_width)
    return _truncate_display_width(f"{label} · {clean_detail}", max_width)


def _escape_md_inline(text: str) -> str:
    return _MD_INLINE_ESCAPE_RE.sub(r"\\\1", text)


def format_tool_label(tool_name: str, detail: str = "") -> str:
    """把底层工具名和参数摘要格式化为适合 Markdown 列表阅读的简短描述。"""
    md_label, _, _ = _format_tool_variants(tool_name, detail)
    return md_label


def build_step_row_element(
    row_idx: int,
    label: str,
    duration_sec: float | None = None,
) -> dict:
    """构造单行已完成步骤的 2 列流水线布局：左侧定宽绿勾+灰色耗时，右侧原生单行自适应省略。"""
    dur_text = _format_duration_tag(duration_sec) if duration_sec is not None else "--"
    return {
        "tag": "column_set",
        "element_id": f"step_row_{row_idx}",
        "flex_mode": "none",
        "horizontal_spacing": "8px",
        "horizontal_align": "left",
        "columns": [
            {
                "tag": "column",
                "width": "66px",
                "vertical_align": "center",
                "elements": [
                    {
                        "tag": "div",
                        "icon": {
                            "tag": "standard_icon",
                            "token": "done_outlined",
                            "color": "green",
                        },
                        "text": {
                            "tag": "plain_text",
                            "content": dur_text,
                            "text_size": "notation",
                            "text_color": "grey",
                            "lines": 1,
                        },
                    }
                ],
            },
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "vertical_align": "center",
                "elements": [
                    {
                        "tag": "div",
                        "text": {
                            "tag": "plain_text",
                            "content": label,
                            "text_size": "normal",
                            "text_color": "default",
                            "lines": 1,
                        },
                    }
                ],
            },
        ],
    }


def adaptive_flush_interval(elapsed_sec: float) -> float:
    """仅用于合并高频连续事件流的最小防抖间隔（无新事件时绝不主动轮询刷新）。"""
    if elapsed_sec < 30.0:
        return 0.6
    if elapsed_sec < 180.0:
        return 1.5
    return 3.0


class TaskStreamSession:
    """管理单次任务在飞书的纯事件驱动卡片生命周期。

    设计原则（针对 CardKit 2.0 增量渲染与双端对齐深度优化）：
    - **纯事件订阅，无空闲轮询**：直接消费后端实时推送事件；无新数据时零 API 调用、卡片完全静止。
    - **增量插行 + 左置定宽耗时 + 原生单行自适应 + 正文严格 Append-Only**：
      1. 每完成一步，调用 `card_element.create(insert_before="active_step_md")` 插入一行独立 2 列
         `column_set`（左侧定宽 `66px` 原生绿勾 + 12px 灰色耗时，右侧 `div` + `lines: 1` 全宽自适应单行省略），
         绝不触碰前面已渲染的行、零重刷，桌面端不留空洞、手机端不折行；
      2. `active_step_md`：仅展示当前正在执行的 1 行轻量灰色状态（如 `⏳ ...` / `⋯ 正在思考下一步…`）；
      3. `stream_md`：严格前缀纯追加 AI 回复正文（超 3800 字时在末尾追加一次提示并冻结，绝不裁切开头）。
    - **自动降级**：若未开通 `cardkit:card:write`，自动平滑降级为 `im.v1.message.patch`。
    - **长短任务分流**：短任务（<60s）原位定稿；长任务（≥60s）原进度卡收口 + 新发引用回复卡触发推送。
    """

    def __init__(
        self,
        client: lark.Client,
        chat_id: str,
        *,
        backend_label: str,
        task_id: str,
        prompt_preview: str,
        config: dict,
        reply_to_message_id: str = "",
        existing_message_id: str | None = None,
        on_card_ready: Optional[Callable[[str | None, str | None], None]] = None,
        theme_color: str = "blue",
        model_label: str = "",
    ) -> None:
        self.client = client
        self.model_label = model_label
        self.chat_id = chat_id
        self.backend_label = backend_label
        self.task_id = task_id
        self.prompt_preview = prompt_preview
        self.config = config or {}
        self.reply_to_message_id = reply_to_message_id
        self.on_card_ready = on_card_ready
        self.theme_color = str(self.config.get("card_theme_color") or theme_color or "blue")

        self.streaming_enabled = bool(self.config.get("streaming_enabled", True))
        self.long_task_notify_sec = float(
            self.config.get("long_task_notify_sec", DEFAULT_LONG_TASK_NOTIFY_SEC)
        )

        self.card_id: str | None = None
        self.message_id: str | None = existing_message_id
        self._seq: int = 0
        self._mode: str = "none"  # "cardkit" | "patch" | "none"

        self.started_at = time.monotonic()
        self.last_event_at = self.started_at
        self._last_flush_at = 0.0
        self._last_pushed_active = ""
        self._last_pushed_stream = ""

        self.phase: str = "thinking"
        self.current_action: str = "正在分析指令…"
        self.steps: list[dict] = []
        self._active_steps: list[dict] = []
        self._completed_rows: list[dict] = []
        self._pushed_row_count: int = 0
        self._insert_fail_count: int = 0
        self._insert_disabled: bool = False
        self._stream_chunks: list[str] = []
        self._stream_capped: bool = False
        self._stream_cap_text: str = ""
        self._dirty_steps: bool = False
        self._dirty_active: bool = False
        self._dirty_stream: bool = False
        self._flushing: bool = False
        self._closed: bool = False
        self._confirming_stop: bool = False

        # _lock 仅保护内存状态（毫秒级极速释放，绝不在锁内做网络 I/O）
        # _push_lock 仅串行化出站 CardKit/patch 请求，确保 sequence 单调且定稿不与流式更新竞态
        self._lock = threading.Lock()
        self._push_lock = threading.Lock()
        self._idle_ev = threading.Event()
        self._idle_ev.set()
        self._debounce_timer: threading.Timer | None = None
        self._stop_confirm_timer: threading.Timer | None = None

    def wait_for_flush(self, timeout: float = 2.0) -> bool:
        """等待当前已派发的后台刷新完成（便于测试与收尾同步）。"""
        return self._idle_ev.wait(timeout=timeout)

    @property
    def streamed_text(self) -> str:
        return "".join(self._stream_chunks)

    @property
    def elapsed_sec(self) -> float:
        return max(0.0, time.monotonic() - self.started_at)

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _build_active_step_markdown(self) -> str:
        """仅展示当前正在执行的 1~N 个活动步骤或轻量阶段提示（始终非空以满足 CardKit 校验）。"""
        if self._active_steps:
            lines = []
            for st in self._active_steps[-3:]:
                text = st.get("active_label") or st.get("plain_label") or st["label"]
                lines.append(f"<font color='grey'>⏳ {_escape_md_inline(text)}</font>")
            return "\n".join(lines)
        if self.phase == "responding":
            return "<font color='grey'>✍️ 正在生成回复…</font>"
        return f"<font color='grey'>⋯ {_escape_md_inline(self.current_action or '正在思考…')}</font>"

    def _build_stream_markdown(self) -> str:
        """构建严格 Append-Only 的流式正文；超长时在已有前缀末尾追加一次提示并冻结，绝不截断开头。"""
        if self._stream_capped:
            return self._stream_cap_text
        if not self._stream_chunks:
            return ""
        raw = "".join(self._stream_chunks)
        if not raw.strip():
            return ""
        safe = _sanitize_card_markdown(raw)
        if len(safe) > MAX_STREAM_PREVIEW_CHARS:
            base = self._last_pushed_stream if self._last_pushed_stream else safe[:MAX_STREAM_PREVIEW_CHARS]
            self._stream_capped = True
            self._stream_cap_text = base + _STREAM_CAPPED_NOTICE
            self._stream_chunks.clear()
            return self._stream_cap_text
        return safe

    def _build_stop_actions_row(self) -> dict:
        cols = (
            build_stop_confirm_columns(self.task_id)
            if self._confirming_stop
            else [build_stop_task_column(self.task_id)]
        )
        return {
            "tag": "column_set",
            "element_id": STOP_ACTIONS_ELEMENT_ID,
            "flex_mode": "flow",
            "horizontal_spacing": "default",
            "columns": cols,
        }

    def set_stop_confirming(
        self,
        confirming: bool,
        *,
        auto_revert_sec: float = STOP_CONFIRM_TIMEOUT_SEC,
    ) -> bool:
        """在进度卡底栏切换「两段式停止确认」状态（主焦点「继续运行」在左，「确认停止」在右）。"""
        target = bool(confirming)
        with self._lock:
            if self._closed or self._mode == "none":
                return False
            if self._stop_confirm_timer is not None:
                self._stop_confirm_timer.cancel()
                self._stop_confirm_timer = None
            prev_confirming = self._confirming_stop
            self._confirming_stop = target
            if self._confirming_stop and auto_revert_sec > 0:
                timer = threading.Timer(
                    auto_revert_sec,
                    self.set_stop_confirming,
                    args=(False,),
                    kwargs={"auto_revert_sec": 0.0},
                )
                timer.daemon = True
                self._stop_confirm_timer = timer
                timer.start()

        # 在 _push_lock 内重新读取最新状态与 _closed，避免并发点击乱序或与 finish() 竞态
        with self._push_lock:
            with self._lock:
                if self._closed or self._mode == "none":
                    return False
                mode = self._mode
                card_id = self.card_id
                message_id = self.message_id
                current_state = self._confirming_stop
                action_row = self._build_stop_actions_row()
                patch_card = (
                    self._build_progress_card(streaming_mode=False)
                    if (mode == "patch" and message_id)
                    else None
                )
            ok = False
            if mode == "cardkit" and card_id:
                ok = update_cardkit_element(
                    self.client,
                    card_id,
                    STOP_ACTIONS_ELEMENT_ID,
                    action_row,
                    self._next_seq(),
                )
            elif mode == "patch" and message_id and patch_card is not None:
                ok = patch_interactive_card(self.client, message_id, patch_card)
            if not ok:
                with self._lock:
                    if not self._closed and self._confirming_stop == current_state:
                        self._confirming_stop = prev_confirming
                        if self._stop_confirm_timer is not None:
                            self._stop_confirm_timer.cancel()
                            self._stop_confirm_timer = None
            return ok

    def _build_progress_card(
        self,
        *,
        streaming_mode: bool = False,
        active_md: str | None = None,
        stream_md: str | None = None,
    ) -> dict:
        if active_md is None:
            active_md = self._build_active_step_markdown()
        if stream_md is None:
            stream_md = self._build_stream_markdown()

        config_block: dict = {"update_multi": True, "width_mode": "default"}
        if streaming_mode:
            config_block["streaming_mode"] = True
            config_block["streaming_config"] = {
                "print_frequency_ms": {"default": 50},
                "print_step": {"default": 4},
                "print_strategy": "fast",
            }
            config_block["summary"] = {"content": f"{self.backend_label} 生成中…"}

        elements: list[dict] = [
            *self._completed_rows,
            {
                "tag": "markdown",
                "element_id": ACTIVE_STEP_ELEMENT_ID,
                "content": active_md,
            },
            {
                "tag": "markdown",
                "element_id": STREAM_ELEMENT_ID,
                "content": stream_md,
            },
            {"tag": "hr"},
            self._build_stop_actions_row(),
        ]
        return {
            "schema": "2.0",
            "config": config_block,
            "header": build_card_header(
                f"🧠 {self.backend_label} 处理中",
                template=self.theme_color,
                subtitle=self.model_label,
            ),
            "body": {"vertical_spacing": "4px", "elements": elements},
        }

    def format_steps_markdown(self) -> tuple[str, int]:
        """将已记录的工具执行轨迹格式化为 Markdown 列表（用于最终卡片折叠面板）。"""
        if not self.steps:
            return "", 0
        lines = []
        for idx, st in enumerate(self.steps, start=1):
            mark = "✅" if st["done"] else "⏹"
            dur = f" · {_format_duration_tag(st['duration'])}" if st.get("duration") else ""
            lines.append(f"{idx}. {mark} `{st['time']}` {st['label']}{dur}")
        return "\n".join(lines), len(self.steps)

    def start(self) -> None:
        """发送初始进度卡片（无冗余指令引用、无定时轮询，纯事件驱动）。"""
        if not hasattr(self.client, "im"):
            return
        with self._lock:
            init_active = self._build_active_step_markdown()
            init_stream = self._build_stream_markdown()
            if self.message_id:
                self._mode = "patch"
                card = self._build_progress_card(
                    streaming_mode=False, active_md=init_active, stream_md=init_stream
                )
                patch_interactive_card(self.client, self.message_id, card)
            elif self.streaming_enabled:
                card = self._build_progress_card(
                    streaming_mode=True, active_md=init_active, stream_md=init_stream
                )
                cid = create_cardkit_card(self.client, card)
                if cid:
                    msg_id = send_cardkit_message(
                        self.client,
                        self.chat_id,
                        cid,
                        reply_to_message_id=self.reply_to_message_id,
                    )
                    if msg_id:
                        self.card_id = cid
                        self.message_id = msg_id
                        self._mode = "cardkit"
                if self._mode == "none":
                    patch_card = self._build_progress_card(
                        streaming_mode=False, active_md=init_active, stream_md=init_stream
                    )
                    msg_id = _send_interactive_card(
                        self.client,
                        self.chat_id,
                        patch_card,
                        reply_to_message_id=self.reply_to_message_id,
                    )
                    if msg_id:
                        self.message_id = msg_id
                        self._mode = "patch"
            else:
                patch_card = self._build_progress_card(
                    streaming_mode=False, active_md=init_active, stream_md=init_stream
                )
                msg_id = _send_interactive_card(
                    self.client,
                    self.chat_id,
                    patch_card,
                    reply_to_message_id=self.reply_to_message_id,
                )
                if msg_id:
                    self.message_id = msg_id
                    self._mode = "patch"

            if self._mode != "none":
                self._last_flush_at = time.monotonic()
                self._last_pushed_active = init_active
                self._last_pushed_stream = init_stream

        if self.on_card_ready and (self.message_id or self.card_id):
            try:
                self.on_card_ready(self.message_id, self.card_id)
            except Exception:
                LOGGER.debug("on_card_ready 回调失败", exc_info=True)

    def handle_event(self, ev: dict) -> None:
        """事件订阅回调：仅在收到真实事件（工具步骤或正文增量）时才触发更新。"""
        if not isinstance(ev, dict):
            return
        now = time.monotonic()
        immediate = False
        has_change = False

        with self._lock:
            if self._closed or self._mode == "none":
                return
            self.last_event_at = now
            etype = ev.get("type")

            if etype == "tool_start":
                raw_tool = str(ev.get("tool") or "")
                raw_detail = str(ev.get("detail") or "")
                label, plain_label, active_label = _format_tool_variants(raw_tool, raw_detail)
                call_id = str(ev.get("call_id") or "")
                self.phase = "tool"
                self.current_action = plain_label
                ts = datetime.now().strftime("%H:%M:%S")
                step = {
                    "call_id": call_id,
                    "time": ts,
                    "label": label,
                    "plain_label": plain_label,
                    "active_label": active_label,
                    "done": False,
                    "duration": None,
                }
                self.steps.append(step)
                if len(self.steps) > MAX_RECORDED_STEPS:
                    self.steps = self.steps[-MAX_RECORDED_STEPS:]
                self._active_steps.append(step)
                self._dirty_active = True
                has_change = True
                immediate = True
            elif etype == "tool_done":
                dur = ev.get("duration")
                call_id = str(ev.get("call_id") or "")
                matched = None
                if call_id:
                    for idx, st in enumerate(self._active_steps):
                        if st.get("call_id") == call_id:
                            matched = self._active_steps.pop(idx)
                            break
                if matched is None and self._active_steps:
                    matched = self._active_steps.pop(0)
                if matched is not None:
                    matched["done"] = True
                    if dur is not None:
                        matched["duration"] = float(dur)
                    # 生成独立的 2 列流水线步骤行（左置定宽绿勾+耗时，右侧原生单行省略），后续 insert_before 增量插入
                    if len(self._completed_rows) < MAX_DISPLAYED_STEP_ROWS:
                        row_elem = build_step_row_element(
                            len(self._completed_rows) + 1,
                            matched.get("plain_label") or matched["label"],
                            matched.get("duration"),
                        )
                        self._completed_rows.append(row_elem)
                        self._dirty_steps = True
                if not self._active_steps:
                    self.phase = "thinking"
                    self.current_action = "正在思考下一步…"
                self._dirty_active = True
                has_change = True
            elif etype == "text_delta":
                delta = str(ev.get("delta") or "")
                if delta:
                    prev_phase = self.phase
                    self.phase = "responding"
                    self.current_action = "正在生成回复…"
                    if not self._stream_capped:
                        self._stream_chunks.append(delta)
                        self._dirty_stream = True
                    if prev_phase != "responding":
                        self._dirty_active = True
                    if not self._stream_capped or prev_phase != "responding":
                        has_change = True
            elif etype == "model":
                # 自动降级到备用模型：仅更新内存里的简称，供最终卡片显示实际使用的模型
                label = short_model_name(ev.get("model"))
                if label:
                    self.model_label = label
            elif etype == "status":
                msg = str(ev.get("message") or "").strip()
                if msg:
                    self.current_action = msg
                    self._dirty_active = True
                    has_change = True

        if has_change:
            self._schedule_or_flush(immediate=immediate)

    def _schedule_or_flush(
        self,
        *,
        immediate: bool = False,
        min_delay: float = 0.0,
    ) -> None:
        """高频事件流防抖合并并统一异步派发；绝不在事件读取线程内同步执行 HTTP。"""
        spawn_now = False
        with self._lock:
            if self._closed or self._mode == "none" or self._flushing:
                return
            now = time.monotonic()
            min_gap = 0.25 if immediate else adaptive_flush_interval(self.elapsed_sec)
            wait_sec = max(min_delay, min_gap - (now - self._last_flush_at))
            if wait_sec <= 0:
                if self._debounce_timer is not None:
                    self._debounce_timer.cancel()
                    self._debounce_timer = None
                self._flushing = True
                self._idle_ev.clear()
                spawn_now = True
            elif self._debounce_timer is None:
                timer = threading.Timer(wait_sec, self._flush_pending)
                timer.daemon = True
                self._debounce_timer = timer
                timer.start()

        if spawn_now:
            t = threading.Thread(
                target=self._flush_pending,
                kwargs={"_already_marked": True},
                daemon=True,
            )
            t.start()

    def _flush_pending(self, *, _already_marked: bool = False) -> None:
        """只向发生变化的部分推送增量更新（锁内极速快照、后台线程锁外发 HTTP，带插行失败退避上限）。"""
        has_more = False
        retry_delay = 0.0
        with self._push_lock:
            with self._lock:
                if self._debounce_timer is not None:
                    self._debounce_timer.cancel()
                    self._debounce_timer = None
                if self._closed or self._mode == "none":
                    if _already_marked:
                        self._flushing = False
                        self._idle_ev.set()
                    return
                if not _already_marked:
                    if self._flushing:
                        return
                    self._flushing = True
                    self._idle_ev.clear()
                if not (self._dirty_steps or self._dirty_active or self._dirty_stream):
                    self._flushing = False
                    self._idle_ev.set()
                    return

                mode = self._mode
                card_id = self.card_id
                message_id = self.message_id
                need_steps = self._dirty_steps and not self._insert_disabled
                need_active = self._dirty_active
                need_stream = self._dirty_stream

                new_rows = list(self._completed_rows[self._pushed_row_count :]) if need_steps else []
                active_md = self._build_active_step_markdown() if (need_active or mode == "patch") else ""
                stream_md = self._build_stream_markdown() if (need_stream or mode == "patch") else ""

                self._dirty_steps = False
                self._dirty_active = False
                self._dirty_stream = False

                push_active = bool(need_active and active_md and active_md != self._last_pushed_active)
                push_stream = bool(need_stream and stream_md and stream_md != self._last_pushed_stream)
                patch_card: dict | None = None
                patch_row_count = len(self._completed_rows)
                if mode == "patch" and message_id:
                    if (
                        new_rows
                        or active_md != self._last_pushed_active
                        or stream_md != self._last_pushed_stream
                    ):
                        patch_card = self._build_progress_card(
                            streaming_mode=False,
                            active_md=active_md,
                            stream_md=stream_md,
                        )
                fallback_full_card: dict | None = None
                if (
                    mode == "cardkit"
                    and card_id
                    and new_rows
                    and self._insert_fail_count + 1 >= MAX_INSERT_FAILURES
                ):
                    fallback_full_card = self._build_progress_card(
                        streaming_mode=True,
                        active_md=active_md or self._build_active_step_markdown(),
                        stream_md=stream_md or self._build_stream_markdown(),
                    )

            inserted_ok = False
            fallback_synced = False
            try:
                # 以下网络请求全部在 self._lock 之外且在后台线程执行，绝不阻塞事件读取线程
                if mode == "cardkit" and card_id:
                    if new_rows:
                        inserted_ok = insert_cardkit_elements(
                            self.client,
                            card_id,
                            ACTIVE_STEP_ELEMENT_ID,
                            new_rows,
                            self._next_seq(),
                        )
                        if not inserted_ok and fallback_full_card is not None:
                            fallback_synced = update_cardkit_card(
                                self.client,
                                card_id,
                                fallback_full_card,
                                self._next_seq(),
                            )
                    if push_active and not fallback_synced:
                        stream_cardkit_element_content(
                            self.client, card_id, ACTIVE_STEP_ELEMENT_ID, active_md, self._next_seq()
                        )
                    if push_stream and not fallback_synced:
                        stream_cardkit_element_content(
                            self.client, card_id, STREAM_ELEMENT_ID, stream_md, self._next_seq()
                        )
                elif mode == "patch" and message_id and patch_card is not None:
                    patch_interactive_card(self.client, message_id, patch_card)
            finally:
                with self._lock:
                    self._flushing = False
                    self._last_flush_at = time.monotonic()
                    if mode == "cardkit" and card_id:
                        if new_rows:
                            if inserted_ok:
                                self._insert_fail_count = 0
                                self._pushed_row_count += len(new_rows)
                            else:
                                self._insert_fail_count += 1
                                if self._insert_fail_count >= MAX_INSERT_FAILURES:
                                    self._insert_disabled = True
                                    if fallback_synced:
                                        self._pushed_row_count = patch_row_count
                                    LOGGER.warning(
                                        "CardKit 动态插行连续失败 %d 次，已停止重试（全量同步=%s）",
                                        self._insert_fail_count,
                                        fallback_synced,
                                    )
                                else:
                                    self._dirty_steps = True
                                    retry_delay = min(8.0, float(2 ** self._insert_fail_count))
                        if push_active or fallback_synced:
                            if active_md:
                                self._last_pushed_active = active_md
                        if push_stream or fallback_synced:
                            if stream_md:
                                self._last_pushed_stream = stream_md
                    elif mode == "patch" and message_id and patch_card is not None:
                        self._pushed_row_count = patch_row_count
                        self._last_pushed_active = active_md
                        self._last_pushed_stream = stream_md
                    has_more = (
                        not self._closed
                        and (
                            (self._dirty_steps and not self._insert_disabled)
                            or self._dirty_active
                            or self._dirty_stream
                        )
                    )
                    self._idle_ev.set()

        if has_more:
            self._schedule_or_flush(immediate=False, min_delay=retry_delay)

    def _close_streaming_progress_card(
        self,
        card: dict,
        *,
        _serialized_content: str | None = None,
    ) -> bool:
        """将当前进度卡片原位更新为目标定稿卡片（CardKit 显式关闭 streaming_mode，可复用已序列化 JSON）。"""
        with self._push_lock:
            if self._mode == "cardkit" and self.card_id:
                update_cardkit_settings(
                    self.client,
                    self.card_id,
                    {"streaming_mode": False},
                    self._next_seq(),
                )
                cfg = card.get("config")
                if isinstance(cfg, dict) and cfg.get("streaming_mode") is False:
                    final_card = card
                    serialized = _serialized_content
                else:
                    final_card = dict(card)
                    new_cfg = dict(cfg or {})
                    new_cfg["streaming_mode"] = False
                    final_card["config"] = new_cfg
                    serialized = None
                if update_cardkit_card(
                    self.client,
                    self.card_id,
                    final_card,
                    self._next_seq(),
                    _serialized_content=serialized,
                ):
                    return True
                if self.message_id:
                    return patch_interactive_card(
                        self.client,
                        self.message_id,
                        final_card,
                        _serialized_content=serialized,
                    )
                return False
            if self._mode == "patch" and self.message_id:
                return patch_interactive_card(
                    self.client,
                    self.message_id,
                    card,
                    _serialized_content=_serialized_content,
                )
            return False

    def finish(
        self,
        result_text: str,
        *,
        title: str,
        open_id: str = "",
        status: str = "",
        history_options: list[dict] | None = None,
        images: list[dict] | None = None,
        save_doc_key: str = "",
        include_continue_button: bool = False,
        send_card_fn=None,
        delivery_info: dict | None = None,
    ) -> str | None:
        """结束流式周期并按耗时智能分流交付最终结果，返回最终结果卡片的 message_id。"""
        deliver_card = send_card_fn or send_card
        if delivery_info is not None:
            delivery_info.setdefault("images_embedded", False)

        with self._lock:
            self._closed = True
            if self._debounce_timer is not None:
                self._debounce_timer.cancel()
                self._debounce_timer = None
            if self._stop_confirm_timer is not None:
                self._stop_confirm_timer.cancel()
                self._stop_confirm_timer = None
            elapsed = self.elapsed_sec
            steps_md, step_count = self.format_steps_markdown()

        show_session_actions = bool(self.config.get("card_session_actions", False))
        doc_threshold = int(self.config.get("doc_threshold", DEFAULT_DOC_THRESHOLD))
        doc_btn_threshold = int(
            self.config.get("doc_button_threshold", DEFAULT_DOC_BUTTON_THRESHOLD)
        )
        auto_create_doc = self.config.get("auto_create_doc", True)
        collapse_code_lines = int(
            self.config.get("collapse_code_lines", DEFAULT_LONG_CODE_LINES)
        )
        forced_width = str(self.config.get("card_width_mode") or "")

        extra_columns: list[dict] = []
        if include_continue_button:
            extra_columns.append(build_continue_task_column())
        if (
            save_doc_key
            and doc_btn_threshold > 0
            and doc_btn_threshold <= len(result_text) <= doc_threshold
            and status not in ("stopped", "timeout", "error")
        ):
            extra_columns.append(build_save_doc_column(save_doc_key))

        is_long_task = (
            self.long_task_notify_sec > 0
            and elapsed >= self.long_task_notify_sec
            and self._mode != "none"
        )

        # 长任务（>60s）：原进度卡收口为带语义图标的紧凑摘要，另发新引用回复卡触发推送！
        if is_long_task:
            status_icon, status_word = {
                "stopped": ("⏹", "已手动停止"),
                "timeout": ("⏱️", "已超时终止"),
                "error": ("❌", "执行出错"),
                "warning": ("⚠️", "执行异常"),
            }.get(status, ("✅", "已完成"))
            compact_md = (
                f"{status_icon} **任务{status_word}**（总耗时 `{_format_duration_tag(elapsed)}`）\n"
                f"> {self.prompt_preview}\n"
                "完整结果已作为最新消息发送至下方 ↓"
            )
            compact_card = {
                "schema": "2.0",
                "config": {"update_multi": True, "width_mode": "default", "streaming_mode": False},
                "body": {"elements": [{"tag": "markdown", "content": compact_md}]},
            }
            self._close_streaming_progress_card(compact_card)
            return deliver_card(
                self.client,
                self.chat_id,
                result_text,
                title=title,
                open_id=open_id,
                config=self.config,
                history_options=history_options,
                duration_sec=elapsed,
                status=status,
                backend_label=self.backend_label,
                steps_md=steps_md,
                step_count=step_count,
                images=images,
                extra_columns=extra_columns or None,
                reply_to_message_id=self.reply_to_message_id,
                delivery_info=delivery_info,
                theme_color=self.theme_color,
                model_label=self.model_label,
            )

        # 短任务（≤60s）：优先在同一张进度卡原位定稿，一问一卡零刷屏！
        if self._mode != "none":
            if len(result_text) > doc_threshold and auto_create_doc:
                try:
                    doc_title = _extract_doc_title(result_text, default=title)
                    doc_id, doc_url = create_feishu_doc(
                        self.client, doc_title, result_text, open_id=open_id
                    )
                    summary = build_safe_doc_summary(result_text)
                    doc_card = build_doc_card(
                        doc_url,
                        title,
                        summary,
                        duration_sec=elapsed,
                        steps_md=steps_md,
                        step_count=step_count,
                        show_session_actions=show_session_actions,
                        history_options=history_options if show_session_actions else None,
                        theme_color=self.theme_color,
                    )
                    if self._close_streaming_progress_card(doc_card):
                        LOGGER.info("短任务已原位定稿为云文档卡片: doc_id=%s", doc_id)
                        return self.message_id
                    doc_msg_id = send_doc_card(
                        self.client,
                        self.chat_id,
                        doc_url,
                        title,
                        summary,
                        duration_sec=elapsed,
                        steps_md=steps_md,
                        step_count=step_count,
                        show_session_actions=show_session_actions,
                        history_options=history_options if show_session_actions else None,
                        reply_to_message_id=self.reply_to_message_id,
                        theme_color=self.theme_color,
                    )
                    if doc_msg_id:
                        return doc_msg_id
                    LOGGER.warning("云文档卡片及文本降级发送均失败，回退常规卡片发送: doc_id=%s", doc_id)
                except Exception as exc:
                    LOGGER.warning("原位定稿建云文档失败，回退卡片渲染: %s", exc)

            final_card = build_result_card(
                result_text,
                title=title,
                status=status,
                duration_sec=elapsed,
                backend_label=self.backend_label,
                steps_md=steps_md,
                step_count=step_count,
                images=images,
                show_session_actions=show_session_actions,
                history_options=history_options,
                extra_columns=extra_columns or None,
                collapse_code_lines=collapse_code_lines,
                width_mode=forced_width,
                theme_color=self.theme_color,
                model_label=self.model_label,
            )
            if self._mode == "cardkit":
                final_card.setdefault("config", {})["streaming_mode"] = False
            fits, serialized_final, _ = _serialize_card_and_check_limits(final_card)
            if fits and self._close_streaming_progress_card(
                final_card, _serialized_content=serialized_final
            ):
                if delivery_info is not None and images:
                    delivery_info["images_embedded"] = True
                return self.message_id

            self._close_streaming_progress_card(
                {
                    "schema": "2.0",
                    "config": {"update_multi": True, "width_mode": "default", "streaming_mode": False},
                    "body": {
                        "elements": [
                            {
                                "tag": "markdown",
                                "content": f"✅ 任务已完成（耗时 `{_format_duration_tag(elapsed)}`），内容较长已分段/转文档发送至下方 ↓",
                            }
                        ]
                    },
                }
            )

        return deliver_card(
            self.client,
            self.chat_id,
            result_text,
            title=title,
            open_id=open_id,
            config=self.config,
            history_options=history_options,
            duration_sec=elapsed,
            status=status,
            backend_label=self.backend_label,
            steps_md=steps_md,
            step_count=step_count,
            images=images,
            extra_columns=extra_columns or None,
            reply_to_message_id=self.reply_to_message_id,
            delivery_info=delivery_info,
            theme_color=self.theme_color,
            model_label=self.model_label,
        )
