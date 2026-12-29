"""飞书客户端封装：消息解析、权限判断、消息发送。"""

import json
import logging
import re
import time
from urllib.parse import quote

import lark_oapi as lark
from lark_oapi.api.im.v1.model.p2_im_message_receive_v1 import P2ImMessageReceiveV1

LOGGER = logging.getLogger("feishu_codex_bridge.feishu")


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
        # 富文本（post）消息没有 "text" 字段，需要按段落拍平
        text = _post_to_text(parsed)
    # 去掉飞书 @ 机器人的占位符 <at user_id="..."></at>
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


def send_text(client: lark.Client, chat_id: str, text: str) -> None:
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


def md_table_to_codeblock(text: str) -> str:
    """把 Markdown 表格块转成等宽代码块（飞书卡片 markdown 不支持表格）。

    识别连续的 `| ... |` 行（含 `|---|` 分隔行），整体包进 ``` 代码块，
    使表格在飞书卡片里以等宽字体对齐显示。
    """
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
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


def _split_md_blocks(text: str) -> list:
    """把文本切成 (kind, data) 块：kind 为 'text' 或 'table'。

    table 的 data 是行列表，每行是单元格列表（去掉分隔行 `|---|`）。
    """
    lines = text.splitlines()
    blocks: list = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.lstrip().startswith("|") and line.count("|") >= 2:
            rows = []
            while i < len(lines) and lines[i].lstrip().startswith("|") and lines[i].count("|") >= 2:
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                # 跳过 `| --- | --- |` 分隔行
                if not all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
                    rows.append(cells)
                i += 1
            if rows:
                blocks.append(("table", rows))
        else:
            buf = [line]
            i += 1
            while i < len(lines) and not (lines[i].lstrip().startswith("|") and lines[i].count("|") >= 2):
                buf.append(lines[i])
                i += 1
            blocks.append(("text", "\n".join(buf)))
    return blocks


def _table_to_column_set(rows: list) -> dict:
    """把表格行转成飞书卡片 column_set 组件（多列并排，表头加粗、斑马纹）。"""
    ncols = max(len(r) for r in rows)
    # 每列一个 column，纵向排列该列所有单元格；表头行用加粗
    columns = []
    for ci in range(ncols):
        elements = []
        for ri, row in enumerate(rows):
            cell = row[ci] if ci < len(row) else ""
            content = cell
            if ri == 0 and cell:
                content = f"**{cell}**"
            elif not cell:
                content = "-"
            elements.append({"tag": "div", "text": {"tag": "lark_md", "content": content}})
        columns.append({
            "tag": "column",
            "width": "weighted",
            "weight": 1,
            "vertical_align": "top",
            "elements": elements,
        })
    return {"tag": "column_set", "flex_mode": "none", "columns": columns}


_NON_IMAGE_KEY_MD_IMG_RE = re.compile(r"!\[([^\]]*)\]\((?!img_)([^)\r\n]+)\)")


def _sanitize_card_markdown(text: str) -> str:
    """把卡片 markdown 里非飞书 image_key 的 `![alt](path/url)` 转成安全文案。

    飞书互动卡片会严格校验 `![...](...)`，若括号内不是 `img_` 开头的
    image_key（即使是本机路径或行内代码里的示例），整张卡片都会报
    code=230099 / ErrCode 11310 而发送失败。
    """
    def _repl(match: re.Match) -> str:
        alt = match.group(1).strip()
        target = match.group(2).strip()
        if target.lower().startswith(("http://", "https://")):
            return f"[{alt or '图片'}]({target})"
        name = target.split("#", 1)[0].rstrip("/").rsplit("/", 1)[-1]
        label = alt or name or "图片"
        return f"🖼️ {label}"

    return _NON_IMAGE_KEY_MD_IMG_RE.sub(_repl, text)


