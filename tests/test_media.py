import hashlib
import io
import json
import os
import shutil
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from lark_oapi.api.im.v1.model.p2_im_message_receive_v1 import P2ImMessageReceiveV1

from feishu_codex_bridge import bridge as bridge_mod
from feishu_codex_bridge import media as media_mod
from feishu_codex_bridge.backend import get_backend
from feishu_codex_bridge.media import (
    IncomingAttachment,
    build_prompt_with_attachments,
    cleanup_inbox,
    clear_inbox,
    download_attachment,
    extract_attachments,
    extract_outgoing_media,
    format_ack_preview,
    format_ack_summary,
    get_inbox_dir,
    get_outbox_dir,
    send_file,
    send_image,
    send_outgoing_media,
)


def test_format_ack_preview_short_text():
    assert format_ack_preview("帮我查一下路由器状态") == "帮我查一下路由器状态"


def test_format_ack_preview_truncates_long_text():
    preview = format_ack_preview("这是一条非常非常长的指令" * 10)
    assert len(preview) <= 20
    assert preview.endswith("…")


def test_format_ack_preview_collapses_whitespace():
    assert format_ack_preview("第一行\n第二行\t第三行") == "第一行 第二行 第三行"


def test_format_ack_summary_truncates_text_but_keeps_attachment_tags():
    downloaded = [
        media_mod.DownloadedAttachment(
            kind="image", key="img_test", path=Path("/tmp/a.png"), original_name=""
        )
    ]
    summary = format_ack_summary("这是一条非常非常长的指令" * 10, downloaded)
    assert summary.startswith("[图片 x1] ")
    assert len(summary) == len("[图片 x1] ") + 20
    assert summary.endswith("…")


def _make_event(
    message_type: str,
    content: dict,
    *,
    message_id: str = "om_media_001",
    open_id: str = "ou_test",
    chat_id: str = "oc_test",
) -> P2ImMessageReceiveV1:
    return P2ImMessageReceiveV1(
        {
            "event": {
                "sender": {"sender_id": {"open_id": open_id}},
                "message": {
                    "message_id": message_id,
                    "chat_id": chat_id,
                    "chat_type": "p2p",
                    "message_type": message_type,
                    "content": json.dumps(content, ensure_ascii=False),
                },
            }
        }
    )


def test_extract_attachments_image_and_file():
    img_ev = _make_event("image", {"image_key": "img_v3_001"})
    assert extract_attachments(img_ev) == [
        IncomingAttachment(kind="image", key="img_v3_001", name="")
    ]

    pdf_ev = _make_event("file", {"file_key": "file_v3_002", "file_name": "report.pdf"})
    assert extract_attachments(pdf_ev) == [
        IncomingAttachment(kind="file", key="file_v3_002", name="report.pdf")
    ]

    audio_ev = _make_event("audio", {"file_key": "file_audio"})
    assert extract_attachments(audio_ev) == []


def test_extract_attachments_post_dedupes_and_handles_locale():
    post_ev = _make_event(
        "post",
        {
            "title": "看图",
            "content": [
                [{"tag": "text", "text": "第一张"}, {"tag": "img", "image_key": "img_1"}],
                [{"tag": "img", "image_key": "img_1"}, {"tag": "img", "image_key": "img_2"}],
            ],
        },
    )
    assert extract_attachments(post_ev) == [
        IncomingAttachment(kind="image", key="img_1", name=""),
        IncomingAttachment(kind="image", key="img_2", name=""),
    ]

    locale_ev = _make_event(
        "post",
        {
            "zh_cn": {
                "title": "",
                "content": [[{"tag": "img", "image_key": "img_zh"}]],
            }
        },
    )
    assert extract_attachments(locale_ev) == [
        IncomingAttachment(kind="image", key="img_zh", name="")
    ]


