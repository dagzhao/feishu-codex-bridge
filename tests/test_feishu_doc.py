import pytest
from unittest.mock import MagicMock
from feishu_codex_bridge.feishu import (
    _extract_doc_title,
    _split_text_chunks,
    _md_to_docx_blocks,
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
