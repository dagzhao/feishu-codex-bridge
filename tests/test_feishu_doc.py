import pytest
from unittest.mock import MagicMock
from feishu_codex_bridge.feishu import (
    _extract_doc_title,
    _split_text_chunks,
    _md_to_docx_blocks,
    create_feishu_doc,
    send_card,
)


def test_extract_doc_title():
    text = "# 这是主标题\n正文内容"
    assert _extract_doc_title(text) == "这是主标题"

    text2 = "### 1. 核心建议\n详情"
    assert _extract_doc_title(text2) == "1. 核心建议"

    text3 = ""
    assert "默认标题" in _extract_doc_title(text3, default="默认标题")


def test_split_text_chunks():
    lines = [f"第 {i} 行内容说明\n" for i in range(100)]
    long_text = "".join(lines)
    chunks = _split_text_chunks(long_text, max_chars=300)
    assert len(chunks) > 1
    for c in chunks:
        assert len(c) <= 350  # reasonable boundary


def test_md_to_docx_blocks():
    md = """# 一级标题
## 二级标题
### 三级标题
- 无序列表
1. 有序列表
> 引用文字
```python
x = 1
```
---
正文段落
"""
    blocks = _md_to_docx_blocks(md)
    assert len(blocks) >= 8
    # 验证包含了不同类型的 block_type
    types = {b.block_type for b in blocks}
    assert 3 in types  # h1
    assert 4 in types  # h2
    assert 5 in types  # h3
    assert 12 in types  # bullet
    assert 13 in types  # ordered
    assert 14 in types  # code
    assert 15 in types  # quote
    assert 22 in types  # divider
    assert 2 in types   # text


def test_send_card_no_chunking_fallback(monkeypatch):
    """当超长且创建云文档失败时，默认单张完整卡片发送（绝不分页打扰）。"""
    import feishu_codex_bridge.feishu as feishu_mod

    def fail_create_doc(*args, **kwargs):
        raise RuntimeError("Permission denied: docx:document")

    monkeypatch.setattr(feishu_mod, "create_feishu_doc", fail_create_doc)

    sent_cards = []
    def fake_create_msg(req):
        resp = MagicMock()
        resp.success.return_value = True
        sent_cards.append(req)
        return resp

    mock_client = MagicMock()
    mock_client.im.v1.message.create.side_effect = fake_create_msg

    long_text = "# 大纲\n" + ("这是很长的一段详细说明文字内容。\n" * 80)
    send_card(mock_client, "oc_test", long_text, title="测试任务", config={"doc_threshold": 300})

    # 默认不再分页，只发 1 张完整卡片
    assert len(sent_cards) == 1


def test_send_card_auto_chunking_fallback(monkeypatch):
    """显式指定 chunk_on_fallback 时才分段发送。"""
    import feishu_codex_bridge.feishu as feishu_mod

    def fail_create_doc(*args, **kwargs):
        raise RuntimeError("Permission denied: docx:document")

    monkeypatch.setattr(feishu_mod, "create_feishu_doc", fail_create_doc)

    sent_cards = []
    def fake_create_msg(req):
        resp = MagicMock()
        resp.success.return_value = True
        sent_cards.append(req)
        return resp

    mock_client = MagicMock()
    mock_client.im.v1.message.create.side_effect = fake_create_msg

    long_text = "# 大纲\n" + ("这是很长的一段详细说明文字内容。\n" * 80)
    send_card(mock_client, "oc_test", long_text, title="测试任务", config={"doc_threshold": 300, "chunk_on_fallback": True})

    assert len(sent_cards) > 1


def _make_doc_mock_client(block_results):
    """构造可模拟 create_feishu_doc 流程的 mock client。"""
    mock_client = MagicMock()
    create_resp = MagicMock()
    create_resp.success.return_value = True
    create_resp.data.document.document_id = "doc_test_123"
    mock_client.docx.v1.document.create.return_value = create_resp

    responses = []
    for ok, code, msg in block_results:
        r = MagicMock()
        r.success.return_value = ok
        r.code = code
        r.msg = msg
        responses.append(r)
    mock_client.docx.v1.document_block_children.create.side_effect = responses
    return mock_client


def test_create_feishu_doc_retries_then_succeeds(monkeypatch):
    """写入 block 遇到网关超时时自动重试，成功后正常返回文档链接且不删文档。"""
    import feishu_codex_bridge.feishu as feishu_mod

    monkeypatch.setattr(feishu_mod.time, "sleep", lambda _: None)
    mock_client = _make_doc_mock_client([
        (False, 2200, "Gateway timeout"),
        (True, 0, "ok"),
    ])

    doc_id, doc_url = create_feishu_doc(mock_client, "测试标题", "# 标题\n正文内容")

    assert doc_id == "doc_test_123"
    assert doc_url == "https://feishu.cn/docx/doc_test_123"
    assert mock_client.docx.v1.document_block_children.create.call_count == 2
    mock_client.drive.v1.file.delete.assert_not_called()