def test_download_attachment_sniffs_png_and_sanitizes_name(tmp_path):
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"fake_png_payload"
    client = MagicMock()
    resp = MagicMock()
    resp.success.return_value = True
    resp.file = io.BytesIO(png_bytes)
    resp.file_name = ""
    client.im.v1.message_resource.get.return_value = resp

    inbox = tmp_path / ".feishu_inbox"
    att = IncomingAttachment(kind="image", key="img_v3_abcdef123456", name="")
    dl = download_attachment(client, "om_12345678", att, inbox)

    assert dl.path.is_file()
    assert dl.path.suffix == ".png"
    assert dl.path.read_bytes() == png_bytes
    assert dl.sha256 == hashlib.sha256(png_bytes).hexdigest()

    # 恶意路径穿越文件名会被净化
    resp2 = MagicMock()
    resp2.success.return_value = True
    resp2.file = io.BytesIO(b"%PDF-1.4 content")
    resp2.file_name = "../../etc/evil report.pdf"
    client.im.v1.message_resource.get.return_value = resp2

    att2 = IncomingAttachment(kind="file", key="file_v3_xyz", name="../../etc/evil report.pdf")
    dl2 = download_attachment(client, "om_12345678", att2, inbox, index=2)
    assert dl2.path.parent == inbox
    assert ".." not in dl2.path.name
    assert dl2.path.suffix == ".pdf"


def test_download_attachment_enforces_size_limit(tmp_path):
    client = MagicMock()
    resp = MagicMock()
    resp.success.return_value = True
    resp.file = io.BytesIO(b"x" * (2 * 1024 * 1024))  # 2 MB
    resp.file_name = "big.pdf"
    client.im.v1.message_resource.get.return_value = resp

    inbox = tmp_path / ".feishu_inbox"
    att = IncomingAttachment(kind="file", key="file_big", name="big.pdf")
    with pytest.raises(ValueError, match="超过限制"):
        download_attachment(client, "om_big", att, inbox, max_download_mb=1.0)
    assert not inbox.exists()


def test_extract_outgoing_media_filters_inbox_code_and_dedupes(tmp_path):
    workdir = tmp_path / "ws"
    workdir.mkdir()
    inbox = get_inbox_dir(workdir)
    inbox.mkdir()

    inbox_img = inbox / "uploaded.png"
    inbox_img.write_bytes(b"\x89PNG\r\n\x1a\n1")

    gen_img = workdir / "chart.png"
    gen_img.write_bytes(b"\x89PNG\r\n\x1a\n2")

    spaced_pdf = tmp_path / "my invoice.pdf"
    spaced_pdf.write_bytes(b"%PDF-1.4")

    code_file = workdir / "script.py"
    code_file.write_text("print(1)\n", encoding="utf-8")

    reply = (
        f"参考了你发来的图片 [uploaded.png](file://{inbox_img})，"
        f"以及代码 [script.py](file://{code_file}) 和网页 https://example.com/a.png。\n"
        f"生成结果见 ![图表]({gen_img})，重复引用 `chart.png`。\n"
        f"发票已导出：[my invoice.pdf](file://{tmp_path}/my%20invoice.pdf#page=1)\n"
        f"不存在的文件：[ghost.pdf](file://{tmp_path}/ghost.pdf)"
    )

    items = extract_outgoing_media(reply, workdir=workdir)
    assert [(m.kind, m.path) for m in items] == [
        ("image", gen_img.resolve()),
        ("file", spaced_pdf.resolve()),
    ]


def test_send_image_and_file_upload_and_dispatch(tmp_path):
    img = tmp_path / "pic.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\ndata")
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4 data")

    client = MagicMock()
    img_resp = MagicMock()
    img_resp.success.return_value = True
    img_resp.data.image_key = "img_k_1"
    client.im.v1.image.create.return_value = img_resp

    file_resp = MagicMock()
    file_resp.success.return_value = True
    file_resp.data.file_key = "file_k_1"
    client.im.v1.file.create.return_value = file_resp

    msg_resp = MagicMock()
    msg_resp.success.return_value = True
    client.im.v1.message.create.return_value = msg_resp

    assert send_image(client, "oc_1", img) == "img_k_1"
    assert send_file(client, "oc_1", pdf) == "file_k_1"

    assert client.im.v1.message.create.call_count == 2
    sent_bodies = [
        call.args[0].request_body for call in client.im.v1.message.create.call_args_list
    ]
    assert sent_bodies[0].msg_type == "image"
    assert json.loads(sent_bodies[0].content) == {"image_key": "img_k_1"}
    assert sent_bodies[1].msg_type == "file"
    assert json.loads(sent_bodies[1].content) == {"file_key": "file_k_1"}

    # 检查上传文件类型映射
    upload_req = client.im.v1.file.create.call_args.args[0]
    assert upload_req.request_body.file_type == "pdf"
    assert upload_req.request_body.file_name == "doc.pdf"


