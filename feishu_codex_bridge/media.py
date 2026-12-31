"""飞书图片与文件（含 PDF/Office 等）双向收发及临时资源自动清理。

职责：
1. 收取：解析飞书消息中的图片（image / post 内嵌 img）与文件（file），
   经 `im.v1.message_resource.get` 下载到 `<workdir>/.feishu_inbox/`。
2. 回传：从 AI 回复文本中提取引用的本机图片与交付类文件（PDF/DOCX/XLSX 等），
   经 `im.v1.image.create` / `im.v1.file.create` 上传并以独立消息发回飞书，
   自动跳过 `.feishu_inbox/`、与本轮入站附件内容哈希相同的副本，以及本次任务
   开始前已存在的历史档案引用（仅显式要求发送或 `.feishu_outbox/` 交付物例外）。
3. 清理：启动清扫 + 每次收件清扫 + 后台定时清扫（TTL 过期 + 总容量上限 LRU 淘汰）
   + 新会话/空闲轮换立即清空，确保下载资源不会越积越多。
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import unquote, urlparse

import json
import lark_oapi as lark
from lark_oapi.api.im.v1.model.p2_im_message_receive_v1 import P2ImMessageReceiveV1

LOGGER = logging.getLogger("feishu_codex_bridge.media")

INBOX_DIR_NAME = ".feishu_inbox"
OUTBOX_DIR_NAME = ".feishu_outbox"

# 飞书单资源上传大小上限
FEISHU_MAX_IMAGE_BYTES = 10 * 1024 * 1024   # 10 MB
FEISHU_MAX_FILE_BYTES = 30 * 1024 * 1024    # 30 MB

DEFAULT_RETENTION_HOURS = 24.0
DEFAULT_MAX_INBOX_MB = 100.0
DEFAULT_MAX_DOWNLOAD_MB = 30.0
DEFAULT_MAX_SEND_PER_REPLY = 5
DEFAULT_CLEANER_INTERVAL_SEC = 1800.0
ACK_PREVIEW_LEN = 20

IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})
FILE_EXTS = frozenset({
    ".pdf",
    ".docx",
    ".doc",
    ".xlsx",
    ".xls",
    ".pptx",
    ".ppt",
    ".zip",
    ".csv",
})
ALL_OUTGOING_EXTS = IMAGE_EXTS | FILE_EXTS

_FILE_TYPE_MAP = {
    ".opus": "opus",
    ".mp4": "mp4",
    ".pdf": "pdf",
    ".doc": "doc",
    ".docx": "doc",
    ".xls": "xls",
    ".xlsx": "xls",
    ".ppt": "ppt",
    ".pptx": "ppt",
}

_EXT_PATTERN = "|".join(
    sorted((ext.lstrip(".") for ext in ALL_OUTGOING_EXTS), key=len, reverse=True)
)
_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\r\n]+)\)")
_BACKTICK_RE = re.compile(r"`([^`\r\n]+)`")
_ABS_PATH_RE = re.compile(
    rf"(?<![\w:/])(/(?:Users|tmp|var|private)/[^\s\"'`<>()\[\]]+?\.(?:{_EXT_PATTERN}))"
    r"(?=$|[\s\"'`<>()\[\],.;:!?，。；：！？])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class IncomingAttachment:
    """飞书入站消息里解析出的待下载附件元数据。"""

    kind: str  # "image" | "file"
    key: str   # image_key 或 file_key
    name: str = ""


@dataclass(frozen=True)
class DownloadedAttachment:
    """已下载到本地的入站附件。"""

    kind: str  # "image" | "file"
    key: str
    path: Path
    original_name: str = ""
    sha256: str = ""


@dataclass(frozen=True)
class OutgoingMedia:
    """待回传飞书的本机图片或文件。"""

    kind: str  # "image" | "file"
    path: Path


def get_inbox_dir(workdir: str | Path) -> Path:
    return Path(workdir) / INBOX_DIR_NAME


def get_outbox_dir(workdir: str | Path) -> Path:
    return Path(workdir) / OUTBOX_DIR_NAME


def _iter_post_blocks(parsed: dict) -> Iterable[list]:
    """遍历富文本（post）的段落列表，兼容平铺与按语言包裹两种结构。"""
    blocks = parsed.get("content") or parsed.get("content_v2")
    if isinstance(blocks, list):
        for para in blocks:
            if isinstance(para, list):
                yield para
        return
    for val in parsed.values():
        if isinstance(val, dict):
            sub = val.get("content") or val.get("content_v2")
            if isinstance(sub, list):
                for para in sub:
                    if isinstance(para, list):
                        yield para


def extract_attachments(event: P2ImMessageReceiveV1) -> list[IncomingAttachment]:
    """从飞书消息事件中提取所有可下载的图片与文件附件（不发网络请求）。"""
    msg = getattr(getattr(event, "event", None), "message", None)
    if msg is None:
        return []
    msg_type = str(getattr(msg, "message_type", "") or "").strip().lower()
    raw = getattr(msg, "content", "") or ""
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(parsed, dict):
        return []

    items: list[IncomingAttachment] = []
    seen: set[tuple[str, str]] = set()

    def _add(kind: str, key: str, name: str = "") -> None:
        key = str(key or "").strip()
        if not key or (kind, key) in seen:
            return
        seen.add((kind, key))
        items.append(IncomingAttachment(kind=kind, key=key, name=str(name or "").strip()))

    if msg_type == "image":
        _add("image", parsed.get("image_key", ""))
    elif msg_type == "file":
        _add("file", parsed.get("file_key", ""), parsed.get("file_name", ""))
    elif msg_type == "post":
        def _collect_files(container: object) -> None:
            if not isinstance(container, dict):
                return
            files = container.get("files")
            if isinstance(files, list):
                for fobj in files:
                    if not isinstance(fobj, dict) or fobj.get("is_folder"):
                        continue
                    _add("file", fobj.get("file_key", ""), fobj.get("file_name", ""))

        _collect_files(parsed)
        for val in parsed.values():
            _collect_files(val)
        for para in _iter_post_blocks(parsed):
            for el in para:
                if not isinstance(el, dict):
                    continue
                tag = el.get("tag")
                if tag == "img":
                    _add("image", el.get("image_key", ""))
                elif tag in ("file", "media"):
                    _add("file", el.get("file_key", ""), el.get("file_name", ""))
    return items


def _sniff_extension(header: bytes, kind: str) -> str:
    """按文件头魔数推断扩展名，避免无后缀图片无法被 AI 工具识别。"""
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if header.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return ".webp"
    if header.startswith(b"BM"):
        return ".bmp"
    if header.startswith(b"%PDF"):
        return ".pdf"
    return ".png" if kind == "image" else ""


def _sanitize_filename(name: str, fallback: str) -> str:
    """清理文件名，防止路径穿越和非法字符。"""
    cleaned = str(name or "").replace("\\", "/").split("/")[-1].strip()
    cleaned = cleaned.lstrip(".")
    cleaned = re.sub(r"[\x00-\x1f<>:\"|?*]", "_", cleaned)
    cleaned = re.sub(r"\s+", "_", cleaned).strip("._")
    if not cleaned:
        return fallback
    if len(cleaned) > 100:
        stem = Path(cleaned).stem[:80]
        suffix = Path(cleaned).suffix[:20]
        cleaned = f"{stem}{suffix}" or fallback
    return cleaned


def download_attachment(
    client: lark.Client,
    message_id: str,
    attachment: IncomingAttachment,
    inbox_dir: Path,
    *,
    max_download_mb: float = DEFAULT_MAX_DOWNLOAD_MB,
    index: int = 1,
) -> DownloadedAttachment:
    """调用飞书接口下载单个消息资源到 inbox_dir，并做大小保护与原子落盘。"""
    req = (
        lark.im.v1.GetMessageResourceRequest.builder()
        .message_id(message_id)
        .file_key(attachment.key)
        .type(attachment.kind)
        .build()
    )
    resp = client.im.v1.message_resource.get(req)
    if not resp.success():
        raise RuntimeError(
            f"下载飞书{attachment.kind}失败 (code={resp.code}): {resp.msg}"
        )

    stream = getattr(resp, "file", None)
    if stream is None:
        raise RuntimeError("飞书响应缺少文件内容")

    max_bytes = int(max(1.0, float(max_download_mb)) * 1024 * 1024)
    chunks: list[bytes] = []
    total = 0
    while True:
        buf = stream.read(65536)
        if not buf:
            break
        total += len(buf)
        if total > max_bytes:
            raise ValueError(
                f"附件大小超过限制（上限 {max_download_mb:.0f} MB），已跳过下载"
            )
        chunks.append(buf)
    data = b"".join(chunks)
    if not data:
        raise RuntimeError("下载到的附件内容为空")

    raw_name = attachment.name or getattr(resp, "file_name", "") or ""
    safe_base = _sanitize_filename(raw_name, fallback=attachment.key[-12:] or "media")
    if not Path(safe_base).suffix:
        ext = _sniff_extension(data[:16], attachment.kind)
        if ext:
            safe_base = f"{safe_base}{ext}"

    inbox_dir.mkdir(parents=True, exist_ok=True)
    ts = int(time.time())
    short_mid = re.sub(r"[^A-Za-z0-9]", "", message_id)[-8:] or "msg"
    target = inbox_dir / f"{ts}_{short_mid}_{index}_{safe_base}"
    tmp_path = inbox_dir / f".{target.name}.tmp"
    try:
        tmp_path.write_bytes(data)
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    digest = hashlib.sha256(data).hexdigest()

    LOGGER.info(
        "已下载飞书附件: kind=%s key=%s size=%dB -> %s",
        attachment.kind,
        attachment.key,
        len(data),
        target.name,
    )
    return DownloadedAttachment(
        kind=attachment.kind,
        key=attachment.key,
        path=target,
        original_name=raw_name or target.name,
        sha256=digest,
    )


def download_event_attachments(
    client: lark.Client,
    event: P2ImMessageReceiveV1,
    attachments: list[IncomingAttachment],
    workdir: str | Path,
    *,
    max_download_mb: float = DEFAULT_MAX_DOWNLOAD_MB,
) -> tuple[list[DownloadedAttachment], list[str]]:
    """批量下载事件中的所有附件，返回 (成功列表, 失败原因列表)。"""
    message_id = str(getattr(event.event.message, "message_id", "") or "")
    inbox = get_inbox_dir(workdir)
    downloaded: list[DownloadedAttachment] = []
    errors: list[str] = []
    for idx, att in enumerate(attachments, 1):
        try:
            item = download_attachment(
                client,
                message_id,
                att,
                inbox,
                max_download_mb=max_download_mb,
                index=idx,
            )
            downloaded.append(item)
        except Exception as exc:
            LOGGER.warning(
                "下载附件失败: message_id=%s kind=%s key=%s err=%s",
                message_id,
                att.kind,
                att.key,
                exc,
            )
            errors.append(str(exc))
    return downloaded, errors


def build_prompt_with_attachments(
    text: str,
    downloaded: list[DownloadedAttachment],
    download_errors: list[str] | None = None,
) -> str:
    """把文字与已下载到本地的附件路径拼成给 AI 后端的完整 prompt。"""
    if not downloaded:
        return text
    lines = []
    for item in downloaded:
        if item.kind == "image":
            lines.append(f"- 图片：{item.path}")
        else:
            label = f"文件（{item.original_name}）" if item.original_name else "文件"
            lines.append(f"- {label}：{item.path}")
    block = "\n".join(lines)
    err_note = ""
    if download_errors:
        err_note = f"\n（另有 {len(download_errors)} 个附件下载失败：{download_errors[0]}）"

    if text:
        return (
            f"{text}\n\n"
            "[用户随消息附带了以下本地文件，请使用读取工具查看内容并结合回答：]\n"
            f"{block}{err_note}"
        )
    return (
        "用户发送了以下飞书附件（已下载到本地，请使用读取工具查看内容并回复用户）：\n"
        f"{block}{err_note}"
    )


def format_ack_preview(text: str, limit: int = ACK_PREVIEW_LEN) -> str:
    """把消息文本压成单行短预览，最多显示 limit 个字符（超出用省略号）。"""
    compact = " ".join(text.split())
    if len(compact) <= limit:
        return compact
    return compact[: max(1, limit - 1)].rstrip() + "…"


def format_ack_summary(
    text: str,
    downloaded: list[DownloadedAttachment],
    text_limit: int = ACK_PREVIEW_LEN,
) -> str:
    """生成给用户的简短确认文案（不暴露内部本地路径提示词）。"""
    preview = format_ack_preview(text, text_limit)
    if not downloaded:
        return preview
    img_count = sum(1 for d in downloaded if d.kind == "image")
    file_names = [d.original_name or d.path.name for d in downloaded if d.kind != "image"]
    tags: list[str] = []
    if img_count:
        tags.append(f"图片 x{img_count}")
    for fn in file_names[:3]:
        tags.append(f"文件: {fn}")
    if len(file_names) > 3:
        tags.append(f"等 {len(file_names)} 个文件")
    prefix = f"[{' / '.join(tags)}]"
    if preview:
        return f"{prefix} {preview}"
    return prefix


def _resolve_candidate_path(raw: str, workdir: Optional[Path]) -> Optional[Path]:
    """把 Markdown 链接、file:// URI 或本地路径解析为存在的本机文件路径。"""
    cand = raw.strip().strip("<>\"'")
    if not cand:
        return None
    lower = cand.lower()
    if lower.startswith(("http://", "https://", "mailto:", "data:", "conversation://")):
        return None

    if lower.startswith("file://"):
        parsed = urlparse(cand)
        path_str = unquote(parsed.path or "")
    else:
        # 去掉锚点（如 #L1-L20）或查询串
        path_str = cand.split("#", 1)[0].split("?", 1)[0].strip()
        if not path_str:
            return None
        if path_str.startswith("~/"):
            path_str = str(Path.home() / path_str[2:])

    if not path_str:
        return None

    def _check(p: Path) -> Optional[Path]:
        try:
            if p.is_file() and p.suffix.lower() in ALL_OUTGOING_EXTS:
                return p.resolve()
        except OSError:
            return None
        return None

    p = Path(path_str)
    if p.is_absolute():
        found = _check(p)
        if found:
            return found
        if "%" in path_str:
            return _check(Path(unquote(path_str)))
        return None

    if workdir is not None:
        found = _check(workdir / p)
        if found:
            return found
        if "%" in path_str:
            return _check(workdir / unquote(path_str))
    return None


