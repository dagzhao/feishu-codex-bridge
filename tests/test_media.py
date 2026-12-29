import io
import json
import os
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
    out_pdf.write_bytes(b"%PDF-1.4 generated")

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