def test_send_outgoing_media_cleans_only_outbox_never_user_files(tmp_path):
    workdir = tmp_path / "ws"
    outbox = get_outbox_dir(workdir)
    outbox.mkdir(parents=True)

    temp_img = outbox / "temp.png"
    temp_img.write_bytes(b"\x89PNG\r\n\x1a\n1")
    invoice_pdf = tmp_path / "invoice_202612.pdf"
    invoice_pdf.write_bytes(b"%PDF-1.4")

    client = MagicMock()
    img_resp = MagicMock(success=MagicMock(return_value=True))
    img_resp.data.image_key = "img_k"
    client.im.v1.image.create.return_value = img_resp

    file_resp = MagicMock(success=MagicMock(return_value=True))
    file_resp.data.file_key = "file_k"
    client.im.v1.file.create.return_value = file_resp

    client.im.v1.message.create.return_value = MagicMock(success=MagicMock(return_value=True))

    text = f"![tmp]({temp_img})\n[invoice](file://{invoice_pdf})"
    sent, errors = send_outgoing_media(client, "oc_1", text, workdir=workdir)

    assert errors == []
    assert len(sent) == 2
    assert not temp_img.exists()      # outbox 临时文件已删
    assert invoice_pdf.exists()       # 用户正式文件绝不被删


def test_cleanup_inbox_ttl_and_size_quota(tmp_path):
    workdir = tmp_path / "ws"
    inbox = get_inbox_dir(workdir)
    inbox.mkdir(parents=True)

    now = 1_700_000_000.0
    old_file = inbox / "old.png"
    old_file.write_bytes(b"a" * 1024)
    os.utime(old_file, (now - 25 * 3600, now - 25 * 3600))

    stale_tmp = inbox / ".partial.tmp"
    stale_tmp.write_bytes(b"tmp")
    os.utime(stale_tmp, (now - 1000, now - 1000))

    mid_file = inbox / "mid.pdf"
    mid_file.write_bytes(b"b" * 700_000)
    os.utime(mid_file, (now - 3600, now - 3600))

    new_file = inbox / "new.pdf"
    new_file.write_bytes(b"c" * 700_000)
    os.utime(new_file, (now - 60, now - 60))

    # TTL 24h 删掉 old_file + stale_tmp；1MB 配额 LRU 删掉较老的 mid_file，保留 new_file
    removed = cleanup_inbox(workdir, max_age_hours=24.0, max_total_mb=1.0, now=now)
    assert removed == 3
    assert not old_file.exists()
    assert not stale_tmp.exists()
    assert not mid_file.exists()
    assert new_file.exists()

    # 全部过期后连空目录一并清掉
    removed2 = cleanup_inbox(workdir, max_age_hours=0.0, max_total_mb=1.0, now=now + 10)
    assert removed2 == 1
    assert not inbox.exists()


def test_clear_inbox_respects_keep_paths_and_runs_on_new_session(tmp_path):
    workdir = tmp_path / "ws"
    inbox = get_inbox_dir(workdir)
    inbox.mkdir(parents=True)

    f1 = inbox / "a.png"
    f2 = inbox / "b.pdf"
    f1.write_bytes(b"1")
    f2.write_bytes(b"2")

    removed = clear_inbox(workdir, keep_paths=[f2])
    assert removed == 1
    assert not f1.exists()
    assert f2.exists()

    backend = get_backend({"backend": "claude"})
    reply = bridge_mod.handle_commands("新会话", backend, workdir=str(workdir))
    assert "全新上下文" in reply
    assert not inbox.exists()