def _is_under_dir(path: Path, directory: Optional[Path]) -> bool:
    if directory is None:
        return False
    try:
        path.resolve().relative_to(directory.resolve())
        return True
    except (ValueError, OSError):
        return False


def _sha256_file(path: Path) -> Optional[str]:
    """计算本地文件的 SHA-256 十六进制摘要，读取失败时返回 None。"""
    hasher = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                hasher.update(chunk)
    except OSError:
        return None
    return hasher.hexdigest()


def extract_outgoing_media(
    text: str,
    workdir: str | Path | None = None,
    *,
    exclude_paths: Iterable[Path] = (),
    exclude_hashes: Iterable[str] = (),
    min_mtime: float | None = None,
    max_items: int = DEFAULT_MAX_SEND_PER_REPLY,
) -> list[OutgoingMedia]:
    """从 AI 回复中按出现顺序提取需要回传飞书的本机图片和交付类文件。

    自动排除 `.feishu_inbox/` 目录、`exclude_paths` 中的入站附件，以及与本轮入站附件
    内容哈希（SHA-256）完全一致的文件（如复制/改名归档的副本），避免回传原图/原文件；
    `min_mtime` 非空时仅保留该时间之后修改的文件（`.feishu_outbox/` 交付物除外），
    避免把 AI 仅作引用/归档说明的历史档案图片重复发回飞书。
    """
    if not text or max_items <= 0:
        return []

    wd_path = Path(workdir) if workdir else None
    inbox = get_inbox_dir(wd_path) if wd_path else None
    outbox = get_outbox_dir(wd_path) if wd_path else None
    excluded: set[Path] = set()
    excluded_hashes: set[str] = {
        h.strip().lower() for h in exclude_hashes if isinstance(h, str) and h.strip()
    }
    for p in exclude_paths:
        try:
            rp = Path(p).resolve()
            excluded.add(rp)
            if rp.is_file():
                digest = _sha256_file(rp)
                if digest:
                    excluded_hashes.add(digest)
        except OSError:
            pass

    # 收集所有匹配及其在文本中的起始位置，按原文顺序去重
    matches: list[tuple[int, str]] = []
    for regex in (_MD_LINK_RE, _BACKTICK_RE, _ABS_PATH_RE):
        for m in regex.finditer(text):
            matches.append((m.start(), m.group(1)))
    matches.sort(key=lambda pair: pair[0])

    results: list[OutgoingMedia] = []
    seen: set[Path] = set()
    for _, raw in matches:
        resolved = _resolve_candidate_path(raw, wd_path)
        if resolved is None or resolved in seen or resolved in excluded:
            continue
        if _is_under_dir(resolved, inbox):
            continue
        if (
            min_mtime is not None
            and not _is_under_dir(resolved, outbox)
        ):
            try:
                if resolved.stat().st_mtime < min_mtime:
                    LOGGER.debug("跳过本次任务开始前的历史媒体引用: %s", resolved)
                    seen.add(resolved)
                    continue
            except OSError:
                seen.add(resolved)
                continue
        if excluded_hashes:
            cand_digest = _sha256_file(resolved)
            if cand_digest and cand_digest in excluded_hashes:
                LOGGER.debug("跳过与入站附件内容相同的出站媒体: %s", resolved)
                seen.add(resolved)
                continue
        seen.add(resolved)
        kind = "image" if resolved.suffix.lower() in IMAGE_EXTS else "file"
        results.append(OutgoingMedia(kind=kind, path=resolved))
        if len(results) >= max_items:
            break
    return results