def _md_to_card_elements(text: str) -> list:
    """把 markdown 文本转成卡片 elements：文本→markdown 元素，表格→column_set。"""
    safe_text = _sanitize_card_markdown(text)
    elements = []
    for kind, data in _split_md_blocks(safe_text):
        if kind == "table":
            elements.append(_table_to_column_set(data))
        else:
            content = data.strip()
            if content:
                elements.append({"tag": "markdown", "content": content})
    return elements or [{"tag": "markdown", "content": safe_text}]


def _session_action_column(
    label: str,
    cmd: str,
    icon_token: str,
    btn_type: str = "text",
) -> dict:
    """构造卡片 JSON 2.0 底部会话操作按钮所在的单列。"""
    return {
        "tag": "column",
        "width": "auto",
        "elements": [
            {
                "tag": "button",
                "type": btn_type,
                "size": "small",
                "text": {"tag": "plain_text", "content": label},
                "icon": {"tag": "standard_icon", "token": icon_token},
                "behaviors": [{"type": "callback", "value": {"cmd": cmd}}],
            }
        ],
    }


def _session_history_select_column(history_options: list[dict]) -> dict:
    """构造卡片 JSON 2.0 底部的「历史会话」下拉单选列（select_static）。"""
    return {
        "tag": "column",
        "width": "auto",
        "elements": [
            {
                "tag": "select_static",
                "name": "session_history",
                "type": "text",
                "width": "default",
                "placeholder": {"tag": "plain_text", "content": "历史会话"},
                "behaviors": [
                    {"type": "callback", "value": {"cmd": "/switch"}}
                ],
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


def build_session_action_elements(
    *,
    include_new: bool = True,
    history_options: list[dict] | None = None,
    extra_columns: list[dict] | None = None,
) -> list[dict]:
    """构造卡片 JSON 2.0 底部的分割线与轻量化会话操作行（新建对话 / 历史会话下拉）。"""
    columns: list[dict] = list(extra_columns or [])
    if include_new:
        columns.append(_session_action_column("新建对话", "/new", "add-chat_outlined"))
    if history_options:
        columns.append(_session_history_select_column(history_options))
    if not columns:
        return []
    return [
        {"tag": "hr"},
        {
            "tag": "column_set",
            "flex_mode": "flow",
            "horizontal_spacing": "default",
            "columns": columns,
        },
    ]


def _send_interactive_card(
    client: lark.Client,
    chat_id: str,
    card: dict,
    *,
    fallback_text: str | None = None,
) -> bool:
    """发送飞书交互卡片；失败时按需降级为纯文本。"""
    content = json.dumps(card, ensure_ascii=False)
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
        return True
    LOGGER.error(
        "发送卡片失败%s: code=%s msg=%s",
        "，降级为纯文本发送" if fallback_text is not None else "",
        response.code,
        response.msg,
    )
    if fallback_text is not None:
        send_text(client, chat_id, fallback_text)
    return False


def send_action_card(
    client: lark.Client,
    chat_id: str,
    text: str,
    *,
    include_new: bool = True,
    history_options: list[dict] | None = None,
    title: str = "",
) -> None:
    """发送带轻量化会话操作栏的简洁状态卡片（Card JSON 2.0）。"""
    safe_text = _sanitize_card_markdown(text)
    elements: list[dict] = [{"tag": "markdown", "content": safe_text}]
    elements.extend(
        build_session_action_elements(
            include_new=include_new,
            history_options=history_options,
        )
    )
    card: dict = {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": "fill"},
        "body": {"elements": elements},
    }
    if title:
        card["header"] = {
            "title": {"tag": "plain_text", "content": title},
            "template": "blue",
        }
    _send_interactive_card(client, chat_id, card, fallback_text=text)


def send_card(
    client: lark.Client,
    chat_id: str,
    text: str,
    title: str = "🤖 DSH 执行结果",
    open_id: str = "",
    config: dict | None = None,
    *,
    history_options: list[dict] | None = None,
) -> None:
    """用飞书消息卡片发送内容，markdown 会被渲染（表格转 column_set 多列组件）。

    - 文本较短（<= doc_threshold）：直接渲染单张卡片。
    - 文本较长（> doc_threshold 且 auto_create_doc 为真）：自动创建飞书云文档，并在卡片中展示摘要与直接查看按钮。
    - 若云文档创建失败：默认降级为单张完整卡片发送（不分页打扰），若配置 chunk_on_fallback 为真才分段。
    - 若配置 card_session_actions 为真：升级为 Card JSON 2.0 并在底部附加轻量化「新建对话 / 历史会话」操作栏（纯文本也走卡片渲染）。
    """
    config = config or {}
    doc_threshold = int(config.get("doc_threshold", 1500))
    auto_create_doc = config.get("auto_create_doc", True)
    chunk_on_fallback = config.get("chunk_on_fallback", False)
    show_session_actions = bool(config.get("card_session_actions", False))

    if len(text) > doc_threshold and auto_create_doc:
        try:
            doc_title = _extract_doc_title(text, default=title)
            doc_id, doc_url = create_feishu_doc(client, doc_title, text, open_id=open_id)
            summary = text.strip()[:350].rstrip()
            send_doc_card(
                client,
                chat_id,
                doc_url,
                title,
                summary,
                show_session_actions=show_session_actions,
                history_options=history_options if show_session_actions else None,
            )
            LOGGER.info("已成功生成飞书云文档并投递卡片: doc_id=%s doc_url=%s", doc_id, doc_url)
            return
        except Exception as e:
            LOGGER.warning("自动创建飞书文档失败（将回退为单张完整卡片，不分页）: %s", e)
            if chunk_on_fallback:
                send_chunked_cards(
                    client,
                    chat_id,
                    text,
                    title=title,
                    chunk_size=doc_threshold,
                    show_session_actions=show_session_actions,
                    history_options=history_options if show_session_actions else None,
                )
                return

    elements = _md_to_card_elements(text)
    has_md = any(
        e["tag"] == "column_set" or any(seg in e.get("content", "") for seg in ("**", "`", "#", "- ", "* ", "> "))
        for e in elements
    )
    if not show_session_actions and not has_md and all(e["tag"] == "markdown" for e in elements):
        send_text(client, chat_id, text)
        return
    # content 只放 card 对象本身（不含 msg_type；msg_type 在请求体独立字段）
    if show_session_actions:
        card = {
            "schema": "2.0",
            "config": {"update_multi": True, "width_mode": "fill"},
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": "blue",
            },
            "body": {
                "elements": elements
                + build_session_action_elements(history_options=history_options),
            },
        }
    else:
        card = {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": "blue",
            },
            "elements": elements,
        }
    _send_interactive_card(client, chat_id, card, fallback_text=text)


def _extract_doc_title(text: str, default: str = "执行报告") -> str:
    """从文本首行或首个标题提取文档标题。"""
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        cleaned = re.sub(r"^[#\s*`>-]+", "", line).strip()
        if cleaned:
            return cleaned[:40]
    return f"{default}"


def _split_text_chunks(text: str, max_chars: int = 1500) -> list[str]:
    """按行安全拆分超长文本，保证单条卡片在限制字符以内。"""
    lines = text.splitlines(keepends=True)
    chunks: list[str] = []
    buf: list[str] = []
    curr_len = 0
    for line in lines:
        if curr_len + len(line) > max_chars and buf:
            chunks.append("".join(buf).strip())
            buf = []
            curr_len = 0
        buf.append(line)
        curr_len += len(line)
    if buf:
        chunks.append("".join(buf).strip())
    return chunks or [text]


def _make_docx_text_run(content: str) -> lark.docx.v1.TextElement:
    return lark.docx.v1.TextElement.builder().text_run(
        lark.docx.v1.TextRun.builder().content(content).build()
    ).build()


def _make_docx_block(bt: int, content: str) -> lark.docx.v1.Block:
    text_obj = lark.docx.v1.Text.builder().elements([_make_docx_text_run(content)]).build()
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
    """把 Markdown 转换成飞书 Docx blocks。"""
    normalized = md_table_to_codeblock(text)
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
            code_lines = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            blocks.append(_make_docx_block(14, "\n".join(code_lines) or " "))
        elif trimmed.startswith("### "):
            blocks.append(_make_docx_block(5, trimmed[4:].strip()))
        elif trimmed.startswith("## "):
            blocks.append(_make_docx_block(4, trimmed[3:].strip()))
        elif trimmed.startswith("# "):
            blocks.append(_make_docx_block(3, trimmed[2:].strip()))
        elif trimmed.startswith("- ") or trimmed.startswith("* "):
            blocks.append(_make_docx_block(12, trimmed[2:].strip()))
        elif re.match(r"^\d+\.\s", trimmed):
            m = re.match(r"^\d+\.\s(.*)", trimmed)
            blocks.append(_make_docx_block(13, m.group(1).strip() if m else trimmed))
        elif trimmed.startswith("> "):
            blocks.append(_make_docx_block(15, trimmed[2:].strip()))
        elif trimmed in ("---", "***"):
            b = lark.docx.v1.Block.builder().block_type(22).divider(lark.docx.v1.Divider.builder().build()).build()
            blocks.append(b)
        else:
            blocks.append(_make_docx_block(2, trimmed))
        i += 1
    return blocks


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
    """创建飞书云文档，写入 blocks 内容并设置权限，返回 (doc_id, doc_url)。"""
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

    blocks = _md_to_docx_blocks(text)
    # 飞书 API 限制单次插入最多 50 个 block
    try:
        for i in range(0, len(blocks), 50):
            _write_docx_blocks_batch(client, doc_id, blocks[i : i + 50])
    except Exception:
        _delete_feishu_doc_quietly(client, doc_id)
        raise

    _set_doc_permissions(client, doc_id, open_id=open_id)
    return doc_id, doc_url


def _build_doc_open_url_behavior(doc_url: str) -> dict:
    """构造云文档按钮的 Card JSON 2.0 分端 open_url 行为（在飞书客户端内打开）。

    - PC 端：走 client/web_url/open?mode=appCenter&url=... 在飞书端内标签页打开，
      避免跳外部浏览器要求登录。
    - 手机端（Android / iOS）：走 client/docs/open?url=... 唤起飞书原生云文档。
    - default_url：兜底同样使用端内 web_url/open，避免回退为外部浏览器跳转。
    """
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
    show_session_actions: bool = False,
    history_options: list[dict] | None = None,
) -> None:
    """发送包含飞书云文档跳转按钮的卡片（Card JSON 2.0，分端在客户端内打开）。"""
    safe_summary = _sanitize_card_markdown(summary)
    summary_md = (
        "✨ 本次任务内容较长，已为您自动转成飞书云文档，完整排版、目录及代码可直接在线查看。\n\n"
        f"**核心摘要：**\n{safe_summary}\n\n..."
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
    card = {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": "fill"},
        "header": {
            "title": {"tag": "plain_text", "content": f"{title}（已生成飞书云文档）"},
            "template": "blue",
        },
        "body": {
            "elements": [
                {"tag": "markdown", "content": summary_md},
                *build_session_action_elements(
                    include_new=show_session_actions,
                    history_options=history_options if show_session_actions else None,
                    extra_columns=[doc_btn_col],
                ),
            ],
        },
    }
    _send_interactive_card(client, chat_id, card)


def send_chunked_cards(
    client: lark.Client,
    chat_id: str,
    text: str,
    title: str = "🤖 执行结果",
    chunk_size: int = 1500,
    *,
    show_session_actions: bool = False,
    history_options: list[dict] | None = None,
) -> None:
    """分段卡片发送：当无法生成云文档时降级使用，避免消息被飞书截断。"""
    chunks = _split_text_chunks(text, max_chars=chunk_size)
    total = len(chunks)
    for idx, chunk in enumerate(chunks, 1):
        sub_title = f"{title} ({idx}/{total})" if total > 1 else title
        is_last = idx == total
        send_card(
            client,
            chat_id,
            chunk,
            title=sub_title,
            config={
                "auto_create_doc": False,
                "card_session_actions": bool(show_session_actions and is_last),
            },
            history_options=history_options if (show_session_actions and is_last) else None,
        )


send_response = send_card