def test_handle_message_end_to_end_image_in_and_pdf_out(tmp_path, monkeypatch):
    workdir = tmp_path / "ws"
    workdir.mkdir()
    out_pdf = workdir / "summary.pdf"

    client = MagicMock()
    dl_resp = MagicMock(success=MagicMock(return_value=True))
    dl_resp.file = io.BytesIO(b"\x89PNG\r\n\x1a\nhello")
    dl_resp.file_name = ""
    client.im.v1.message_resource.get.return_value = dl_resp

    upload_file_resp = MagicMock(success=MagicMock(return_value=True))
    upload_file_resp.data.file_key = "fk_out_pdf"
    client.im.v1.file.create.return_value = upload_file_resp

    client.im.v1.message.create.return_value = MagicMock(success=MagicMock(return_value=True))

    captured = {}

    def fake_run_task(backend, config, prompt, **kwargs):
        captured["prompt"] = prompt
        # 模拟 AI 在本次任务中新生成 PDF
        out_pdf.write_bytes(b"%PDF-1.4 generated")
        # 模拟 AI 回复里同时提到用户上传的图（不应回传）和新生成的 PDF（应该回传）
        inbox_files = list(get_inbox_dir(workdir).glob("*.png"))
        assert len(inbox_files) == 1
        return f"已读取 {inbox_files[0]}，并生成了 [summary.pdf](file://{out_pdf})"

    monkeypatch.setattr(bridge_mod, "run_task", fake_run_task)
    sent_texts = []
    monkeypatch.setattr(
        bridge_mod, "send_text", lambda c, cid, txt: sent_texts.append(txt)
    )
    monkeypatch.setattr(bridge_mod, "send_card", lambda *a, **k: None)

    ev = _make_event("image", {"image_key": "img_v3_in"})
    cfg = {
        "backend": "agy",
        "workdir": str(workdir),
        "allowed_open_ids": ["ou_test"],
        "media_retention_hours": 0,  # 用完即删模式
    }
    bridge_mod.handle_message(ev, cfg, client)

    # AI 收到的 prompt 包含本地图片路径，且进度卡片包含简洁摘要（不发多余纯文本刷屏）
    assert ".feishu_inbox" in captured["prompt"]
    assert client.cardkit.v1.card.create.called or client.im.v1.message.reply.called or client.im.v1.message.create.called
    # 只上传了生成的 PDF，未把入站图片回传
    client.im.v1.image.create.assert_not_called()
    client.im.v1.file.create.assert_called_once()
    # media_retention_hours=0：任务结束后入站图片立即清理
    assert not get_inbox_dir(workdir).exists()


def test_unauthorized_user_cannot_trigger_attachment_download(tmp_path, monkeypatch):
    client = MagicMock()
    sent = []
    monkeypatch.setattr(bridge_mod, "send_text", lambda c, cid, txt: sent.append(txt))

    ev = _make_event("image", {"image_key": "img_unauth"}, open_id="ou_hacker")
    cfg = {
        "backend": "agy",
        "workdir": str(tmp_path),
        "allowed_open_ids": ["ou_owner"],
    }
    bridge_mod.handle_message(ev, cfg, client)

    client.im.v1.message_resource.get.assert_not_called()
    assert any("没有权限" in s for s in sent)


def test_extract_attachments_from_post_with_files_array():
    """飞书图文混发文件时 msg_type='post' 携带顶层 files 数组，应完整提取并忽略文件夹。"""
    ev = _make_event(
        "post",
        {
            "title": "",
            "content": [[{"tag": "text", "text": "这是修改意见。"}]],
            "files": [
                {"file_key": "file_v3_abc", "file_name": "new 6.txt", "is_folder": False},
                {"file_key": "file_v3_dir", "file_name": "folder", "is_folder": True},
            ],
        },
    )
    items = extract_attachments(ev)
    assert len(items) == 1
    assert items[0].kind == "file"
    assert items[0].key == "file_v3_abc"
    assert items[0].name == "new 6.txt"