def upload_image(client: lark.Client, path: Path) -> str:
    """上传本机图片到飞书，返回 image_key。"""
    size = path.stat().st_size
    if size <= 0:
        raise ValueError(f"图片为空：{path.name}")
    if size > FEISHU_MAX_IMAGE_BYTES:
        raise ValueError(
            f"图片 {path.name} 过大（{size / (1024 * 1024):.1f} MB，飞书上限 10 MB）"
        )
    with path.open("rb") as fh:
        req = (
            lark.im.v1.CreateImageRequest.builder()
            .request_body(
                lark.im.v1.CreateImageRequestBody.builder()
                .image_type("message")
                .image(fh)
                .build()
            )
            .build()
        )
        resp = client.im.v1.image.create(req)
    if not resp.success():
        raise RuntimeError(f"上传图片失败 (code={resp.code}): {resp.msg}")
    image_key = getattr(getattr(resp, "data", None), "image_key", None)
    if not image_key:
        raise RuntimeError("上传图片成功但未返回 image_key")
    return str(image_key)


def send_image_by_key(
    client: lark.Client,
    chat_id: str,
    image_key: str,
    *,
    name: str = "",
) -> str:
    """使用已上传的 image_key 直接发送飞书图片消息（避免重复上传，用于卡片降级/云文档兜底）。"""
    content = json.dumps({"image_key": image_key}, ensure_ascii=False)
    req = (
        lark.im.v1.CreateMessageRequest.builder()
        .receive_id_type("chat_id")
        .request_body(
            lark.im.v1.CreateMessageRequestBody.builder()
            .receive_id(chat_id)
            .msg_type("image")
            .content(content)
            .build()
        )
        .build()
    )
    resp = client.im.v1.message.create(req)
    if not resp.success():
        raise RuntimeError(f"发送图片消息失败 (code={resp.code}): {resp.msg}")
    if name:
        LOGGER.info("已发送飞书图片: %s (image_key=%s)", name, image_key)
    else:
        LOGGER.info("已按 image_key 发送飞书图片: image_key=%s", image_key)
    return image_key


