"""飞书客户端封装：消息解析、权限判断、Card JSON 2.0 / CardKit 流式卡片与云文档生成。"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from urllib.parse import quote, unquote

import lark_oapi as lark
from lark_oapi.api.im.v1.model.p2_im_message_receive_v1 import P2ImMessageReceiveV1

LOGGER = logging.getLogger("feishu_codex_bridge.feishu")

# Card JSON 2.0 官方安全红线（单卡 ~30KB / 200 元素 / 5 个原生表格）
MAX_CARD_JSON_BYTES = 28_000
MAX_CARD_ELEMENTS = 180
MAX_NATIVE_TABLES_PER_CARD = 5
DEFAULT_DOC_THRESHOLD = 1500
DEFAULT_DOC_BUTTON_THRESHOLD = 1200
DEFAULT_LONG_CODE_LINES = 35
MAX_CARD_TITLE_LEN = 22

_NON_IMAGE_KEY_MD_IMG_RE = re.compile(r"!\[([^\]]*)\]\((?!img_)([^)\r\n]+)\)")
_FILE_MD_LINK_RE = re.compile(r"(?<!!)\[([^\]]+)\]\((file://[^)\r\n]+)\)")
_FENCE_OPEN_RE = re.compile(r"^(\s*)(`{3,}|~{3,})([^\r\n]*)$")
_HEADING_LINE_RE = re.compile(r"^\s*(#{1,6})\s+(.+?)\s*$")
_ORDERED_LIST_ITEM_RE = re.compile(r"^\d+\.\s(.*)")
_WIN_ABS_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")
_INLINE_TOKEN_RE = re.compile(
    r"(`[^`\r\n]+`|\*\*[^*\r\n]+\*\*|~~[^~\r\n]+~~|\*[^*\r\n]+\*|\[([^\]]+)\]\((https?://[^)\r\n]+)\))"
)

# 飞书 Docx Code Block 常用语言枚举（lark docx v1 TextStyle.language）
_DOCX_CODE_LANG_MAP = {
    "plain": 1,
    "text": 1,
    "txt": 1,
    "bash": 7,
    "sh": 7,
    "shell": 60,
    "zsh": 60,
    "c": 10,
    "cpp": 9,
    "c++": 9,
    "css": 12,
    "dockerfile": 18,
    "go": 22,
    "golang": 22,
    "html": 24,
    "java": 29,
    "js": 30,
    "javascript": 30,
    "json": 28,
    "kotlin": 32,
    "lua": 36,
    "makefile": 38,
    "md": 39,
    "markdown": 39,
    "nginx": 40,
    "php": 43,
    "py": 49,
    "python": 49,
    "ruby": 52,
    "rust": 53,
    "sql": 56,
    "swift": 61,
    "toml": 66,
    "ts": 63,
    "typescript": 63,
    "xml": 66,
    "yaml": 67,
    "yml": 67,
}


def build_lark_client(config: dict) -> lark.Client:
    return (
        lark.Client.builder()
        .app_id(config["app_id"])
        .app_secret(config["app_secret"])
        .log_level(lark.LogLevel.INFO)
        .build()
    )


def _open_id_of(event: P2ImMessageReceiveV1) -> str:
    try:
        return event.event.sender.sender_id.open_id or ""
    except AttributeError:
        return ""


def open_id_of(event: P2ImMessageReceiveV1) -> str:
    return _open_id_of(event)


def is_allowed_ids(open_id: str, chat_id: str, config: dict) -> bool:
    allow_ids = set(config.get("allowed_open_ids", []))
    allow_chats = set(config.get("allowed_chat_ids", []))
    if (not allow_ids and not allow_chats) or open_id in allow_ids or chat_id in allow_chats:
        return True
    LOGGER.warning("拒绝未授权消息: open_id=%s chat_id=%s", open_id, chat_id)
    return False


def is_allowed(event: P2ImMessageReceiveV1, config: dict) -> bool:
    open_id = _open_id_of(event)
    chat_id = event.event.message.chat_id or ""
    return is_allowed_ids(open_id, chat_id, config)


def _post_to_text(parsed: dict) -> str:
    """把飞书富文本（post）消息体拍平成纯文本。

    结构：{"title": "", "content": [[{"tag": "text", "text": "..."}, ...], ...]}
    每个子列表是一个段落；@ 占位、图片、表情元素没有可读文字，直接丢弃。
    """
    blocks = parsed.get("content") or parsed.get("content_v2") or []
    if not isinstance(blocks, list):
        return ""
    lines = []
    title = str(parsed.get("title", "") or "").strip()
    if title:
        lines.append(title)
    for para in blocks:
        if not isinstance(para, list):
            continue
        parts = []
        for el in para:
            if not isinstance(el, dict):
                continue
            tag = el.get("tag")
            if tag in ("text", "a", "md", "code_block"):
                parts.append(str(el.get("text", "") or ""))
        line = "".join(parts).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def extract_text(event: P2ImMessageReceiveV1) -> str:
    try:
        raw = event.event.message.content or ""
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        parsed = {}
    if not isinstance(parsed, dict):
        return ""
    text = str(parsed.get("text", "") or "").strip()
    if not text and ("content" in parsed or "content_v2" in parsed):
        text = _post_to_text(parsed)
    while "<at " in text:
        start = text.find("<at ")
        end = text.find(">", start)
        if end == -1:
            break
        tag_end = text.find("</at>", end)
        if tag_end == -1:
            break
        text = text[:start] + text[tag_end + len("</at>"):]
    return text.strip()


def send_text(client: lark.Client, chat_id: str, text: str) -> str | None:
    """发送纯文本消息，成功返回 message_id。"""
    content = json.dumps({"text": text}, ensure_ascii=False)
    request = (
        lark.im.v1.CreateMessageRequest.builder()
        .receive_id_type("chat_id")
        .request_body(
            lark.im.v1.CreateMessageRequestBody.builder()
            .receive_id(chat_id)
            .msg_type("text")
            .content(content)
            .build()
        )
        .build()
    )
    response = client.im.v1.message.create(request)
    if not response.success():
        LOGGER.error("发送消息失败: code=%s msg=%s", response.code, response.msg)
        return None
    return getattr(getattr(response, "data", None), "message_id", None)


# ---------------------------------------------------------------------------
# Reaction & Push Follow-up（IM 轻量反馈与单聊快捷气泡）
# ---------------------------------------------------------------------------


def add_reaction(
    client: lark.Client,
    message_id: str,
    emoji_type: str = "Typing",
) -> str | None:
    """给用户消息添加表情表态（默认 Typing），返回 reaction_id；失败静默返回 None。"""
    if not message_id:
        return None
    try:
        req = (
            lark.im.v1.CreateMessageReactionRequest.builder()
            .message_id(message_id)
            .request_body(
                lark.im.v1.CreateMessageReactionRequestBody.builder()
                .reaction_type(lark.im.v1.Emoji.builder().emoji_type(emoji_type).build())
                .build()
            )
            .build()
        )
        resp = client.im.v1.message_reaction.create(req)
        if resp.success():
            return getattr(getattr(resp, "data", None), "reaction_id", None)
        LOGGER.debug(
            "添加消息表态失败: message_id=%s emoji=%s code=%s msg=%s",
            message_id,
            emoji_type,
            resp.code,
            resp.msg,
        )
    except Exception as exc:
        LOGGER.debug("添加消息表态异常: %s", exc)
    return None


def delete_reaction(client: lark.Client, message_id: str, reaction_id: str | None) -> bool:
    """移除之前添加的消息表情表态（尽最大努力，失败不抛错）。"""
    if not message_id or not reaction_id:
        return False
    try:
        req = (
            lark.im.v1.DeleteMessageReactionRequest.builder()
            .message_id(message_id)
            .reaction_id(reaction_id)
            .build()
        )
        resp = client.im.v1.message_reaction.delete(req)
        return bool(resp.success())
    except Exception as exc:
        LOGGER.debug("移除消息表态异常: %s", exc)
        return False


def push_follow_up(
    client: lark.Client,
    message_id: str,
    suggestions: list[str],
) -> bool:
    """在单聊机器人最新回复下方追加悬浮快捷跟随气泡（客户端 ≥ 7.20）。"""
    items = [s.strip() for s in suggestions if s and s.strip()][:3]
    if not message_id or not items:
        return False
    try:
        follow_ups = [
            lark.im.v1.FollowUp.builder().content(text).build()
            for text in items
        ]
        req = (
            lark.im.v1.PushFollowUpMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                lark.im.v1.PushFollowUpMessageRequestBody.builder()
                .follow_ups(follow_ups)
                .build()
            )
            .build()
        )
        resp = client.im.v1.message.push_follow_up(req)
        if resp.success():
            return True
        LOGGER.debug(
            "推送跟随气泡失败: message_id=%s code=%s msg=%s",
            message_id,
            resp.code,
            resp.msg,
        )
    except Exception as exc:
        LOGGER.debug("推送跟随气泡异常: %s", exc)
    return False


# ---------------------------------------------------------------------------
# Markdown 净化、表格/代码块切分与 Card JSON 2.0 组件构造
# ---------------------------------------------------------------------------


def _format_duration_tag(duration_sec: float | None) -> str:
    """把秒数格式化为适合卡片右上角胶囊的简短耗时文案。"""
    if duration_sec is None or duration_sec < 0:
        return ""
    if duration_sec < 60:
        return f"{duration_sec:.1f}s" if duration_sec < 10 else f"{int(round(duration_sec))}s"
    mins, secs = divmod(int(round(duration_sec)), 60)
    if mins < 60:
        return f"{mins}m{secs:02d}s" if secs else f"{mins}m"
    hours, mins = divmod(mins, 60)
    return f"{hours}h{mins:02d}m"


def _normalize_file_links(text: str) -> str:
    """把飞书内点不开的 `[label](file:///path#L10-L20)` 转成清爽行内代码（保护代码块）。"""
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    def _repl(match: re.Match) -> str:
        label = match.group(1).strip()
        raw_uri = match.group(2).strip()
        anchor = ""
        if "#" in raw_uri:
            _, frag = raw_uri.split("#", 1)
            m_line = re.fullmatch(r"L(\d+)(?:-L?(\d+))?", frag, re.IGNORECASE)
            if m_line:
                anchor = f":{m_line.group(1)}-{m_line.group(2)}" if m_line.group(2) else f":{m_line.group(1)}"
        cleaned_label = label.strip("`")
        if anchor and anchor not in cleaned_label:
            return f"`{cleaned_label}{anchor}`"
        if cleaned_label:
            return f"`{cleaned_label}`"
        path_part = unquote(raw_uri.split("#", 1)[0])
        name = path_part.rstrip("/").rsplit("/", 1)[-1] or "file"
        return f"`{name}{anchor}`"

    for line in lines:
        stripped = line.strip()
        m_open = _FENCE_OPEN_RE.match(line.rstrip("\r\n"))
        if not in_fence and m_open:
            in_fence = True
            fence_char = m_open.group(2)[0]
            fence_len = len(m_open.group(2))
            out.append(line)
            continue
        if in_fence:
            if stripped.startswith(fence_char * fence_len) and stripped.strip(fence_char) == "":
                in_fence = False
            out.append(line)
            continue
        out.append(_FILE_MD_LINK_RE.sub(_repl, line))
    return "".join(out)


def _sanitize_card_markdown(text: str) -> str:
    """把卡片 markdown 里非飞书 image_key 的 `![alt](path/url)` 与死链 `file://` 转成安全文案。

    飞书互动卡片会严格校验 `![...](...)`，若括号内不是 `img_` 开头的
    image_key（即使是本机路径或行内代码里的示例），整张卡片都会报
    code=230099 / ErrCode 11310 而发送失败。
    """
    normalized = _normalize_file_links(text)

    def _repl(match: re.Match) -> str:
        alt = match.group(1).strip()
        target = match.group(2).strip()
        if target.lower().startswith(("http://", "https://")):
            return f"[{alt or '图片'}]({target})"
        name = target.split("#", 1)[0].rstrip("/").rsplit("/", 1)[-1]
        label = alt or name or "图片"
        return f"🖼️ {label}"

    return _NON_IMAGE_KEY_MD_IMG_RE.sub(_repl, normalized)


def md_table_to_codeblock(text: str) -> str:
    """把 Markdown 表格块转成等宽代码块（保留兼容与回退用，跳过代码块内部）。"""
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    in_fence = False
    fence_char = ""
    fence_len = 0
    while i < len(lines):
        line = lines[i]
        m_open = _FENCE_OPEN_RE.match(line)
        if not in_fence and m_open:
            in_fence = True
            fence_char = m_open.group(2)[0]
            fence_len = len(m_open.group(2))
            out.append(line)
            i += 1
            continue
        if in_fence:
            stripped = line.strip()
            if stripped.startswith(fence_char * fence_len) and stripped.strip(fence_char) == "":
                in_fence = False
            out.append(line)
            i += 1
            continue
        if line.lstrip().startswith("|") and line.count("|") >= 2:
            block = [line]
            j = i + 1
            while j < len(lines) and lines[j].lstrip().startswith("|") and lines[j].count("|") >= 2:
                block.append(lines[j])
                j += 1
            out.append("```\n" + "\n".join(block) + "\n```")
            i = j
        else:
            out.append(line)
            i += 1
    return "\n".join(out)


def _consume_backticks(s: str, i: int) -> int:
    """从位置 i 起计算连续反引号个数。"""
    j = i
    n = len(s)
    while j < n and s[j] == "`":
        j += 1
    return j - i


def _split_md_table_row(line: str) -> list[str]:
    """按未转义且不在行内代码跨度（支持单/多反引号）内的 `|` 拆分 Markdown 表格行。"""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    # 去掉行尾未转义的 `|`
    if s.endswith("|"):
        bs_count = 0
        k = len(s) - 2
        while k >= 0 and s[k] == "\\":
            bs_count += 1
            k -= 1
        if bs_count % 2 == 0:
            s = s[:-1]

    cells: list[str] = []
    buf: list[str] = []
    code_ticks = 0
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "`":
            run = _consume_backticks(s, i)
            if code_ticks == 0:
                code_ticks = run
            elif run == code_ticks:
                code_ticks = 0
            buf.append(s[i : i + run])
            i += run
            continue
        if ch == "\\" and code_ticks == 0 and i + 1 < n and s[i + 1] == "|":
            # 转义管道符还原为单元格内的普通 `|`
            buf.append("|")
            i += 2
            continue
        if ch == "|" and code_ticks == 0:
            cells.append("".join(buf).strip())
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    cells.append("".join(buf).strip())
    return cells


def _is_table_sep_row(cells: list[str]) -> bool:
    non_empty = [c for c in cells if c]
    return bool(non_empty) and all(re.fullmatch(r":?-{2,}:?", c) for c in non_empty)


def _is_table_line(line: str) -> bool:
    s = line.lstrip()
    if not s.startswith("|"):
        return False
    # 至少有 2 个未转义且不在行内代码跨度（含双反引号等）中的 `|`
    unescaped = 0
    code_ticks = 0
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "`":
            run = _consume_backticks(s, i)
            if code_ticks == 0:
                code_ticks = run
            elif run == code_ticks:
                code_ticks = 0
            i += run
            continue
        if ch == "\\" and code_ticks == 0 and i + 1 < n and s[i + 1] == "|":
            i += 2
            continue
        if ch == "|" and code_ticks == 0:
            unescaped += 1
        i += 1
    return unescaped >= 2


def _split_md_blocks(
    text: str,
    *,
    collapse_code_lines: int = DEFAULT_LONG_CODE_LINES,
) -> list[tuple[str, object]]:
    """代码块感知的 Markdown 切块器。

    返回 (kind, data) 列表，kind 为：
    - 'text': 普通 Markdown 文本（含短代码块）
    - 'table': {"rows": [[cell, ...], ...], "raw": "..."}（已剔除 `|---|` 分隔行）
    - 'code_collapse': {"lang": str, "code": str, "lines": int}（超过 collapse_code_lines 行的长代码块）
    """
    lines = text.splitlines()
    blocks: list[tuple[str, object]] = []
    text_buf: list[str] = []

    def _flush_text() -> None:
        if text_buf:
            chunk = "\n".join(text_buf).strip()
            if chunk:
                blocks.append(("text", chunk))
            text_buf.clear()

    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        m_open = _FENCE_OPEN_RE.match(line)
        if m_open:
            fence = m_open.group(2)
            fence_char = fence[0]
            fence_len = len(fence)
            lang = m_open.group(3).strip().split()[0] if m_open.group(3).strip() else ""
            code_lines: list[str] = []
            j = i + 1
            closed = False
            while j < n:
                s = lines[j].strip()
                if s.startswith(fence_char * fence_len) and s.strip(fence_char) == "":
                    closed = True
                    j += 1
                    break
                code_lines.append(lines[j])
                j += 1
            if collapse_code_lines > 0 and closed and len(code_lines) > collapse_code_lines:
                _flush_text()
                blocks.append(
                    (
                        "code_collapse",
                        {
                            "lang": lang,
                            "code": "\n".join(code_lines),
                            "lines": len(code_lines),
                        },
                    )
                )
            else:
                text_buf.extend(lines[i:j])
            i = j
            continue

        if _is_table_line(line):
            raw_lines: list[str] = []
            rows: list[list[str]] = []
            has_sep = False
            j = i
            while j < n and _is_table_line(lines[j]):
                raw_lines.append(lines[j])
                cells = _split_md_table_row(lines[j])
                if _is_table_sep_row(cells):
                    has_sep = True
                else:
                    rows.append(cells)
                j += 1
            if len(rows) >= 2 and (has_sep or len(raw_lines) >= 2):
                _flush_text()
                blocks.append(("table", {"rows": rows, "raw": "\n".join(raw_lines)}))
            else:
                text_buf.extend(raw_lines)
            i = j
            continue

        text_buf.append(line)
        i += 1

    _flush_text()
    return blocks


_MD_ANY_IMG_RE = re.compile(r"!\[([^\]]*)\]\(([^)\r\n]+)\)")


def _sanitize_table_cell(cell: str) -> str:
    """飞书原生 table 的 lark_md 单元格不支持渲染 `![alt](img_...)` 图片，转为可读标签避免裸语法或校验报错。"""
    if not cell:
        return "-"

    def _repl(match: re.Match) -> str:
        alt = match.group(1).strip()
        target = match.group(2).strip()
        if target.lower().startswith(("http://", "https://")):
            return f"[{alt or '图片'}]({target})"
        return f"🖼️ {alt or '图片'}"

    cleaned = _MD_ANY_IMG_RE.sub(_repl, cell).strip()
    return cleaned or "-"


def _table_to_native_table(rows: list[list[str]]) -> dict | None:
    """把 Markdown 表格转为飞书 Card JSON 2.0 原生 `table` 组件（手机冻结首列横滑、电脑宽屏展开）。"""
    if len(rows) < 2:
        return None
    header = rows[0]
    data_rows = rows[1:]
    ncols = max(len(r) for r in rows)
    if ncols <= 0 or ncols > 20:
        return None

    columns = []
    for ci in range(ncols):
        display_name = header[ci] if ci < len(header) and header[ci] else f"列{ci + 1}"
        # 表头纯文本去掉多余 markdown 标记更干净
        clean_header = re.sub(r"[*_`]", "", display_name).strip() or f"列{ci + 1}"
        columns.append(
            {
                "name": f"c{ci}",
                "display_name": clean_header,
                "data_type": "lark_md",
                "horizontal_align": "left",
                "width": "auto",
            }
        )

    formatted_rows = []
    for row in data_rows:
        item = {}
        for ci in range(ncols):
            val = row[ci] if ci < len(row) else ""
            item[f"c{ci}"] = _sanitize_table_cell(val)
        formatted_rows.append(item)

    return {
        "tag": "table",
        "page_size": min(max(len(formatted_rows), 1), 10),
        "row_height": "low",
        "freeze_first_column": True,
        "header_style": {
            "text_align": "left",
            "text_size": "normal",
            "background_style": "grey",
            "text_color": "default",
            "bold": True,
            "lines": 1,
        },
        "columns": columns,
        "rows": formatted_rows,
    }


def build_collapsible_panel(
    title: str,
    content_md: str,
    *,
    expanded: bool = False,
    element_id: str | None = None,
    sanitize: bool = True,
) -> dict:
    """构造 Card JSON 2.0 折叠面板（扁平无深嵌套，兼顾手机与电脑端）。"""
    panel: dict = {
        "tag": "collapsible_panel",
        "expanded": expanded,
        "background_color": "grey",
        "border": {"color": "grey", "corner_radius": "6px"},
        "padding": "8px 12px 8px 12px",
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "vertical_align": "center",
            "icon": {
                "tag": "standard_icon",
                "token": "down-small-ccm_outlined",
                "size": "16px 16px",
            },
            "icon_position": "right",
            "icon_expanded_angle": -180,
        },
        "elements": [
            {
                "tag": "markdown",
                "content": _sanitize_card_markdown(content_md) if sanitize else content_md,
            }
        ],
    }
    if element_id:
        panel["element_id"] = element_id
    return panel


def build_image_elements(images: list[dict]) -> list[dict]:
    """把预上传的 image_key 列表转成 Card JSON 2.0 图文内嵌元素（单图自适应、多图宫格）。

    遵循飞书官方 `img_combination.combination_mode` 枚举：
    - 2 张：`double`
    - 3 张：`triple`
    - 4 张：`bisect`（等分双列）
    - 5~9 张：`trisect`（等分三列）
    """
    valid = [img for img in (images or []) if str(img.get("img_key") or "").startswith("img_")]
    if not valid:
        return []
    elements: list[dict] = []
    if len(valid) == 1:
        img = valid[0]
        elements.append(
            {
                "tag": "img",
                "img_key": img["img_key"],
                "scale_type": "fit_horizontal",
                "preview": True,
                "alt": {"tag": "plain_text", "content": str(img.get("name") or "图片")},
            }
        )
        return elements

    group = valid[:9]
    count = len(group)
    if count == 2:
        mode = "double"
    elif count == 3:
        mode = "triple"
    elif count == 4:
        mode = "bisect"
    else:
        mode = "trisect"

    elements.append(
        {
            "tag": "img_combination",
            "combination_mode": mode,
            "corner_radius": "6px",
            "img_list": [{"img_key": item["img_key"]} for item in group],
        }
    )
    for extra in valid[9:]:
        elements.append(
            {
                "tag": "img",
                "img_key": extra["img_key"],
                "scale_type": "fit_horizontal",
                "preview": True,
                "alt": {"tag": "plain_text", "content": str(extra.get("name") or "图片")},
            }
        )
    return elements


def _inline_card_images(
    text: str,
    images: list[dict] | None,
) -> tuple[str, list[dict]]:
    """若 Markdown 正文中已有 `![alt](本地路径)` 且对应图片已预上传，直接原位替换为 `![alt](img_key)`。

    返回 (替换后的文本, 尚未原位内嵌、需在底部展示的剩余图片列表)。
    """
    valid = [img for img in (images or []) if str(img.get("img_key") or "").startswith("img_")]
    if not valid:
        return text, []

    by_path: dict[str, dict] = {}
    by_name: dict[str, list[dict]] = {}
    for img in valid:
        p = str(img.get("path") or "").strip()
        if p:
            by_path[p] = img
        name = str(img.get("name") or "").strip()
        if name:
            by_name.setdefault(name, []).append(img)

    inlined_keys: set[str] = set()

    def _match_image(raw_target: str) -> dict | None:
        cleaned = raw_target.strip().strip("\"'")
        # 远程 URL / data URI 绝不按同名误匹配本地预上传图片
        if cleaned.lower().startswith(("http://", "https://", "data:", "mailto:")):
            return None
        if cleaned.lower().startswith("file://"):
            cleaned = unquote(cleaned[7:])
        cleaned = cleaned.split("#", 1)[0]
        if cleaned in by_path:
            return by_path[cleaned]
        # 显式绝对路径（如 /other/dir/a.png）不按同名 basename 误配其他目录的图片
        if cleaned.startswith("/") or _WIN_ABS_PATH_RE.match(cleaned):
            return None
        # 相对子路径按路径尾段匹配；仅纯文件名（无路径分隔符）才允许按 basename 匹配
        norm_rel = cleaned.lstrip("./").replace("\\", "/")
        if "/" in norm_rel:
            suffix = "/" + norm_rel
            suffix_cands = [img for p, img in by_path.items() if p.replace("\\", "/").endswith(suffix)]
            return suffix_cands[0] if len(suffix_cands) == 1 else None
        cands = by_name.get(norm_rel) or []
        return cands[0] if len(cands) == 1 else None

    lines = text.splitlines(keepends=True)
    out: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    def _repl(match: re.Match) -> str:
        alt = match.group(1)
        target = match.group(2)
        matched = _match_image(target)
        if matched is None:
            return match.group(0)
        key = matched["img_key"]
        inlined_keys.add(key)
        return f"![{alt}]({key})"

    for line in lines:
        s = line.strip()
        m_open = _FENCE_OPEN_RE.match(line.rstrip("\r\n"))
        if not in_fence and m_open:
            in_fence = True
            fence_char = m_open.group(2)[0]
            fence_len = len(m_open.group(2))
            out.append(line)
            continue
        if in_fence:
            if s.startswith(fence_char * fence_len) and s.strip(fence_char) == "":
                in_fence = False
            out.append(line)
            continue
        # 表格行不原位替换 img_key：飞书 table lark_md 单元格不支持内嵌图片，留给底部 img 组件真实展示
        if _is_table_line(line):
            out.append(line)
            continue
        out.append(_NON_IMAGE_KEY_MD_IMG_RE.sub(_repl, line))

    remaining = [img for img in valid if img["img_key"] not in inlined_keys]
    return "".join(out), remaining


def _md_to_card_elements(
    text: str,
    *,
    collapse_code_lines: int = DEFAULT_LONG_CODE_LINES,
    images: list[dict] | None = None,
) -> list[dict]:
    """把 Markdown 转成 Card JSON 2.0 elements（原位图片内嵌 + 原生 table + 长代码折叠 + 底部剩余图片）。"""
    inlined_text, remaining_images = _inline_card_images(text, images)
    safe_text = _sanitize_card_markdown(inlined_text)
    elements: list[dict] = []
    native_table_count = 0

    for kind, data in _split_md_blocks(safe_text, collapse_code_lines=collapse_code_lines):
        if kind == "table" and isinstance(data, dict):
            rows = data.get("rows") or []
            raw = str(data.get("raw") or "")
            if native_table_count < MAX_NATIVE_TABLES_PER_CARD:
                native = _table_to_native_table(rows)
                if native is not None:
                    elements.append(native)
                    native_table_count += 1
                    continue
            if raw.strip():
                elements.append({"tag": "markdown", "content": raw.strip()})
        elif kind == "code_collapse" and isinstance(data, dict):
            lang = str(data.get("lang") or "code")
            code = str(data.get("code") or "")
            line_count = int(data.get("lines") or 0)
            panel_title = f"📄 展开代码（{lang} · {line_count} 行）"
            max_ticks = max((len(m.group(0)) for m in re.finditer(r"`+", code)), default=0)
            fence = "`" * max(3, max_ticks + 1)
            fenced = f"{fence}{lang}\n{code}\n{fence}"
            elements.append(
                build_collapsible_panel(panel_title, fenced, expanded=False, sanitize=False)
            )
        else:
            content = str(data).strip()
            if content:
                elements.append({"tag": "markdown", "content": content})

    if not elements:
        elements = [{"tag": "markdown", "content": safe_text or " "}]

    if remaining_images:
        elements.extend(build_image_elements(remaining_images))
    return elements


def _extract_card_title(text: str, default_title: str) -> tuple[str, str]:
    """若正文首行是 `#` / `##` 标题，自动提炼到卡片 Header 并移除重复首行。"""
    lines = text.splitlines()
    first_idx = None
    for idx, raw in enumerate(lines):
        if raw.strip():
            first_idx = idx
            break
    if first_idx is None:
        return default_title, text

    m = _HEADING_LINE_RE.match(lines[first_idx])
    if not m or len(m.group(1)) > 2:
        return default_title, text

    heading_text = re.sub(r"[*_`]", "", m.group(2)).strip()
    if not heading_text:
        return default_title, text

    remaining = "\n".join(lines[first_idx + 1 :]).lstrip("\n")
    # 如果移除首行后正文变空，保留正文不抽标题
    if not remaining.strip():
        return default_title, text

    prefix_emoji = ""
    if default_title:
        first_tok = default_title.split(" ", 1)[0]
        if first_tok and not first_tok.isascii():
            prefix_emoji = first_tok + " "
    if len(heading_text) > MAX_CARD_TITLE_LEN:
        heading_text = heading_text[: MAX_CARD_TITLE_LEN - 1] + "…"
    return f"{prefix_emoji}{heading_text}".strip(), remaining


def _infer_card_template(text: str, status: str = "", default_template: str = "blue") -> str:
    """按任务状态或内容语义推断卡片顶栏配色（正常态使用各机器人专属主题色，错误/警告保持语义色）。"""
    st = (status or "").lower()
    if st == "running":
        return default_template or "indigo"
    if st in ("stalled", "warning", "timeout", "stopped"):
        return "orange"
    if st == "error":
        return "red"
    if st == "doc":
        return default_template or "turquoise"
    if st == "queued":
        return "grey"
    stripped = (text or "").lstrip()
    if stripped.startswith("❌"):
        return "red"
    if stripped.startswith(("⚠️", "⏱️", "⏹")):
        return "orange"
    return default_template or "blue"


_MODEL_VENDORS = {"claude", "gemini", "gpt", "deepseek", "anthropic", "openai"}
_MODEL_EFFORT_TOKENS = {"low", "medium", "high", "xhigh", "max", "thinking", "preview", "latest"}


def short_model_name(model: object) -> str:
    """模型 id → 卡片副标题简称（纯字符串处理，无 I/O）。

    claude-sonnet-5-5-high → "Sonnet 5.5"；gemini-4-neon-high → "Neon 4"；
    去掉厂商前缀与推理档位后缀，连续数字段合并成版本号；无法解析时返回原 id 截断。
    """
    raw = str(model or "").strip()
    if not raw:
        return ""
    words: list[str] = []
    nums: list[str] = []
    for tok in re.split(r"[-_\s/:]+", raw.lower()):
        if not tok or tok in _MODEL_VENDORS or tok in _MODEL_EFFORT_TOKENS:
            continue
        if tok.isdigit():
            nums.append(tok)
        else:
            words.append(tok.capitalize())
    name = " ".join(words)
    if nums:
        name = f"{name} {'.'.join(nums)}".strip()
    return (name or raw)[:20]


def build_card_header(
    title: str,
    *,
    template: str = "blue",
    subtitle: str = "",
    tags: list[tuple[str, str]] | None = None,
) -> dict:
    """构造 Card JSON 2.0 语义化顶栏（控字数与标签数≤2，避免手机窄屏挤行）。"""
    header: dict = {
        "title": {"tag": "plain_text", "content": title},
        "template": template,
    }
    if subtitle:
        header["subtitle"] = {"tag": "plain_text", "content": subtitle}
    if tags:
        tag_list = []
        for label, color in tags[:2]:
            clean = str(label or "").strip()
            if not clean:
                continue
            tag_list.append(
                {
                    "tag": "text_tag",
                    "text": {"tag": "plain_text", "content": clean},
                    "color": color or "neutral",
                }
            )
        if tag_list:
            header["text_tag_list"] = tag_list
    return header


# ---------------------------------------------------------------------------
# 卡片底部轻量化交互栏（双端 flex_mode="flow" + width="auto"）
# ---------------------------------------------------------------------------


def _action_button_column(
    label: str,
    value: dict,
    *,
    btn_type: str = "text",
    icon_token: str | None = None,
    size: str = "small",
) -> dict:
    """构造 Card JSON 2.0 交互按钮列（移动端自动折行，电脑端紧凑横排）。"""
    btn: dict = {
        "tag": "button",
        "type": btn_type,
        "size": size,
        "text": {"tag": "plain_text", "content": label},
        "behaviors": [{"type": "callback", "value": value}],
    }
    if icon_token:
        btn["icon"] = {"tag": "standard_icon", "token": icon_token}
    return {
        "tag": "column",
        "width": "auto",
        "vertical_align": "center",
        "elements": [btn],
    }


def _session_action_column(
    label: str,
    cmd: str,
    icon_token: str,
    btn_type: str = "default",
) -> dict:
    """构造卡片 JSON 2.0 底部会话操作按钮所在的单列（与「历史会话」下拉同为描边样式、同高 medium）。"""
    return _action_button_column(
        label,
        {"cmd": cmd},
        btn_type=btn_type,
        icon_token=icon_token,
        size="medium",
    )


def _session_history_select_column(history_options: list[dict]) -> dict:
    """构造卡片 JSON 2.0 底部的「历史会话」下拉单选列（select_static）。"""
    return {
        "tag": "column",
        "width": "auto",
        "vertical_align": "center",
        "elements": [
            {
                "tag": "select_static",
                "name": "session_history",
                "type": "default",
                "width": "default",
                "placeholder": {"tag": "plain_text", "content": "历史会话"},
                "behaviors": [{"type": "callback", "value": {"cmd": "/switch"}}],
                "options": [
                    {
                        "text": {"tag": "plain_text", "content": opt["label"]},
                        "value": opt["value"],
                    }
                    for opt in history_options
                ],
            }
        ],
    }


def build_save_doc_column(doc_key: str) -> dict:
    """构造中长文卡片底部的「转存云文档」按需按钮列。"""
    return _action_button_column(
        "📄 转存云文档",
        {"cmd": "/save_doc", "doc_key": doc_key},
        btn_type="text",
    )


def build_stop_task_column(task_id: str, *, highlight: bool = False) -> dict:
    """构造运行中卡片底部的「停止任务」按钮列（点击后原位展开两段式确认，防止误触）。"""
    return _action_button_column(
        "⏹ 停止任务",
        {"cmd": "/stop_ask", "task_id": task_id},
        btn_type="danger_filled" if highlight else "danger",
    )


def build_stop_confirm_columns(task_id: str) -> list[dict]:
    """构造两段式停止确认按钮列：左侧主焦点「继续运行」占住原点击位，右侧次按钮「确认停止」。"""
    return [
        _action_button_column(
            "继续运行",
            {"cmd": "/stop_cancel", "task_id": task_id},
            btn_type="primary_filled",
        ),
        _action_button_column(
            "确认停止",
            {"cmd": "/stop_confirm", "task_id": task_id},
            btn_type="danger",
        ),
    ]


def build_continue_task_column() -> dict:
    """构造超时/中止卡片底部的「接着继续」断点续跑按钮列。"""
    return _action_button_column(
        "🔄 接着继续",
        {"cmd": "/continue"},
        btn_type="primary",
    )


def build_retry_task_column(retry_key: str) -> dict:
    """构造重启中断卡片底部的「重试原指令」按钮列。"""
    return _action_button_column(
        "🔄 重试原指令",
        {"cmd": "/retry", "retry_key": retry_key},
        btn_type="primary",
    )


def build_cancel_queue_column(queue_id: str) -> dict:
    """构造排队卡片底部的「取消排队」按钮列。"""
    return _action_button_column(
        "✕ 取消排队",
        {"cmd": "/cancel_queue", "queue_id": queue_id},
        btn_type="default",
    )


def build_session_action_elements(
    *,
    include_new: bool = True,
    history_options: list[dict] | None = None,
    extra_columns: list[dict] | None = None,
    element_id: str | None = None,
) -> list[dict]:
    """构造卡片底部操作区：任务级按钮独立成行，常驻会话栏（新建对话 + 历史会话）经分割线置底区隔。"""
    extra_cols: list[dict] = list(extra_columns or [])
    session_cols: list[dict] = []
    if include_new:
        session_cols.append(_session_action_column("新建对话", "/new", "add-chat_outlined"))
    if history_options:
        session_cols.append(_session_history_select_column(history_options))

    if not extra_cols and not session_cols:
        return []

    elements: list[dict] = []
    if extra_cols and session_cols:
        # 任务级动作（打开云文档 / 转存云文档 / 接着继续）在分割线上方，常驻会话栏在分割线下方
        elements.append(
            {
                "tag": "column_set",
                "flex_mode": "flow",
                "horizontal_spacing": "default",
                "columns": extra_cols,
            }
        )
        session_row: dict = {
            "tag": "column_set",
            "flex_mode": "flow",
            "horizontal_spacing": "default",
            "columns": session_cols,
        }
        if element_id:
            session_row["element_id"] = element_id
        elements.extend([{"tag": "hr"}, session_row])
        return elements

    only_cols = session_cols or extra_cols
    row: dict = {
        "tag": "column_set",
        "flex_mode": "flow",
        "horizontal_spacing": "default",
        "columns": only_cols,
    }
    if element_id:
        row["element_id"] = element_id
    return [{"tag": "hr"}, row]


# ---------------------------------------------------------------------------
# Card JSON 2.0 发送、回复、原位更新（patch）与 CardKit 2.0 流式封装
# ---------------------------------------------------------------------------


def _card_json_size(card: dict) -> int:
    return len(json.dumps(card, ensure_ascii=False).encode("utf-8"))


def _count_card_elements(node: object) -> int:
    """递归统计卡片所有嵌套组件及内部 text/icon 等 tag 对象，贴近飞书 200 组件上限口径。"""
    if isinstance(node, list):
        return sum(_count_card_elements(item) for item in node)
    if not isinstance(node, dict):
        return 0
    total = 1 if "tag" in node else 0
    for child in node.values():
        if isinstance(child, (dict, list)):
            total += _count_card_elements(child)
    return total


def _serialize_card_and_check_limits(card: dict) -> tuple[bool, str, int]:
    """一次序列化卡片并检查体积（≤28KB）与递归组件数（≤180）红线，返回 (fits, json_str, size_bytes)。"""
    body_elems = (card.get("body") or {}).get("elements") or card.get("elements") or []
    elem_ok = _count_card_elements(body_elems) <= MAX_CARD_ELEMENTS
    serialized = json.dumps(card, ensure_ascii=False)
    size_bytes = len(serialized.encode("utf-8"))
    return (elem_ok and size_bytes <= MAX_CARD_JSON_BYTES), serialized, size_bytes


def _card_fits_limits(card: dict) -> bool:
    """检查卡片是否满足飞书单卡体积（≤28KB）与递归组件总数（≤180）红线。"""
    fits, _, _ = _serialize_card_and_check_limits(card)
    return fits


def _choose_width_mode(
    elements: list[dict],
    *,
    raw_text: str = "",
    forced: str = "",
) -> str:
    """智能选择卡片宽度：普通文本用 `default` 防桌面过宽，含表格/代码块/多图/折叠面板用 `fill`。"""
    if forced in ("default", "fill", "compact"):
        return forced
    if any(
        e.get("tag") in ("table", "collapsible_panel", "img_combination")
        for e in elements
    ):
        return "fill"
    if "```" in (raw_text or "") or "~~~" in (raw_text or ""):
        return "fill"
    return "default"


def _send_interactive_card(
    client: lark.Client,
    chat_id: str,
    card: dict,
    *,
    fallback_text: str | None = None,
    reply_to_message_id: str = "",
    delivery_info: dict | None = None,
    _serialized_content: str | None = None,
) -> str | None:
    """发送飞书交互卡片（支持引用回复）；成功返回 message_id，失败按需降级纯文本。"""
    content = _serialized_content if _serialized_content is not None else json.dumps(card, ensure_ascii=False)
    if reply_to_message_id:
        try:
            reply_req = (
                lark.im.v1.ReplyMessageRequest.builder()
                .message_id(reply_to_message_id)
                .request_body(
                    lark.im.v1.ReplyMessageRequestBody.builder()
                    .msg_type("interactive")
                    .content(content)
                    .build()
                )
                .build()
            )
            reply_resp = client.im.v1.message.reply(reply_req)
            if reply_resp.success():
                if delivery_info is not None:
                    delivery_info["card_sent"] = True
                return getattr(getattr(reply_resp, "data", None), "message_id", None) or "ok"
            LOGGER.warning(
                "引用回复卡片失败，回退为普通发送: code=%s msg=%s",
                reply_resp.code,
                reply_resp.msg,
            )
        except Exception as exc:
            LOGGER.warning("引用回复卡片异常，回退为普通发送: %s", exc)

    request = (
        lark.im.v1.CreateMessageRequest.builder()
        .receive_id_type("chat_id")
        .request_body(
            lark.im.v1.CreateMessageRequestBody.builder()
            .receive_id(chat_id)
            .msg_type("interactive")
            .content(content)
            .build()
        )
        .build()
    )
    response = client.im.v1.message.create(request)
    if response.success():
        if delivery_info is not None:
            delivery_info["card_sent"] = True
        return getattr(getattr(response, "data", None), "message_id", None) or "ok"
    LOGGER.error(
        "发送卡片失败%s: code=%s msg=%s",
        "，降级为纯文本发送" if fallback_text is not None else "",
        response.code,
        response.msg,
    )
    if delivery_info is not None:
        delivery_info["card_sent"] = False
    if fallback_text is not None:
        return send_text(client, chat_id, fallback_text)
    return None


def patch_interactive_card(
    client: lark.Client,
    message_id: str,
    card: dict,
    *,
    _serialized_content: str | None = None,
) -> bool:
    """通过 `im.v1.message.patch` 原位更新已发送的交互卡片（零新增权限）。"""
    if not message_id or message_id == "ok":
        return False
    try:
        content = (
            _serialized_content
            if _serialized_content is not None
            else json.dumps(card, ensure_ascii=False)
        )
        req = (
            lark.im.v1.PatchMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                lark.im.v1.PatchMessageRequestBody.builder()
                .content(content)
                .build()
            )
            .build()
        )
        resp = client.im.v1.message.patch(req)
        if resp.success():
            return True
        LOGGER.warning("原位更新卡片失败: message_id=%s code=%s msg=%s", message_id, resp.code, resp.msg)
    except Exception as exc:
        LOGGER.warning("原位更新卡片异常: message_id=%s err=%s", message_id, exc)
    return False


# --- CardKit 2.0 流式卡片 API ---


def create_cardkit_card(client: lark.Client, card: dict) -> str | None:
    """创建 CardKit 2.0 卡片实体，返回 card_id（需 cardkit:card:write 权限，失败返回 None）。"""
    try:
        req = (
            lark.cardkit.v1.CreateCardRequest.builder()
            .request_body(
                lark.cardkit.v1.CreateCardRequestBody.builder()
                .type("card_json")
                .data(json.dumps(card, ensure_ascii=False))
                .build()
            )
            .build()
        )
        resp = client.cardkit.v1.card.create(req)
        if resp.success():
            cid = getattr(getattr(resp, "data", None), "card_id", None)
            if cid:
                return str(cid)
        LOGGER.info(
            "CardKit 创建卡片未生效（将自动降级为 patch 模式）: code=%s msg=%s",
            getattr(resp, "code", None),
            getattr(resp, "msg", None),
        )
    except Exception as exc:
        LOGGER.info("CardKit 创建卡片异常（将自动降级为 patch 模式）: %s", exc)
    return None


def send_cardkit_message(
    client: lark.Client,
    chat_id: str,
    card_id: str,
    *,
    reply_to_message_id: str = "",
) -> str | None:
    """将 CardKit 卡片实体以互动消息形式发入会话，返回 message_id。"""
    payload = {"type": "card", "data": {"card_id": card_id}}
    return _send_interactive_card(
        client,
        chat_id,
        payload,
        reply_to_message_id=reply_to_message_id,
    )


def stream_cardkit_element_content(
    client: lark.Client,
    card_id: str,
    element_id: str,
    content: str,
    sequence: int,
) -> bool:
    """调用 CardKit 流式文本更新接口（前缀匹配触发打字机动画）。"""
    try:
        req = (
            lark.cardkit.v1.ContentCardElementRequest.builder()
            .card_id(card_id)
            .element_id(element_id)
            .request_body(
                lark.cardkit.v1.ContentCardElementRequestBody.builder()
                .uuid(str(uuid.uuid4()))
                .content(content)
                .sequence(sequence)
                .build()
            )
            .build()
        )
        resp = client.cardkit.v1.card_element.content(req)
        if resp.success():
            return True
        LOGGER.debug(
            "CardKit 流式文本更新失败: card_id=%s seq=%s code=%s msg=%s",
            card_id,
            sequence,
            resp.code,
            resp.msg,
        )
    except Exception as exc:
        LOGGER.debug("CardKit 流式文本更新异常: %s", exc)
    return False


def insert_cardkit_elements(
    client: lark.Client,
    card_id: str,
    target_element_id: str,
    elements: list[dict],
    sequence: int,
    *,
    insert_type: str = "insert_before",
) -> bool:
    """在 CardKit 卡片指定组件前/后动态插入新组件（不触碰已渲染的旧组件，零重刷）。"""
    if not elements:
        return True
    try:
        req = (
            lark.cardkit.v1.CreateCardElementRequest.builder()
            .card_id(card_id)
            .request_body(
                lark.cardkit.v1.CreateCardElementRequestBody.builder()
                .type(insert_type)
                .target_element_id(target_element_id)
                .uuid(str(uuid.uuid4()))
                .sequence(sequence)
                .elements(json.dumps(elements, ensure_ascii=False))
                .build()
            )
            .build()
        )
        resp = client.cardkit.v1.card_element.create(req)
        if resp.success():
            return True
        LOGGER.debug(
            "CardKit 插入组件失败: card_id=%s seq=%s code=%s msg=%s",
            card_id,
            sequence,
            resp.code,
            resp.msg,
        )
    except Exception as exc:
        LOGGER.debug("CardKit 插入组件异常: %s", exc)
    return False


def update_cardkit_element(
    client: lark.Client,
    card_id: str,
    element_id: str,
    element: dict,
    sequence: int,
) -> bool:
    """局部替换 CardKit 卡片内的单个组件（如两段式停止确认栏），不干扰上方步骤与流式正文。"""
    try:
        req = (
            lark.cardkit.v1.UpdateCardElementRequest.builder()
            .card_id(card_id)
            .element_id(element_id)
            .request_body(
                lark.cardkit.v1.UpdateCardElementRequestBody.builder()
                .element(json.dumps(element, ensure_ascii=False))
                .uuid(str(uuid.uuid4()))
                .sequence(sequence)
                .build()
            )
            .build()
        )
        resp = client.cardkit.v1.card_element.update(req)
        if resp.success():
            return True
        LOGGER.warning(
            "CardKit 局部更新组件失败: card_id=%s elem=%s seq=%s code=%s msg=%s",
            card_id,
            element_id,
            sequence,
            resp.code,
            resp.msg,
        )
    except Exception as exc:
        LOGGER.warning("CardKit 局部更新组件异常: %s", exc)
    return False


def update_cardkit_settings(
    client: lark.Client,
    card_id: str,
    settings: dict,
    sequence: int,
) -> bool:
    """更新 CardKit 卡片配置（例如结束流式时关闭 streaming_mode）。"""
    try:
        req = (
            lark.cardkit.v1.SettingsCardRequest.builder()
            .card_id(card_id)
            .request_body(
                lark.cardkit.v1.SettingsCardRequestBody.builder()
                .settings(json.dumps(settings, ensure_ascii=False))
                .uuid(str(uuid.uuid4()))
                .sequence(sequence)
                .build()
            )
            .build()
        )
        resp = client.cardkit.v1.card.settings(req)
        if resp.success():
            return True
        LOGGER.debug(
            "CardKit 更新 settings 失败: card_id=%s seq=%s code=%s msg=%s",
            card_id,
            sequence,
            resp.code,
            resp.msg,
        )
    except Exception as exc:
        LOGGER.debug("CardKit 更新 settings 异常: %s", exc)
    return False


def update_cardkit_card(
    client: lark.Client,
    card_id: str,
    card: dict,
    sequence: int,
    *,
    _serialized_content: str | None = None,
) -> bool:
    """全量更新 CardKit 卡片实体（常用于阶段切换与最终定稿）。"""
    try:
        data_str = (
            _serialized_content
            if _serialized_content is not None
            else json.dumps(card, ensure_ascii=False)
        )
        req = (
            lark.cardkit.v1.UpdateCardRequest.builder()
            .card_id(card_id)
            .request_body(
                lark.cardkit.v1.UpdateCardRequestBody.builder()
                .card(
                    lark.cardkit.v1.Card.builder()
                    .type("card_json")
                    .data(data_str)
                    .build()
                )
                .uuid(str(uuid.uuid4()))
                .sequence(sequence)
                .build()
            )
            .build()
        )
        resp = client.cardkit.v1.card.update(req)
        if resp.success():
            return True
        LOGGER.warning(
            "CardKit 全量更新失败: card_id=%s seq=%s code=%s msg=%s",
            card_id,
            sequence,
            resp.code,
            resp.msg,
        )
    except Exception as exc:
        LOGGER.warning("CardKit 全量更新异常: %s", exc)
    return False


# ---------------------------------------------------------------------------
# 卡片构建与发送高层入口
# ---------------------------------------------------------------------------


def build_result_card(
    text: str,
    *,
    title: str = "🤖 DSH 执行结果",
    status: str = "",
    duration_sec: float | None = None,
    backend_label: str = "",
    steps_md: str = "",
    step_count: int = 0,
    images: list[dict] | None = None,
    show_session_actions: bool = False,
    history_options: list[dict] | None = None,
    extra_columns: list[dict] | None = None,
    collapse_code_lines: int = DEFAULT_LONG_CODE_LINES,
    extract_heading_title: bool = True,
    width_mode: str = "",
    theme_color: str = "blue",
    model_label: str = "",
) -> dict:
    """构造最终结果的 Card JSON 2.0 字典（双端自适应、各机器人主题配色、可选折叠轨迹与操作栏）。"""
    if extract_heading_title:
        resolved_title, body_text = _extract_card_title(text, title)
    else:
        resolved_title, body_text = title, text

    template = _infer_card_template(text, status=status, default_template=theme_color)
    tag_color = theme_color if theme_color in ("blue", "turquoise", "carmine", "purple", "indigo", "green", "wathet") else "blue"
    tags: list[tuple[str, str]] = []
    dur_tag = _format_duration_tag(duration_sec)
    if dur_tag:
        tags.append((dur_tag, "neutral"))
    if status == "stopped":
        tags.append(("已停止", "orange"))
    elif status == "timeout":
        tags.append(("已超时", "orange"))
    elif backend_label and len(tags) < 2 and backend_label not in resolved_title:
        tags.append((backend_label, tag_color))

    elements = _md_to_card_elements(
        body_text,
        collapse_code_lines=collapse_code_lines,
        images=images,
    )
    if steps_md and step_count > 0:
        elements.append(
            build_collapsible_panel(
                f"📋 执行轨迹（共 {step_count} 步）",
                steps_md,
                expanded=False,
            )
        )

    resolved_width = _choose_width_mode(elements, raw_text=body_text, forced=width_mode)

    action_elems = build_session_action_elements(
        include_new=show_session_actions,
        history_options=history_options if show_session_actions else None,
        extra_columns=extra_columns,
    )
    elements.extend(action_elems)

    return {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": resolved_width},
        "header": build_card_header(
            resolved_title,
            template=template,
            subtitle=model_label,
            tags=tags or None,
        ),
        "body": {"elements": elements},
    }


def send_action_card(
    client: lark.Client,
    chat_id: str,
    text: str,
    *,
    include_new: bool = True,
    history_options: list[dict] | None = None,
    extra_columns: list[dict] | None = None,
    title: str = "",
    template: str = "blue",
    reply_to_message_id: str = "",
) -> str | None:
    """发送带轻量化操作栏的简洁状态卡片（Card JSON 2.0）。"""
    safe_text = _sanitize_card_markdown(text)
    elements: list[dict] = [{"tag": "markdown", "content": safe_text}]
    elements.extend(
        build_session_action_elements(
            include_new=include_new,
            history_options=history_options,
            extra_columns=extra_columns,
        )
    )
    card: dict = {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": "default"},
        "body": {"elements": elements},
    }
    if title:
        card["header"] = build_card_header(title, template=template)
    return _send_interactive_card(
        client,
        chat_id,
        card,
        fallback_text=text,
        reply_to_message_id=reply_to_message_id,
    )


def _clamp_doc_card_title(title: str) -> str:
    """裁剪云文档卡片顶栏标题，避免手机窄屏挤成多行。"""
    clean = _strip_md_title_markers(title) or "执行结果"
    suffix = "（云文档）"
    budget = max(8, MAX_CARD_TITLE_LEN - len(suffix))
    if len(clean) > budget:
        clean = clean[: budget - 1] + "…"
    return f"{clean}{suffix}"


def build_doc_card(
    doc_url: str,
    title: str,
    summary: str,
    *,
    duration_sec: float | None = None,
    steps_md: str = "",
    step_count: int = 0,
    show_session_actions: bool = False,
    history_options: list[dict] | None = None,
    theme_color: str = "turquoise",
) -> dict:
    """构造飞书云文档交付卡片（Card JSON 2.0，分端客户端内直开，按机器人主题配色）。"""
    safe_summary = _sanitize_card_markdown(summary)
    summary_md = (
        "✨ 本次内容较长，已为您自动生成飞书云文档，完整排版、表格与代码可直接在线查看。\n\n"
        f"{safe_summary}"
    )
    doc_btn_col = {
        "tag": "column",
        "width": "auto",
        "elements": [
            {
                "tag": "button",
                "type": "primary_filled",
                "size": "small",
                "text": {"tag": "plain_text", "content": "📖 打开飞书文档查看全文"},
                "behaviors": [_build_doc_open_url_behavior(doc_url)],
            }
        ],
    }
    elements: list[dict] = [{"tag": "markdown", "content": summary_md}]
    if steps_md and step_count > 0:
        elements.append(
            build_collapsible_panel(
                f"📋 执行轨迹（共 {step_count} 步）",
                steps_md,
                expanded=False,
            )
        )
    elements.extend(
        build_session_action_elements(
            include_new=show_session_actions,
            history_options=history_options if show_session_actions else None,
            extra_columns=[doc_btn_col],
        )
    )
    resolved_theme = theme_color or "turquoise"
    tags = []
    dur_tag = _format_duration_tag(duration_sec)
    if dur_tag:
        tags.append((dur_tag, "neutral"))
    tags.append(("云文档", resolved_theme))
    return {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": "default"},
        "header": build_card_header(
            _clamp_doc_card_title(title),
            template=resolved_theme,
            tags=tags,
        ),
        "body": {"elements": elements},
    }


def send_card(
    client: lark.Client,
    chat_id: str,
    text: str,
    title: str = "🤖 DSH 执行结果",
    open_id: str = "",
    config: dict | None = None,
    *,
    history_options: list[dict] | None = None,
    duration_sec: float | None = None,
    status: str = "",
    backend_label: str = "",
    steps_md: str = "",
    step_count: int = 0,
    images: list[dict] | None = None,
    extra_columns: list[dict] | None = None,
    reply_to_message_id: str = "",
    delivery_info: dict | None = None,
    theme_color: str = "blue",
    model_label: str = "",
    _allow_chunk: bool = True,
) -> str | None:
    """用飞书 Card JSON 2.0 发送内容，支持原位图片内嵌、原生表格、长代码折叠与 28KB 保护。"""
    config = config or {}
    doc_threshold = int(config.get("doc_threshold", DEFAULT_DOC_THRESHOLD))
    auto_create_doc = config.get("auto_create_doc", True)
    chunk_on_fallback = config.get("chunk_on_fallback", False)
    show_session_actions = bool(config.get("card_session_actions", False))
    collapse_code_lines = int(config.get("collapse_code_lines", DEFAULT_LONG_CODE_LINES))
    forced_width = str(config.get("card_width_mode") or "")
    resolved_theme = str(config.get("card_theme_color") or theme_color or "blue")

    if delivery_info is not None:
        delivery_info.setdefault("images_embedded", False)

    if len(text) > doc_threshold and auto_create_doc:
        try:
            doc_title = _extract_doc_title(text, default=title)
            doc_id, doc_url = create_feishu_doc(client, doc_title, text, open_id=open_id)
            summary = build_safe_doc_summary(text)
            msg_id = send_doc_card(
                client,
                chat_id,
                doc_url,
                title,
                summary,
                duration_sec=duration_sec,
                steps_md=steps_md,
                step_count=step_count,
                show_session_actions=show_session_actions,
                history_options=history_options if show_session_actions else None,
                reply_to_message_id=reply_to_message_id,
                theme_color=resolved_theme,
            )
            if msg_id:
                LOGGER.info("已成功生成飞书云文档并投递卡片: doc_id=%s doc_url=%s", doc_id, doc_url)
                return msg_id
            LOGGER.warning("云文档已生成但卡片与降级文本均发送失败，回退常规发送: doc_id=%s", doc_id)
        except Exception as e:
            LOGGER.warning("自动创建飞书文档失败（将回退为单张完整卡片，不分页）: %s", e)
            if chunk_on_fallback and _allow_chunk:
                safe_chunk = doc_threshold if doc_threshold >= 200 else 1500
                return send_chunked_cards(
                    client,
                    chat_id,
                    text,
                    title=title,
                    chunk_size=min(safe_chunk, 3000),
                    show_session_actions=show_session_actions,
                    history_options=history_options if show_session_actions else None,
                    reply_to_message_id=reply_to_message_id,
                )

    has_extras = bool(
        show_session_actions
        or images
        or steps_md
        or extra_columns
        or duration_sec is not None
        or status
    )
    card = build_result_card(
        text,
        title=title,
        status=status,
        duration_sec=duration_sec,
        backend_label=backend_label,
        steps_md=steps_md,
        step_count=step_count,
        images=images,
        show_session_actions=show_session_actions,
        history_options=history_options,
        extra_columns=extra_columns,
        collapse_code_lines=collapse_code_lines,
        width_mode=forced_width,
        theme_color=resolved_theme,
        model_label=model_label,
    )

    if not has_extras:
        body_elems = (card.get("body") or {}).get("elements") or []
        header_title = ((card.get("header") or {}).get("title") or {}).get("content", "")
        has_md = header_title != title or any(
            e.get("tag") in ("table", "column_set", "collapsible_panel", "img", "img_combination")
            or any(seg in e.get("content", "") for seg in ("**", "`", "#", "- ", "* ", "> "))
            for e in body_elems
        )
        if not has_md and all(e.get("tag") == "markdown" for e in body_elems):
            return send_text(client, chat_id, text)

    # 28KB 单卡体积与 180 递归元素红线兜底（单次序列化复用，严格防无限递归）
    fits, serialized_card, card_bytes = _serialize_card_and_check_limits(card)
    if not fits:
        LOGGER.warning("单张卡片体积或元素数逼近飞书上限（%d bytes），触发自动兜底", card_bytes)
        if auto_create_doc:
            try:
                doc_title = _extract_doc_title(text, default=title)
                doc_id, doc_url = create_feishu_doc(client, doc_title, text, open_id=open_id)
                summary = build_safe_doc_summary(text)
                msg_id = send_doc_card(
                    client,
                    chat_id,
                    doc_url,
                    title,
                    summary,
                    duration_sec=duration_sec,
                    steps_md=steps_md,
                    step_count=step_count,
                    show_session_actions=show_session_actions,
                    history_options=history_options if show_session_actions else None,
                    reply_to_message_id=reply_to_message_id,
                    theme_color=resolved_theme,
                )
                if msg_id:
                    return msg_id
                LOGGER.warning("超限兜底云文档卡片发送失败，改为安全分卡发送: doc_id=%s", doc_id)
            except Exception as e:
                LOGGER.warning("超限兜底建云文档失败，改为安全分卡发送: %s", e)
        if _allow_chunk:
            safe_chunk = doc_threshold if doc_threshold >= 200 else 1500
            return send_chunked_cards(
                client,
                chat_id,
                text,
                title=title,
                chunk_size=min(safe_chunk, 3000),
                show_session_actions=show_session_actions,
                history_options=history_options if show_session_actions else None,
                reply_to_message_id=reply_to_message_id,
            )
        # 已在分卡模式内仍超限：直接降级纯文本兜底，彻底杜绝无限递归
        return send_text(client, chat_id, text)

    send_info: dict = {}
    msg_id = _send_interactive_card(
        client,
        chat_id,
        card,
        fallback_text=text,
        reply_to_message_id=reply_to_message_id,
        delivery_info=send_info,
        _serialized_content=serialized_card,
    )
    if delivery_info is not None and images and send_info.get("card_sent"):
        delivery_info["images_embedded"] = True
    return msg_id


# ---------------------------------------------------------------------------
# 标题提取、安全摘要与代码块安全分块
# ---------------------------------------------------------------------------


def _strip_md_title_markers(raw: str) -> str:
    """去除标题里的 Markdown 包裹符号（如 `# **总结**` → `总结`）。"""
    cleaned = re.sub(r"^[#\s>`-]+", "", (raw or "").strip())
    cleaned = re.sub(r"\*\*|__|~~|`", "", cleaned)
    cleaned = cleaned.strip("*_ \t")
    return cleaned


def _extract_doc_title(text: str, default: str = "执行报告") -> str:
    """从文本首行或首个标题提取文档标题（去除成对粗体/代码等 Markdown 符号）。"""
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        cleaned = _strip_md_title_markers(line)
        if cleaned:
            return cleaned[:40]
    return f"{default}"


def build_safe_doc_summary(text: str, max_chars: int = 360) -> str:
    """为云文档卡片构造语法安全的结构化摘要（核心首段 + H1/H2 目录，纯代码/纯表格也不劈裂）。"""
    lines = text.splitlines()
    headings: list[str] = []
    lead_lines: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    code_blocks = 0
    table_blocks = 0
    in_table = False

    for raw in lines:
        s = raw.strip()
        m_open = _FENCE_OPEN_RE.match(raw)
        if not in_fence and m_open:
            in_fence = True
            in_table = False
            code_blocks += 1
            fence_char = m_open.group(2)[0]
            fence_len = len(m_open.group(2))
            continue
        if in_fence:
            if s.startswith(fence_char * fence_len) and s.strip(fence_char) == "":
                in_fence = False
            continue
        if _is_table_line(raw):
            if not in_table:
                table_blocks += 1
                in_table = True
            continue
        in_table = False
        if not s or re.fullmatch(r"[-*_]{3,}", s):
            continue
        m_h = _HEADING_LINE_RE.match(raw)
        if m_h:
            level = len(m_h.group(1))
            h_clean = _strip_md_title_markers(m_h.group(2))
            if level <= 2 and h_clean and len(headings) < 6:
                headings.append(h_clean[:32])
            continue
        if sum(len(x) for x in lead_lines) < max_chars and len(lead_lines) < 5:
            lead_lines.append(s)

    parts: list[str] = []
    if lead_lines:
        lead = "\n".join(lead_lines)
        if len(lead) > max_chars:
            lead = lead[: max_chars - 1].rstrip()
            if lead.count("**") % 2 == 1:
                lead = lead.rsplit("**", 1)[0].rstrip()
            if lead.count("`") % 2 == 1:
                lead = lead.rsplit("`", 1)[0].rstrip()
            lead += "…"
        parts.append(f"**核心摘要：**\n{lead}")

    if headings:
        outline = "\n".join(f"• {h}" for h in headings)
        parts.append(f"**文档目录：**\n{outline}")

    if parts:
        return "\n\n".join(parts)

    # 纯代码或纯表格内容：生成干净的结构化说明，绝不截出未闭合代码围栏或半行表格
    desc_items: list[str] = []
    if code_blocks:
        desc_items.append(f"{code_blocks} 段代码")
    if table_blocks:
        desc_items.append(f"{table_blocks} 个数据表格")
    if desc_items:
        return (
            f"**核心摘要：**\n文档包含 {' 与 '.join(desc_items)}（共 {len(lines)} 行），"
            "请点击下方按钮打开云文档查看完整排版。"
        )
    plain = _strip_md_title_markers(text.replace("\n", " "))[:max_chars].rstrip()
    return f"**核心摘要：**\n{plain}"


def _split_long_line(line: str, max_chars: int, max_bytes: int) -> list[str]:
    """将超长单行按字符数与 UTF-8 字节数双重上限硬切，严格推进索引防死循环。"""
    safe_chars = max(1, int(max_chars))
    safe_bytes = max(4, int(max_bytes))
    if len(line) <= safe_chars and len(line.encode("utf-8")) <= safe_bytes:
        return [line]
    pieces: list[str] = []
    start = 0
    n = len(line)
    while start < n:
        end = min(start + safe_chars, n)
        seg = line[start:end]
        while len(seg.encode("utf-8")) > safe_bytes and len(seg) > 1:
            end = start + max(1, len(seg) // 2)
            seg = line[start:end]
        if end <= start:
            end = start + 1
            seg = line[start:end]
        pieces.append(seg)
        start = end
    return pieces


def _split_text_chunks(text: str, max_chars: int = 1500, max_bytes: int = 20_000) -> list[str]:
    """按行且代码块安全地拆分超长文本（正确处理边界结束围栏、代码块内超长单行及 max_chars<=0 防护）。"""
    safe_chars = max(1, int(max_chars))
    safe_bytes = max(32, int(max_bytes))
    # 为可能自动补齐的围栏开关（```lang\n / \n```\n）预留安全余量
    line_char_budget = max(1, safe_chars - 24) if safe_chars > 32 else safe_chars
    line_byte_budget = max(16, safe_bytes - 64) if safe_bytes > 96 else safe_bytes

    raw_lines = text.splitlines(keepends=True)
    lines: list[str] = []
    for ln in raw_lines:
        body = ln.rstrip("\r\n")
        if len(body) > line_char_budget or len(body.encode("utf-8")) > line_byte_budget:
            parts = _split_long_line(body, line_char_budget, line_byte_budget)
            for idx, p in enumerate(parts):
                lines.append(p + ("\n" if idx < len(parts) - 1 or ln.endswith("\n") else ""))
        else:
            lines.append(ln)

    chunks: list[str] = []
    buf: list[str] = []
    curr_len = 0
    curr_bytes = 0
    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_header = "```"

    for line in lines:
        s = line.strip()
        is_opening = False
        is_closing = False
        m_open = _FENCE_OPEN_RE.match(line.rstrip("\r\n"))
        if not in_fence and m_open:
            is_opening = True
        elif in_fence and s.startswith(fence_char * fence_len) and s.strip(fence_char) == "":
            is_closing = True

        # 结束围栏恰好落在分块边界时：先并入当前块闭合代码块，绝不拆成“未闭合块 + 孤立结束围栏”
        if is_closing:
            buf.append(line)
            curr_len += len(line)
            curr_bytes += len(line.encode("utf-8"))
            in_fence = False
            continue

        line_bytes = len(line.encode("utf-8"))
        if (curr_len + len(line) > safe_chars or curr_bytes + line_bytes > safe_bytes) and buf:
            if in_fence:
                prefix_nl = "" if buf[-1].endswith("\n") else "\n"
                buf.append(f"{prefix_nl}{fence_char * fence_len}\n")
                chunks.append("".join(buf).strip())
                buf = [f"{fence_header}\n"]
                curr_len = len(buf[0])
                curr_bytes = len(buf[0].encode("utf-8"))
            else:
                chunks.append("".join(buf).strip())
                buf = []
                curr_len = 0
                curr_bytes = 0

        if is_opening and m_open is not None:
            in_fence = True
            fence_char = m_open.group(2)[0]
            fence_len = len(m_open.group(2))
            fence_header = m_open.group(2) + m_open.group(3)

        buf.append(line)
        curr_len += len(line)
        curr_bytes += line_bytes

    if buf:
        if in_fence:
            prefix_nl = "" if buf[-1].endswith("\n") else "\n"
            buf.append(f"{prefix_nl}{fence_char * fence_len}\n")
        chunks.append("".join(buf).strip())
    return chunks or [text]


# ---------------------------------------------------------------------------
# 飞书云文档：官方 Markdown Convert API + 本地增强版富文本解析降级
# ---------------------------------------------------------------------------


def _make_docx_text_run(
    content: str,
    *,
    bold: bool = False,
    italic: bool = False,
    strikethrough: bool = False,
    inline_code: bool = False,
    link_url: str = "",
) -> lark.docx.v1.TextElement:
    run_builder = lark.docx.v1.TextRun.builder().content(content)
    if bold or italic or strikethrough or inline_code or link_url:
        style_builder = lark.docx.v1.TextElementStyle.builder()
        if bold:
            style_builder.bold(True)
        if italic:
            style_builder.italic(True)
        if strikethrough:
            style_builder.strikethrough(True)
        if inline_code:
            style_builder.inline_code(True)
        if link_url:
            style_builder.link(lark.docx.v1.Link.builder().url(quote(link_url, safe=":/?&=#%+~@!")).build())
        run_builder.text_element_style(style_builder.build())
    return lark.docx.v1.TextElement.builder().text_run(run_builder.build()).build()


def _parse_inline_docx_runs(text: str) -> list[lark.docx.v1.TextElement]:
    """解析行内 Markdown 样式（加粗/斜体/删除线/行内代码/链接）为 Docx TextElements。"""
    elements: list[lark.docx.v1.TextElement] = []
    pos = 0
    for m in _INLINE_TOKEN_RE.finditer(text):
        if m.start() > pos:
            elements.append(_make_docx_text_run(text[pos : m.start()]))
        tok = m.group(1)
        if tok.startswith("`") and tok.endswith("`"):
            elements.append(_make_docx_text_run(tok[1:-1], inline_code=True))
        elif tok.startswith("**") and tok.endswith("**"):
            elements.append(_make_docx_text_run(tok[2:-2], bold=True))
        elif tok.startswith("~~") and tok.endswith("~~"):
            elements.append(_make_docx_text_run(tok[2:-2], strikethrough=True))
        elif tok.startswith("*") and tok.endswith("*"):
            elements.append(_make_docx_text_run(tok[1:-1], italic=True))
        elif m.group(2) is not None and m.group(3) is not None:
            elements.append(_make_docx_text_run(m.group(2), link_url=m.group(3)))
        else:
            elements.append(_make_docx_text_run(tok))
        pos = m.end()
    if pos < len(text):
        elements.append(_make_docx_text_run(text[pos:]))
    return elements or [_make_docx_text_run(text or " ")]


def _make_docx_block(
    bt: int,
    content: str,
    *,
    code_lang: str = "",
) -> lark.docx.v1.Block:
    if bt == 14:
        runs = [_make_docx_text_run(content)]
        text_builder = lark.docx.v1.Text.builder().elements(runs)
        lang_id = _DOCX_CODE_LANG_MAP.get(code_lang.lower())
        if lang_id:
            text_builder.style(lark.docx.v1.TextStyle.builder().language(lang_id).build())
        text_obj = text_builder.build()
    else:
        runs = _parse_inline_docx_runs(content)
        text_obj = lark.docx.v1.Text.builder().elements(runs).build()

    builder = lark.docx.v1.Block.builder().block_type(bt)
    if bt == 2:
        builder.text(text_obj)
    elif bt == 3:
        builder.heading1(text_obj)
    elif bt == 4:
        builder.heading2(text_obj)
    elif bt == 5:
        builder.heading3(text_obj)
    elif bt == 12:
        builder.bullet(text_obj)
    elif bt == 13:
        builder.ordered(text_obj)
    elif bt == 14:
        builder.code(text_obj)
    elif bt == 15:
        builder.quote(text_obj)
    return builder.build()


def _md_to_docx_blocks(text: str) -> list[lark.docx.v1.Block]:
    """把 Markdown 转换成飞书 Docx blocks（本地增强版，支持行内富文本与代码语言高亮）。"""
    normalized = md_table_to_codeblock(_normalize_file_links(text))
    lines = normalized.splitlines()
    blocks = []
    i = 0
    while i < len(lines):
        line = lines[i]
        trimmed = line.strip()
        if not trimmed:
            i += 1
            continue
        if trimmed.startswith("```"):
            lang = trimmed[3:].strip().split()[0] if trimmed[3:].strip() else ""
            code_lines = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            blocks.append(_make_docx_block(14, "\n".join(code_lines) or " ", code_lang=lang))
        elif trimmed.startswith("### "):
            blocks.append(_make_docx_block(5, trimmed[4:].strip()))
        elif trimmed.startswith("## "):
            blocks.append(_make_docx_block(4, trimmed[3:].strip()))
        elif trimmed.startswith("# "):
            blocks.append(_make_docx_block(3, trimmed[2:].strip()))
        elif trimmed.startswith("- ") or trimmed.startswith("* "):
            blocks.append(_make_docx_block(12, trimmed[2:].strip()))
        elif (m_ol := _ORDERED_LIST_ITEM_RE.match(trimmed)):
            blocks.append(_make_docx_block(13, m_ol.group(1).strip()))
        elif trimmed.startswith("> "):
            blocks.append(_make_docx_block(15, trimmed[2:].strip()))
        elif trimmed in ("---", "***"):
            b = lark.docx.v1.Block.builder().block_type(22).divider(lark.docx.v1.Divider.builder().build()).build()
            blocks.append(b)
        else:
            blocks.append(_make_docx_block(2, trimmed))
        i += 1
    return blocks


def _strip_readonly_table_merge_info(blocks: list) -> None:
    """飞书官方避坑：docx.convert 返回的 Table 块带只读字段 merge_info，插入前必须清除。"""
    for blk in blocks:
        table = getattr(blk, "table", None)
        if table is not None:
            prop = getattr(table, "property", None)
            if prop is not None and hasattr(prop, "merge_info"):
                prop.merge_info = None
        elif isinstance(blk, dict):
            t_dict = blk.get("table")
            if isinstance(t_dict, dict) and isinstance(t_dict.get("property"), dict):
                t_dict["property"].pop("merge_info", None)


def _collect_subtree_blocks(
    root_ids: list[str],
    block_map: dict[str, object],
) -> list[object]:
    """按 DFS 顺序收集指定顶层块及其全部后代块（供 document_block_descendant.create 批量写入）。"""
    ordered: list[object] = []
    visited: set[str] = set()

    def _visit(bid: str) -> None:
        if bid in visited or bid not in block_map:
            return
        visited.add(bid)
        blk = block_map[bid]
        ordered.append(blk)
        children = getattr(blk, "children", None) or []
        for cid in children:
            _visit(str(cid))

    for rid in root_ids:
        _visit(str(rid))
    return ordered


def _write_docx_descendants_batch(
    client: lark.Client,
    doc_id: str,
    children_ids: list[str],
    descendants: list,
    *,
    max_attempts: int = 3,
    backoff_base: float = 1.0,
) -> None:
    """批量写入嵌套块（支持表格与富文本结构），遇瞬时超时自动退避重试。"""
    last_err = "unknown error"
    for attempt in range(1, max_attempts + 1):
        req = (
            lark.docx.v1.CreateDocumentBlockDescendantRequest.builder()
            .document_id(doc_id)
            .block_id(doc_id)
            .request_body(
                lark.docx.v1.CreateDocumentBlockDescendantRequestBody.builder()
                .children_id(children_ids)
                .descendants(descendants)
                .build()
            )
            .build()
        )
        try:
            resp = client.docx.v1.document_block_descendant.create(req)
            if resp.success():
                return
            last_err = f"code={resp.code} msg={resp.msg}"
        except Exception as e:
            last_err = str(e)

        LOGGER.warning("写入文档嵌套块失败 (尝试 %d/%d): %s", attempt, max_attempts, last_err)
        if attempt < max_attempts and backoff_base > 0:
            time.sleep(backoff_base * (2 ** (attempt - 1)))

    raise RuntimeError(f"写入文档嵌套块失败: {last_err}")


def _try_write_via_official_convert(client: lark.Client, doc_id: str, text: str) -> bool:
    """优先调用飞书官方 `docx/v1/documents/blocks/convert` 将 Markdown 转换为原生文档块并写入。

    返回 True 表示写入成功；若接口未开通权限或返回结构异常，返回 False 以无缝降级。
    """
    convert_fn = getattr(getattr(getattr(client, "docx", None), "v1", None), "document", None)
    if convert_fn is None or not hasattr(convert_fn, "convert"):
        return False

    clean_md = _normalize_file_links(text)
    try:
        req = (
            lark.docx.v1.ConvertDocumentRequest.builder()
            .request_body(
                lark.docx.v1.ConvertDocumentRequestBody.builder()
                .content_type("markdown")
                .content(clean_md)
                .build()
            )
            .build()
        )
        resp = client.docx.v1.document.convert(req)
    except Exception as exc:
        LOGGER.info("官方 Markdown 转云文档接口不可用，降级本地解析: %s", exc)
        return False

    if not resp.success():
        LOGGER.info(
            "官方 Markdown 转云文档未生效（降级本地解析）: code=%s msg=%s",
            getattr(resp, "code", None),
            getattr(resp, "msg", None),
        )
        return False

    data = getattr(resp, "data", None)
    first_ids = getattr(data, "first_level_block_ids", None)
    blocks = getattr(data, "blocks", None)
    if not isinstance(first_ids, list) or not isinstance(blocks, list) or not first_ids or not blocks:
        return False

    _strip_readonly_table_merge_info(blocks)
    block_map = {str(getattr(b, "block_id", "")): b for b in blocks if getattr(b, "block_id", None)}
    if not block_map:
        return False

    # 按单批不超过 900 个块（飞书单次上限 1000）切分顶层块并写入
    batch_roots: list[str] = []
    batch_descendants: list[object] = []
    for rid in first_ids:
        sub = _collect_subtree_blocks([str(rid)], block_map)
        if not sub:
            continue
        if batch_roots and len(batch_descendants) + len(sub) > 900:
            _write_docx_descendants_batch(client, doc_id, batch_roots, batch_descendants)
            batch_roots = []
            batch_descendants = []
        batch_roots.append(str(rid))
        batch_descendants.extend(sub)

    if batch_roots:
        _write_docx_descendants_batch(client, doc_id, batch_roots, batch_descendants)
    return True


def _set_doc_permissions(client: lark.Client, doc_id: str, open_id: str = "") -> None:
    """尝试为文档设置阅读权限（给提问者授权 + 设置租户内可读）。"""
    if open_id:
        try:
            req = (
                lark.drive.v1.CreatePermissionMemberRequest.builder()
                .token(doc_id)
                .type("docx")
                .need_notification(False)
                .request_body(
                    lark.drive.v1.BaseMember.builder()
                    .member_type("openid")
                    .member_id(open_id)
                    .perm("view")
                    .build()
                )
                .build()
            )
            client.drive.v1.permission_member.create(req)
        except Exception as e:
            LOGGER.debug("为用户单独设置文档权限失败: %s", e)

    try:
        req = (
            lark.drive.v1.PatchPermissionPublicRequest.builder()
            .token(doc_id)
            .type("docx")
            .request_body(
                lark.drive.v1.PermissionPublicRequest.builder()
                .link_share_entity("tenant_readable")
                .build()
            )
            .build()
        )
        client.drive.v1.permission_public.patch(req)
    except Exception as e:
        LOGGER.debug("设置文档公共分享权限失败: %s", e)


def _delete_feishu_doc_quietly(client: lark.Client, doc_id: str) -> None:
    """写入失败时尽力清理空文档，避免残留空白云文档。"""
    try:
        req = (
            lark.drive.v1.DeleteFileRequest.builder()
            .file_token(doc_id)
            .type("docx")
            .build()
        )
        client.drive.v1.file.delete(req)
    except Exception as e:
        LOGGER.debug("清理失败的空文档异常: doc_id=%s err=%s", doc_id, e)


def _write_docx_blocks_batch(
    client: lark.Client,
    doc_id: str,
    chunk: list[lark.docx.v1.Block],
    *,
    max_attempts: int = 3,
    backoff_base: float = 1.0,
) -> None:
    """写入单批 docx blocks，遇到瞬时超时/异常时退避重试，全失败则抛错。"""
    last_err = "unknown error"
    for attempt in range(1, max_attempts + 1):
        child_req = (
            lark.docx.v1.CreateDocumentBlockChildrenRequest.builder()
            .document_id(doc_id)
            .block_id(doc_id)
            .request_body(
                lark.docx.v1.CreateDocumentBlockChildrenRequestBody.builder()
                .children(chunk)
                .build()
            )
            .build()
        )
        try:
            child_resp = client.docx.v1.document_block_children.create(child_req)
            if child_resp.success():
                return
            last_err = f"code={child_resp.code} msg={child_resp.msg}"
        except Exception as e:
            last_err = str(e)

        LOGGER.warning("写入文档 block 批次失败 (尝试 %d/%d): %s", attempt, max_attempts, last_err)
        if attempt < max_attempts and backoff_base > 0:
            time.sleep(backoff_base * (2 ** (attempt - 1)))

    raise RuntimeError(f"写入文档内容失败: {last_err}")


def create_feishu_doc(client: lark.Client, title: str, text: str, open_id: str = "") -> tuple[str, str]:
    """创建飞书云文档（优先官方 Markdown 转换 API，失败自动降级本地增强解析），返回 (doc_id, doc_url)。"""
    create_req = (
        lark.docx.v1.CreateDocumentRequest.builder()
        .request_body(
            lark.docx.v1.CreateDocumentRequestBody.builder()
            .title(title)
            .build()
        )
        .build()
    )
    create_resp = client.docx.v1.document.create(create_req)
    if not create_resp.success():
        raise RuntimeError(f"创建文档失败 (code={create_resp.code}): {create_resp.msg}")

    doc_id = create_resp.data.document.document_id
    doc_url = f"https://feishu.cn/docx/{doc_id}"

    wrote_via_convert = False
    try:
        wrote_via_convert = _try_write_via_official_convert(client, doc_id, text)
    except Exception as exc:
        LOGGER.warning("官方 Markdown 转换写入失败，清理并回退到本地块解析: %s", exc)
        # 嵌套块部分写入时清理重建最干净；此处若失败直接走外层清理抛错以免混杂
        _delete_feishu_doc_quietly(client, doc_id)
        raise

    if not wrote_via_convert:
        blocks = _md_to_docx_blocks(text)
        try:
            for i in range(0, len(blocks), 50):
                _write_docx_blocks_batch(client, doc_id, blocks[i : i + 50])
        except Exception:
            _delete_feishu_doc_quietly(client, doc_id)
            raise

    _set_doc_permissions(client, doc_id, open_id=open_id)
    return doc_id, doc_url


def _build_doc_open_url_behavior(doc_url: str) -> dict:
    """构造云文档按钮的 Card JSON 2.0 分端 open_url 行为（手机与电脑均在飞书端内打开）。"""
    encoded = quote(doc_url, safe="")
    pc_url = f"https://applink.feishu.cn/client/web_url/open?mode=appCenter&url={encoded}"
    mobile_url = f"https://applink.feishu.cn/client/docs/open?url={encoded}"
    return {
        "type": "open_url",
        "default_url": pc_url,
        "pc_url": pc_url,
        "android_url": mobile_url,
        "ios_url": mobile_url,
    }


def send_doc_card(
    client: lark.Client,
    chat_id: str,
    doc_url: str,
    title: str,
    summary: str,
    *,
    duration_sec: float | None = None,
    steps_md: str = "",
    step_count: int = 0,
    show_session_actions: bool = False,
    history_options: list[dict] | None = None,
    reply_to_message_id: str = "",
    theme_color: str = "turquoise",
) -> str | None:
    """发送包含飞书云文档跳转按钮的卡片（Card JSON 2.0，分端在客户端内打开）。"""
    card = build_doc_card(
        doc_url,
        title,
        summary,
        duration_sec=duration_sec,
        steps_md=steps_md,
        step_count=step_count,
        show_session_actions=show_session_actions,
        history_options=history_options,
        theme_color=theme_color,
    )
    fallback_txt = f"📖 {title}\n完整内容已生成飞书云文档：{doc_url}\n\n{summary}"
    return _send_interactive_card(
        client,
        chat_id,
        card,
        fallback_text=fallback_txt,
        reply_to_message_id=reply_to_message_id,
    )


def send_chunked_cards(
    client: lark.Client,
    chat_id: str,
    text: str,
    title: str = "🤖 执行结果",
    chunk_size: int = 1500,
    *,
    show_session_actions: bool = False,
    history_options: list[dict] | None = None,
    reply_to_message_id: str = "",
) -> str | None:
    """分段卡片发送：当无法生成云文档或超单卡 28KB 上限时降级使用，代码块安全拆分且防递归。"""
    chunks = _split_text_chunks(text, max_chars=chunk_size)
    total = len(chunks)
    last_msg_id: str | None = None
    for idx, chunk in enumerate(chunks, 1):
        sub_title = f"{title} ({idx}/{total})" if total > 1 else title
        is_last = idx == total
        last_msg_id = send_card(
            client,
            chat_id,
            chunk,
            title=sub_title,
            config={
                "auto_create_doc": False,
                "card_session_actions": bool(show_session_actions and is_last),
            },
            history_options=history_options if (show_session_actions and is_last) else None,
            reply_to_message_id=reply_to_message_id if idx == 1 else "",
            _allow_chunk=False,
        )
    return last_msg_id


send_response = send_card