def test_extract_outgoing_media_excludes_copied_and_moved_attachments_by_hash(tmp_path):
    """复制或移动改名归档的入站附件副本，内容哈希与原附件一致时不应被当作新交付物回传。"""
    workdir = tmp_path / "ws"
    inbox = get_inbox_dir(workdir)
    inbox.mkdir(parents=True)
    archive = tmp_path / "zhaomingyi"
    archive.mkdir()

    orig_img_bytes = b"\xff\xd8\xff\xe0petct-image-page-1"
    orig_img = inbox / "1798693379_msg_1_abc.jpg"
    orig_img.write_bytes(orig_img_bytes)

    # 模拟 cp 复制并重命名到工作区外归档目录
    archived_img = archive / "2026年12月31日PETCT报告_1.jpg"
    shutil.copy2(orig_img, archived_img)

    # 模拟 AI 新生成/修改后的图片（内容哈希不同，应正常回传）
    edited_img = archive / "标注后报告_1.jpg"
    edited_img.write_bytes(orig_img_bytes + b"-annotated")

    # 1) 仅传 exclude_paths 时，会自动计算原文件哈希并排除归档副本
    reply = (
        f"病历归档已完成：[2026年12月31日PETCT报告_1.jpg](file://{archived_img})\n"
        f"已生成标注图：[标注后报告_1.jpg](file://{edited_img})"
    )
    items = extract_outgoing_media(reply, workdir=workdir, exclude_paths=[orig_img])
    assert [(m.kind, m.path) for m in items] == [("image", edited_img.resolve())]

    # 2) 原 inbox 文件已被删除（如 mv 归档或 retention_hours=0 提前清理），凭 exclude_hashes 仍能排除
    orig_pdf_bytes = b"%PDF-1.4 incoming-report"
    archived_pdf = archive / "已归档检查单.pdf"
    archived_pdf.write_bytes(orig_pdf_bytes)
    new_pdf = workdir / "分析摘要.pdf"
    new_pdf.write_bytes(b"%PDF-1.4 newly-generated-summary")
    orig_img.unlink()

    reply2 = (
        f"- [2026年12月31日PETCT报告_1.jpg](file://{archived_img})\n"
        f"- [已归档检查单.pdf](file://{archived_pdf})\n"
        f"- [分析摘要.pdf](file://{new_pdf})"
    )
    hashes = [
        hashlib.sha256(orig_img_bytes).hexdigest(),
        hashlib.sha256(orig_pdf_bytes).hexdigest(),
    ]
    # max_items=1 时，被跳过的归档副本不应占用回传配额
    items2 = extract_outgoing_media(
        reply2,
        workdir=workdir,
        exclude_paths=[orig_img],
        exclude_hashes=hashes,
        max_items=1,
    )
    assert [(m.kind, m.path) for m in items2] == [("file", new_pdf.resolve())]