def send_image(client: lark.Client, chat_id: str, path: Path) -> str:
    """上传并发送飞书图片消息，返回 image_key。"""
    image_key = upload_image(client, path)
    return send_image_by_key(client, chat_id, image_key, name=path.name)


def upload_file(client: lark.Client, path: Path) -> str:
    """上传本机文件到飞书，返回 file_key。"""
    size = path.stat().st_size
    if size <= 0:
        raise ValueError(f"文件为空：{path.name}")
    if size > FEISHU_MAX_FILE_BYTES:
        raise ValueError(
            f"文件 {path.name} 过大（{size / (1024 * 1024):.1f} MB，飞书上限 30 MB）"
        )
    file_type = _FILE_TYPE_MAP.get(path.suffix.lower(), "stream")
    with path.open("rb") as fh:
        req = (
            lark.im.v1.CreateFileRequest.builder()
            .request_body(
                lark.im.v1.CreateFileRequestBody.builder()
                .file_type(file_type)
                .file_name(path.name)
                .file(fh)
                .build()
            )
            .build()
        )
        resp = client.im.v1.file.create(req)
    if not resp.success():
        raise RuntimeError(f"上传文件失败 (code={resp.code}): {resp.msg}")
    file_key = getattr(getattr(resp, "data", None), "file_key", None)
    if not file_key:
        raise RuntimeError("上传文件成功但未返回 file_key")
    return str(file_key)