def test_create_feishu_doc_raises_and_cleans_up_on_persistent_failure(monkeypatch):
    """重试全部失败后抛错并清理空白云文档，避免返回空文档链接。"""
    import feishu_codex_bridge.feishu as feishu_mod

    monkeypatch.setattr(feishu_mod.time, "sleep", lambda _: None)
    mock_client = _make_doc_mock_client([
        (False, 2200, "Gateway timeout"),
        (False, 2200, "Gateway timeout"),
        (False, 2200, "Gateway timeout"),
    ])

    with pytest.raises(RuntimeError, match="2200"):
        create_feishu_doc(mock_client, "测试标题", "# 标题\n正文内容")

    assert mock_client.docx.v1.document_block_children.create.call_count == 3
    mock_client.drive.v1.file.delete.assert_called_once()
    mock_client.drive.v1.permission_public.patch.assert_not_called()


def test_send_card_falls_back_when_doc_block_write_fails(monkeypatch):
    """正文写入持续失败时，send_card 必须回退发完整卡片，而不是发空白云文档链接。"""
    import json
    import feishu_codex_bridge.feishu as feishu_mod

    monkeypatch.setattr(feishu_mod.time, "sleep", lambda _: None)
    mock_client = _make_doc_mock_client([
        (False, 2200, "Gateway timeout"),
        (False, 2200, "Gateway timeout"),
        (False, 2200, "Gateway timeout"),
    ])
    sent_requests = []

    def fake_send_msg(req):
        sent_requests.append(req)
        resp = MagicMock()
        resp.success.return_value = True
        return resp

    mock_client.im.v1.message.create.side_effect = fake_send_msg

    long_text = "# 标题\n" + ("详细排查内容。\n" * 60)
    send_card(mock_client, "oc_test", long_text, title="测试", config={"doc_threshold": 200})

    assert len(sent_requests) == 1
    payload = sent_requests[0].request_body.content
    assert "打开飞书文档查看全文" not in payload
    assert "详细排查内容" in json.dumps(json.loads(payload), ensure_ascii=False)


def test_sanitize_card_markdown_rewrites_local_and_url_images_keeps_image_key():
    from feishu_codex_bridge.feishu import _sanitize_card_markdown

    src = (
        "本地图 ![架构图](/Users/foo/arch.png)，无alt ![](\"/tmp/a.jpg\")，"
        "外链 ![官网](https://example.com/logo.png)，"
        "合法飞书图 ![飞书图](img_v3_029abc)"
    )
    out = _sanitize_card_markdown(src)
    assert "![架构图](/Users/foo/arch.png)" not in out
    assert "🖼️ 架构图" in out
    assert "[官网](https://example.com/logo.png)" in out
    assert "![飞书图](img_v3_029abc)" in out


def test_send_card_falls_back_to_text_when_card_api_fails(monkeypatch):
    import feishu_codex_bridge.feishu as feishu_mod

    sent_text = []
    monkeypatch.setattr(feishu_mod, "send_text", lambda c, cid, txt: sent_text.append(txt))

    mock_client = MagicMock()
    fail_resp = MagicMock()
    fail_resp.success.return_value = False
    fail_resp.code = 230099
    fail_resp.msg = "Failed to create card content"
    mock_client.im.v1.message.create.return_value = fail_resp

    send_card(mock_client, "oc_1", "**加粗内容**", config={"auto_create_doc": False})
    assert sent_text == ["**加粗内容**"]


def test_send_doc_card_uses_in_client_applink_behaviors_without_session_actions():
    """不开启会话按钮时也使用 Card JSON 2.0 behaviors 分端 applink，不再使用旧 url 字段。"""
    import json
    from feishu_codex_bridge.feishu import send_doc_card

    sent_requests = []

    def fake_send_msg(req):
        sent_requests.append(req)
        resp = MagicMock()
        resp.success.return_value = True
        return resp

    mock_client = MagicMock()
    mock_client.im.v1.message.create.side_effect = fake_send_msg

    send_doc_card(
        mock_client,
        "oc_1",
        "https://feishu.cn/docx/doc_xyz",
        "🤖 执行结果",
        "摘要",
        show_session_actions=False,
    )

    assert len(sent_requests) == 1
    payload = json.loads(sent_requests[0].request_body.content)
    assert payload["schema"] == "2.0"
    btn_row = payload["body"]["elements"][-1]
    assert btn_row["tag"] == "column_set"
    assert len(btn_row["columns"]) == 1
    btn = btn_row["columns"][0]["elements"][0]
    assert "url" not in btn
    encoded = "https%3A%2F%2Ffeishu.cn%2Fdocx%2Fdoc_xyz"
    expected_pc = f"https://applink.feishu.cn/client/web_url/open?mode=appCenter&url={encoded}"
    expected_mobile = f"https://applink.feishu.cn/client/docs/open?url={encoded}"
    assert btn["behaviors"] == [
        {
            "type": "open_url",
            "default_url": expected_pc,
            "pc_url": expected_pc,
            "android_url": expected_mobile,
            "ios_url": expected_mobile,
        }
    ]