def test_handle_message_end_to_end_archived_image_copies_not_resent(tmp_path, monkeypatch):
    """端到端回归：用户发图被 AI 复制改名归档并在回复带 file:// 链接，即使 inbox 已清也不补发原图。"""
    workdir = tmp_path / "ws"
    workdir.mkdir()
    archive_dir = tmp_path / "zhaomingyi"
    archive_dir.mkdir()
    new_pdf = workdir / "诊疗摘要.pdf"

    img1_bytes = b"\xff\xd8\xff\xe0petct-1"
    img2_bytes = b"\xff\xd8\xff\xe0petct-2"

    client = MagicMock()
    resp1 = MagicMock(success=MagicMock(return_value=True))
    resp1.file = io.BytesIO(img1_bytes)
    resp1.file_name = ""
    resp2 = MagicMock(success=MagicMock(return_value=True))
    resp2.file = io.BytesIO(img2_bytes)
    resp2.file_name = ""
    client.im.v1.message_resource.get.side_effect = [resp1, resp2]

    upload_file_resp = MagicMock(success=MagicMock(return_value=True))
    upload_file_resp.data.file_key = "fk_new_summary"
    client.im.v1.file.create.return_value = upload_file_resp
    client.im.v1.message.create.return_value = MagicMock(success=MagicMock(return_value=True))

    def fake_run_task(backend, config, prompt, **kwargs):
        inbox_files = sorted(get_inbox_dir(workdir).glob("*.jpg"))
        assert len(inbox_files) == 2
        new_pdf.write_bytes(b"%PDF-1.4 new-summary")
        archived = []
        for idx, src in enumerate(inbox_files, 1):
            dst = archive_dir / f"2026年12月31日PETCT报告_{idx}.jpg"
            shutil.copy2(src, dst)
            archived.append(dst)
        return (
            "四、病历归档已完成：\n"
            f"- [PETCT_1.jpg](file://{archived[0]})\n"
            f"- `{archived[1]}`\n"
            f"同时生成了汇总：[诊疗摘要.pdf](file://{new_pdf})"
        )

    monkeypatch.setattr(bridge_mod, "run_task", fake_run_task)
    monkeypatch.setattr(bridge_mod, "send_text", lambda *a, **k: None)
    monkeypatch.setattr(bridge_mod, "send_card", lambda *a, **k: None)

    ev = _make_event(
        "post",
        {
            "title": "",
            "content": [
                [{"tag": "img", "image_key": "img_pet_1"}, {"tag": "img", "image_key": "img_pet_2"}]
            ],
        },
    )
    cfg = {
        "backend": "agy",
        "workdir": str(workdir),
        "allowed_open_ids": ["ou_test"],
        "media_retention_hours": 0,  # 扫描出站媒体前即删除 inbox 原文件
    }
    bridge_mod.handle_message(ev, cfg, client)

    # 归档副本与原图 SHA-256 一致，绝不预上传或补发图片；新生成的 PDF 正常上传回传
    client.im.v1.image.create.assert_not_called()
    client.im.v1.file.create.assert_called_once()
    assert not get_inbox_dir(workdir).exists()


def test_extract_outgoing_media_min_mtime_skips_old_refs_but_keeps_outbox(tmp_path):
    """历史档案图片/PDF 仅被引用时不再作为出站媒体回传；outbox 明确交付物不受 mtime 限制。"""
    workdir = tmp_path / "ws"
    outbox = get_outbox_dir(workdir)
    outbox.mkdir(parents=True)
    archive = tmp_path / "zhaomingyi"
    archive.mkdir()

    old_img = archive / "2026年9月15日ct.jpeg"
    old_img.write_bytes(b"\xff\xd8\xff\xe0old-ct")
    old_pdf = archive / "PETCT对比解读与随访建议-20261231.pdf"
    old_pdf.write_bytes(b"%PDF-1.4 old-pdf")
    old_outbox_img = outbox / "plot.png"
    old_outbox_img.write_bytes(b"\x89PNG\r\n\x1a\noutbox")
    old_ts = time.time() - 3600
    for p in (old_img, old_pdf, old_outbox_img):
        os.utime(p, (old_ts, old_ts))

    cutoff = time.time() - 60
    reply = (
        f"参考 [2026年9月15日ct.jpeg](file://{old_img}) 和 "
        f"[PETCT对比解读与随访建议-20261231.pdf](file://{old_pdf})，"
        f"图见 ![plot]({old_outbox_img})"
    )
    items = extract_outgoing_media(reply, workdir=workdir, min_mtime=cutoff)
    assert [(m.kind, m.path) for m in items] == [("image", old_outbox_img.resolve())]