def send_file(client: lark.Client, chat_id: str, path: Path) -> str:
    """上传并发送飞书文件消息，返回 file_key。"""
    file_key = upload_file(client, path)
    content = json.dumps({"file_key": file_key}, ensure_ascii=False)
    req = (
        lark.im.v1.CreateMessageRequest.builder()
        .receive_id_type("chat_id")
        .request_body(
            lark.im.v1.CreateMessageRequestBody.builder()
            .receive_id(chat_id)
            .msg_type("file")
            .content(content)
            .build()
        )
        .build()
    )
    resp = client.im.v1.message.create(req)
    if not resp.success():
        raise RuntimeError(f"发送文件消息失败 (code={resp.code}): {resp.msg}")
    LOGGER.info("已发送飞书文件: %s (file_key=%s)", path.name, file_key)
    return file_key


def cleanup_outbox_paths(
    paths: Iterable[Path],
    workdir: str | Path | None = None,
) -> None:
    """仅在确认投递完成后，清理位于 `.feishu_outbox/` 内的临时交付文件（用户正式文件绝不删除）。"""
    if not workdir:
        return
    outbox = get_outbox_dir(workdir)
    for path in paths:
        if _is_under_dir(path, outbox):
            try:
                path.unlink(missing_ok=True)
                LOGGER.info("已清理临时 outbox 文件: %s", path.name)
            except OSError:
                pass


def upload_outgoing_images_for_card(
    client: lark.Client,
    text: str,
    workdir: str | Path | None = None,
    *,
    exclude_paths: Iterable[Path] = (),
    exclude_hashes: Iterable[str] = (),
    min_mtime: float | None = None,
    max_items: int = DEFAULT_MAX_SEND_PER_REPLY,
    preextracted: list[OutgoingMedia] | None = None,
) -> tuple[list[dict], list[Path], list[str]]:
    """预上传 AI 回复中引用的本机图片用于内嵌进飞书卡片（不在预上传阶段删除 outbox 文件）。

    返回 (images, uploaded_paths, errors)：
    - images: [{"img_key": ..., "name": ..., "path": ...}, ...]
    - uploaded_paths: 已成功上传的图片路径（供后续投递确认后再清理 outbox，并避免重复发图）
    - errors: 上传失败提示列表
    """
    items = (
        preextracted
        if preextracted is not None
        else extract_outgoing_media(
            text,
            workdir,
            exclude_paths=exclude_paths,
            exclude_hashes=exclude_hashes,
            min_mtime=min_mtime,
            max_items=max_items,
        )
    )
    image_items = [it for it in items if it.kind == "image"]
    if not image_items:
        return [], [], []

    images: list[dict] = []
    uploaded_paths: list[Path] = []
    errors: list[str] = []
    for item in image_items:
        try:
            image_key = upload_image(client, item.path)
            images.append(
                {
                    "img_key": image_key,
                    "name": item.path.name,
                    "path": str(item.path),
                }
            )
            uploaded_paths.append(item.path)
        except Exception as exc:
            LOGGER.warning("卡片内嵌图片上传失败: path=%s err=%s", item.path, exc)
            errors.append(f"{item.path.name}：{exc}")
    return images, uploaded_paths, errors