def test_handle_message_latest_session_reference_only_old_images_not_resent(
    tmp_path, monkeypatch
):
    """回归：本轮无附件，AGY 回复仅引用历史归档截图与旧 CT 时，不应再次发回图片，只回传新生成交付物。"""
    workdir = tmp_path / "ws"
    workdir.mkdir()
    archive = tmp_path / "zhaomingyi"
    archive.mkdir()
    old_images = [
        archive / "2026年12月31日PETCT报告_1.jpg",
        archive / "2026年12月31日PETCT报告_2.jpg",
        archive / "2026年12月31日PETCT报告_3.jpg",
        archive / "2026年9月15日ct.jpeg",
    ]
    old_ts = time.time() - 3600
    for p in old_images:
        p.write_bytes(b"\xff\xd8\xff\xe0" + p.name.encode("utf-8"))
        os.utime(p, (old_ts, old_ts))
    new_pdf = archive / "综合解读-20261231.pdf"

    client = MagicMock()
    image_resp = MagicMock(success=MagicMock(return_value=True))
    image_resp.data.image_key = "img_should_not_send"
    client.im.v1.image.create.return_value = image_resp
    upload_file_resp = MagicMock(success=MagicMock(return_value=True))
    upload_file_resp.data.file_key = "fk_summary"
    client.im.v1.file.create.return_value = upload_file_resp
    client.im.v1.message.create.return_value = MagicMock(success=MagicMock(return_value=True))

    def fake_run_task(backend, config, prompt, **kwargs):
        new_pdf.write_bytes(b"%PDF-1.4 fresh-summary")
        links = "、".join(f"[{p.name}](file://{p})" for p in old_images)
        return f"结合历史截图 {links} 综合分析。\n已生成：[综合解读.pdf](file://{new_pdf})"

    monkeypatch.setattr(bridge_mod, "run_task", fake_run_task)
    monkeypatch.setattr(bridge_mod, "send_text", lambda *a, **k: None)
    monkeypatch.setattr(bridge_mod, "send_card", lambda *a, **k: None)

    ev = _make_event("text", {"text": "你再综合petct看一下 baba的情况"})
    cfg = {
        "backend": "agy",
        "workdir": str(workdir),
        "allowed_open_ids": ["ou_test"],
    }
    bridge_mod.handle_message(ev, cfg, client)

    client.im.v1.image.create.assert_not_called()
    client.im.v1.file.create.assert_called_once()


def test_handle_message_explicit_send_request_allows_old_archive_image(tmp_path, monkeypatch):
    """用户明确要求「发我」时，仍允许回传此前归档的历史图片。"""
    workdir = tmp_path / "ws"
    workdir.mkdir()
    archive = tmp_path / "zhaomingyi"
    archive.mkdir()
    old_img = archive / "2026年12月31日PETCT报告_1.jpg"
    old_img.write_bytes(b"\xff\xd8\xff\xe0petct")
    old_ts = time.time() - 3600
    os.utime(old_img, (old_ts, old_ts))

    client = MagicMock()
    image_resp = MagicMock(success=MagicMock(return_value=True))
    image_resp.data.image_key = "img_old_petct"
    client.im.v1.image.create.return_value = image_resp
    client.im.v1.message.create.return_value = MagicMock(success=MagicMock(return_value=True))

    monkeypatch.setattr(
        bridge_mod,
        "run_task",
        lambda *a, **k: f"已找到：[PETCT报告_1.jpg](file://{old_img})",
    )
    monkeypatch.setattr(bridge_mod, "send_text", lambda *a, **k: None)
    monkeypatch.setattr(bridge_mod, "send_card", lambda *a, **k: None)

    ev = _make_event("text", {"text": "把今年12月31日PETCT报告第1张发我"})
    cfg = {
        "backend": "agy",
        "workdir": str(workdir),
        "allowed_open_ids": ["ou_test"],
    }
    bridge_mod.handle_message(ev, cfg, client)

    client.im.v1.image.create.assert_called_once()