def send_outgoing_media(
    client: lark.Client,
    chat_id: str,
    text: str,
    workdir: str | Path | None = None,
    *,
    exclude_paths: Iterable[Path] = (),
    exclude_hashes: Iterable[str] = (),
    min_mtime: float | None = None,
    max_items: int = DEFAULT_MAX_SEND_PER_REPLY,
    preextracted: list[OutgoingMedia] | None = None,
) -> tuple[list[Path], list[str]]:
    """自动识别并回传 AI 回复中的图片与文件，返回 (已发送路径列表, 失败提示列表)。

    若文件位于桥接专属临时目录 `.feishu_outbox/` 内，上传成功后会立即删除；
    其它路径（如用户的发票/病历/项目文件）绝不删除。
    """
    if preextracted is not None:
        excluded_resolved: set[Path] = set()
        for ep in exclude_paths:
            try:
                excluded_resolved.add(Path(ep).resolve())
            except OSError:
                pass
        items = [it for it in preextracted if it.path not in excluded_resolved][: max(0, max_items)]
    else:
        items = extract_outgoing_media(
            text,
            workdir,
            exclude_paths=exclude_paths,
            exclude_hashes=exclude_hashes,
            min_mtime=min_mtime,
            max_items=max_items,
        )
    if not items:
        return [], []

    outbox = get_outbox_dir(workdir) if workdir else None
    sent: list[Path] = []
    errors: list[str] = []
    for item in items:
        try:
            if item.kind == "image":
                send_image(client, chat_id, item.path)
            else:
                send_file(client, chat_id, item.path)
            sent.append(item.path)
            if _is_under_dir(item.path, outbox):
                try:
                    item.path.unlink(missing_ok=True)
                    LOGGER.info("已清理临时 outbox 文件: %s", item.path.name)
                except OSError:
                    pass
        except Exception as exc:
            LOGGER.warning("回传飞书附件失败: path=%s err=%s", item.path, exc)
            errors.append(f"{item.path.name}：{exc}")
    return sent, errors


def _prune_empty_dirs(root: Path, *, remove_root_if_empty: bool = True) -> None:
    """自底向上删除空子目录；若 root 彻底为空也一并移除，保持工作区整洁。"""
    if not root.is_dir():
        return
    for dirpath, _, _ in os.walk(root, topdown=False):
        p = Path(dirpath)
        if p == root and not remove_root_if_empty:
            continue
        try:
            if not any(p.iterdir()):
                p.rmdir()
        except OSError:
            pass


def _resolve_keep_set(keep_paths: Iterable[Path]) -> set[Path]:
    kept: set[Path] = set()
    for p in keep_paths:
        try:
            kept.add(Path(p).resolve())
        except OSError:
            pass
    return kept