def test_handle_message_explicit_send_with_incoming_image_still_skips_archived_copy(
    tmp_path, monkeypatch
):
    """带图发消息且附言含「发给我」时，仍须跳过本轮入站原图的归档副本，仅回传交付文件。"""
    workdir = tmp_path / "ws"
    workdir.mkdir()
    archive = tmp_path / "zhaomingyi"
    archive.mkdir()
    old_pdf = archive / "历史报告.pdf"
    old_pdf.write_bytes(b"%PDF-1.4 old-report")
    old_ts = time.time() - 3600
    os.utime(old_pdf, (old_ts, old_ts))

    client = MagicMock()
    dl_resp = MagicMock(success=MagicMock(return_value=True))
    dl_resp.file = io.BytesIO(b"\xff\xd8\xff\xe0incoming-petct")
    dl_resp.file_name = ""
    client.im.v1.message_resource.get.return_value = dl_resp

    upload_file_resp = MagicMock(success=MagicMock(return_value=True))
    upload_file_resp.data.file_key = "fk_old_report"
    client.im.v1.file.create.return_value = upload_file_resp
    client.im.v1.message.create.return_value = MagicMock(success=MagicMock(return_value=True))

    def fake_run_task(backend, config, prompt, **kwargs):
        inbox_files = list(get_inbox_dir(workdir).glob("*.jpg"))
        assert len(inbox_files) == 1
        archived = archive / "2026年12月31日PETCT报告_1.jpg"
        shutil.copy2(inbox_files[0], archived)
        return (
            f"已归档：[PETCT报告_1.jpg](file://{archived})\n"
            f"你要的历史报告：[历史报告.pdf](file://{old_pdf})"
        )

    monkeypatch.setattr(bridge_mod, "run_task", fake_run_task)
    monkeypatch.setattr(bridge_mod, "send_text", lambda *a, **k: None)
    monkeypatch.setattr(bridge_mod, "send_card", lambda *a, **k: None)

    ev = _make_event(
        "post",
        {
            "title": "",
            "content": [
                [
                    {"tag": "text", "text": "帮我归档这张图，并把历史报告发给我"},
                    {"tag": "img", "image_key": "img_in_1"},
                ]
            ],
        },
    )
    cfg = {
        "backend": "agy",
        "workdir": str(workdir),
        "allowed_open_ids": ["ou_test"],
        "media_retention_hours": 0,
    }
    bridge_mod.handle_message(ev, cfg, client)

    client.im.v1.image.create.assert_not_called()
    client.im.v1.file.create.assert_called_once()


def test_handle_message_export_request_does_not_resend_referenced_old_images(
    tmp_path, monkeypatch
):
    """请求「导出」新报告时，不应放行回复中仅作参考引用的历史旧图，只回传新导出文件。"""
    workdir = tmp_path / "ws"
    workdir.mkdir()
    archive = tmp_path / "zhaomingyi"
    archive.mkdir()
    old_img = archive / "2026年9月15日ct.jpeg"
    old_img.write_bytes(b"\xff\xd8\xff\xe0old-ct")
    old_ts = time.time() - 3600
    os.utime(old_img, (old_ts, old_ts))
    exported_pdf = archive / "随访建议-20261231.pdf"

    client = MagicMock()
    upload_file_resp = MagicMock(success=MagicMock(return_value=True))
    upload_file_resp.data.file_key = "fk_exported"
    client.im.v1.file.create.return_value = upload_file_resp
    client.im.v1.message.create.return_value = MagicMock(success=MagicMock(return_value=True))

    def fake_run_task(backend, config, prompt, **kwargs):
        exported_pdf.write_bytes(b"%PDF-1.4 exported-advice")
        return (
            f"参考历史影像 [2026年9月15日ct.jpeg](file://{old_img})，"
            f"已导出：[随访建议.pdf](file://{exported_pdf})"
        )

    monkeypatch.setattr(bridge_mod, "run_task", fake_run_task)
    monkeypatch.setattr(bridge_mod, "send_text", lambda *a, **k: None)
    monkeypatch.setattr(bridge_mod, "send_card", lambda *a, **k: None)

    ev = _make_event("text", {"text": "结合历史 CT 帮我导出最新随访建议 PDF"})
    cfg = {
        "backend": "agy",
        "workdir": str(workdir),
        "allowed_open_ids": ["ou_test"],
    }
    bridge_mod.handle_message(ev, cfg, client)

    client.im.v1.image.create.assert_not_called()
    client.im.v1.file.create.assert_called_once()