def _cleanup_dir(
    target_dir: Path,
    *,
    max_age_hours: float = DEFAULT_RETENTION_HOURS,
    max_total_mb: float = DEFAULT_MAX_INBOX_MB,
    keep_paths: Iterable[Path] = (),
    now: Optional[float] = None,
) -> int:
    """按过期时间（TTL）+ 总容量上限（LRU）清扫目录，返回删除文件数。"""
    if not target_dir.is_dir():
        return 0
    now_ts = time.time() if now is None else now
    cutoff = now_ts - max(0.0, float(max_age_hours)) * 3600.0
    max_bytes = int(max(0.0, float(max_total_mb)) * 1024 * 1024)
    kept = _resolve_keep_set(keep_paths)
    removed = 0

    survivors: list[tuple[float, int, Path]] = []
    for dirpath, _, filenames in os.walk(target_dir):
        for name in filenames:
            fp = Path(dirpath) / name
            try:
                resolved = fp.resolve()
                st = fp.stat()
            except OSError:
                continue
            if resolved in kept:
                continue
            # 残留的 .tmp 文件超过 10 分钟直接删
            if name.endswith(".tmp") and st.st_mtime < now_ts - 600:
                try:
                    fp.unlink()
                    removed += 1
                except OSError:
                    pass
                continue
            if st.st_mtime < cutoff:
                try:
                    fp.unlink()
                    removed += 1
                except OSError:
                    pass
            else:
                survivors.append((st.st_mtime, st.st_size, fp))

    # 容量上限 LRU 淘汰（最老的先删；保护当前轮次的 keep_paths）
    total_bytes = sum(size for _, size, _ in survivors)
    if total_bytes > max_bytes:
        survivors.sort(key=lambda item: item[0])
        for _, size, fp in survivors:
            if total_bytes <= max_bytes:
                break
            try:
                fp.unlink()
                total_bytes -= size
                removed += 1
            except OSError:
                pass

    _prune_empty_dirs(target_dir, remove_root_if_empty=True)
    return removed


def cleanup_inbox(
    workdir: str | Path,
    *,
    max_age_hours: float = DEFAULT_RETENTION_HOURS,
    max_total_mb: float = DEFAULT_MAX_INBOX_MB,
    keep_paths: Iterable[Path] = (),
    now: Optional[float] = None,
) -> int:
    """清扫 `.feishu_inbox` 与 `.feishu_outbox` 中的过期或超配额临时资源。"""
    removed = 0
    for d in (get_inbox_dir(workdir), get_outbox_dir(workdir)):
        removed += _cleanup_dir(
            d,
            max_age_hours=max_age_hours,
            max_total_mb=max_total_mb,
            keep_paths=keep_paths,
            now=now,
        )
    if removed:
        LOGGER.info("已自动清理飞书临时媒体文件 %d 个 (workdir=%s)", removed, workdir)
    return removed


def clear_inbox(
    workdir: str | Path,
    *,
    keep_paths: Iterable[Path] = (),
) -> int:
    """立即清空 `.feishu_inbox` 与 `.feishu_outbox`（用于新会话/重置上下文时）。"""
    kept = _resolve_keep_set(keep_paths)
    removed = 0
    for d in (get_inbox_dir(workdir), get_outbox_dir(workdir)):
        if not d.is_dir():
            continue
        for dirpath, _, filenames in os.walk(d):
            for name in filenames:
                fp = Path(dirpath) / name
                try:
                    if fp.resolve() in kept:
                        continue
                    fp.unlink()
                    removed += 1
                except OSError:
                    pass
        _prune_empty_dirs(d, remove_root_if_empty=True)
    if removed:
        LOGGER.info("会话重置：已清空飞书临时媒体文件 %d 个 (workdir=%s)", removed, workdir)
    return removed


def remove_files(paths: Iterable[Path], workdir: str | Path | None = None) -> int:
    """删除指定临时文件列表（用于 media_retention_hours=0 的用完即删模式）。"""
    removed = 0
    for p in paths:
        try:
            if Path(p).is_file():
                Path(p).unlink()
                removed += 1
        except OSError:
            pass
    if workdir:
        _prune_empty_dirs(get_inbox_dir(workdir), remove_root_if_empty=True)
    return removed


def start_inbox_cleaner(
    workdir: str | Path,
    *,
    max_age_hours: float = DEFAULT_RETENTION_HOURS,
    max_total_mb: float = DEFAULT_MAX_INBOX_MB,
    interval_sec: float = DEFAULT_CLEANER_INTERVAL_SEC,
) -> threading.Thread:
    """启动后台守护线程，定期清扫过期/超配额的临时附件。"""
    def _loop() -> None:
        while True:
            time.sleep(max(60.0, float(interval_sec)))
            try:
                cleanup_inbox(
                    workdir,
                    max_age_hours=max_age_hours,
                    max_total_mb=max_total_mb,
                )
            except Exception:
                LOGGER.exception("定时清理飞书临时媒体失败")

    t = threading.Thread(target=_loop, name="feishu-media-cleaner", daemon=True)
    t.start()
    return t
