"""Card JSON 2.0、CardKit 流式、双端兼容、Docx 官方转换与长任务全生命周期单元测试。"""

import json
import stat
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from lark_oapi.api.im.v1.model.p2_im_message_receive_v1 import P2ImMessageReceiveV1
from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTrigger

from feishu_codex_bridge import agy, bridge as bridge_mod, claude as claude_mod, feishu as feishu_mod
from feishu_codex_bridge.feishu import (
    _card_fits_limits,
    _count_card_elements,
    _extract_card_title,
    _extract_doc_title,
    _md_to_card_elements,
    _md_to_docx_blocks,
    _normalize_file_links,
    _split_md_blocks,
    _split_md_table_row,
    _split_text_chunks,
    _strip_readonly_table_merge_info,
    build_doc_card,
    build_image_elements,
    build_result_card,
    build_safe_doc_summary,
    create_feishu_doc,
    send_card,
)
from feishu_codex_bridge.streaming import TaskStreamSession, adaptive_flush_interval


# ---------------------------------------------------------------------------
# 1. Card JSON 2.0 视觉与双端兼容
# ---------------------------------------------------------------------------


def test_native_table_with_freeze_first_column_and_code_fence_protection():
    md = (
        "排查概览：\n\n"
        "| 节点 | 延迟 | 状态 |\n"
        "| --- | --- | --- |\n"
        "| HKG | 32ms | 正常 |\n"
        "| NRT | 48ms | 正常 |\n\n"
        "```bash\n"
        "cat log.txt | grep ERROR | wc -l\n"
        "| not | a | table |\n"
        "```\n"
    )
    elements = _md_to_card_elements(md)
    tables = [e for e in elements if e["tag"] == "table"]
    assert len(tables) == 1
    tbl = tables[0]
    assert tbl["freeze_first_column"] is True
    assert tbl["header_style"]["background_style"] == "grey"
    assert [c["display_name"] for c in tbl["columns"]] == ["节点", "延迟", "状态"]
    assert tbl["rows"][0] == {"c0": "HKG", "c1": "32ms", "c2": "正常"}

    # 代码块里的 | 保持原样在 markdown 里，没有被拆成第二个表格
    md_blocks = [e["content"] for e in elements if e["tag"] == "markdown"]
    assert any("cat log.txt | grep ERROR | wc -l" in c for c in md_blocks)


def test_max_5_native_tables_limit_degrades_excess_to_markdown():
    one_table = "| A | B |\n| --- | --- |\n| 1 | 2 |\n\n"
    elements = _md_to_card_elements(one_table * 7)
    tables = [e for e in elements if e["tag"] == "table"]
    mds = [e for e in elements if e["tag"] == "markdown"]
    assert len(tables) == 5
    assert len(mds) == 2


def test_long_code_block_collapses_into_collapsible_panel():
    code_body = "\n".join(f"x_{i} = {i}" for i in range(40))
    md = f"说明如下：\n\n```python\n{code_body}\n```\n"
    elements = _md_to_card_elements(md, collapse_code_lines=35)
    panels = [e for e in elements if e["tag"] == "collapsible_panel"]
    assert len(panels) == 1
    assert panels[0]["expanded"] is False
    assert "python" in panels[0]["header"]["title"]["content"]
    assert "40 行" in panels[0]["header"]["title"]["content"]


def test_normalize_file_links_converts_outside_code_only():
    src = (
        "已修改 [feishu.py](file:///Users/a/feishu.py#L10-L20) 与 [README.md](file:///Users/a/README.md)。\n"
        "```markdown\n"
        "[keep](file:///Users/a/keep.py)\n"
        "```\n"
    )
    out = _normalize_file_links(src)
    assert "`feishu.py:10-20`" in out
    assert "`README.md`" in out
    assert "[keep](file:///Users/a/keep.py)" in out


def test_extract_card_title_deduplicates_heading_and_clamps_mobile_length():
    text = "# 这是一个非常非常长需要为手机端窄屏自动截断的超级大标题名称\n\n正文第一段"
    title, body = _extract_card_title(text, "🤖 Antigravity 执行结果")
    assert title.startswith("🤖 ")
    assert len(title) <= 25
    assert "正文第一段" == body.strip()


def test_build_result_card_semantic_colors_tags_and_embedded_images():
    # 单图 img 与 2/3/4/5 图 img_combination（验证官方枚举 double/triple/bisect/trisect）
    single = build_image_elements([{"img_key": "img_v3_1", "name": "a.png"}])
    assert single[0]["tag"] == "img"
    assert single[0]["scale_type"] == "fit_horizontal"

    double = build_image_elements([{"img_key": f"img_v3_{i}", "name": f"{i}.png"} for i in range(2)])
    assert double[0]["combination_mode"] == "double"

    triple = build_image_elements([{"img_key": f"img_v3_{i}", "name": f"{i}.png"} for i in range(3)])
    assert triple[0]["tag"] == "img_combination"
    assert triple[0]["combination_mode"] == "triple"

    quad = build_image_elements([{"img_key": f"img_v3_{i}", "name": f"{i}.png"} for i in range(4)])
    assert quad[0]["combination_mode"] == "bisect"

    five = build_image_elements([{"img_key": f"img_v3_{i}", "name": f"{i}.png"} for i in range(5)])
    assert five[0]["combination_mode"] == "trisect"

    # 普通文本卡片默认 width_mode="default" 防桌面端过宽；含表格/代码块自动切 "fill"
    err_card = build_result_card("❌ 执行失败", status="error", duration_sec=12.4, backend_label="Antigravity")
    assert err_card["schema"] == "2.0"
    assert err_card["config"]["width_mode"] == "default"
    assert err_card["header"]["template"] == "red"
    assert err_card["header"]["text_tag_list"][0]["text"]["content"] == "12s"

    wide_card = build_result_card("| A | B |\n|---|---|\n| 1 | 2 |", status="success")
    assert wide_card["config"]["width_mode"] == "fill"

    code_card = build_result_card("```python\nprint(1)\n```", status="success")
    assert code_card["config"]["width_mode"] == "fill"


def test_inplace_image_embedding_avoids_placeholder_and_duplicate_bottom_img():
    md = "看这张图：![架构图](/tmp/arch.png)\n另外生成了 `/tmp/chart.png`"
    elements = _md_to_card_elements(
        md,
        images=[
            {"img_key": "img_v3_arch", "name": "arch.png", "path": "/tmp/arch.png"},
            {"img_key": "img_v3_chart", "name": "chart.png", "path": "/tmp/chart.png"},
        ],
    )
    md_elem = next(e for e in elements if e["tag"] == "markdown")
    assert "![架构图](img_v3_arch)" in md_elem["content"]
    assert "🖼️" not in md_elem["content"]
    # 已原位嵌入的 arch.png 不重复出现在底部；未原位嵌入的 chart.png 留在底部
    img_elems = [e for e in elements if e["tag"] == "img"]
    assert len(img_elems) == 1
    assert img_elems[0]["img_key"] == "img_v3_chart"


def test_table_cells_preserve_inline_code_and_escaped_pipes():
    row = _split_md_table_row(r"| 命令 | `cat a \| b` | foo \| bar |")
    assert row == ["命令", r"`cat a \| b`", "foo | bar"]

    md = "| 表达式 | 含义 |\n| --- | --- |\n| `a | b` | 按位或 |\n| x \\| y | 转义竖线 |\n"
    elements = _md_to_card_elements(md)
    tbl = next(e for e in elements if e["tag"] == "table")
    assert len(tbl["columns"]) == 2
    assert tbl["rows"][0] == {"c0": "`a | b`", "c1": "按位或"}
    assert tbl["rows"][1] == {"c0": "x | y", "c1": "转义竖线"}


def test_ultra_long_single_line_no_infinite_recursion():
    """超过 28KB 的超长单行不会在 send_card 与 send_chunked_cards 之间无限递归。"""
    sent = []

    def fake_create(req):
        sent.append(req)
        resp = MagicMock()
        resp.success.return_value = True
        resp.data.message_id = f"om_{len(sent)}"
        return resp

    client = MagicMock()
    client.im.v1.message.create.side_effect = fake_create

    huge_single_line = "汉" * 15000  # 45KB UTF-8，无换行
    send_card(
        client,
        "oc_1",
        huge_single_line,
        config={"auto_create_doc": False, "card_session_actions": True},
    )
    assert len(sent) > 1
    assert len(sent) < 30


def test_pure_code_and_pure_table_doc_summary_are_well_formed():
    pure_code = "```python\n" + "\n".join(f"x = {i}" for i in range(100)) + "\n```"
    s_code = build_safe_doc_summary(pure_code)
    assert "```" not in s_code
    assert "1 段代码" in s_code

    pure_table = "| 列1 | 列2 |\n|---|---|\n" + "\n".join(f"| a{i} | b{i} |" for i in range(50))
    s_tbl = build_safe_doc_summary(pure_table)
    assert "| a" not in s_tbl
    assert "1 个数据表格" in s_tbl


def test_extract_doc_title_strips_markdown_and_doc_card_clamps_title():
    assert _extract_doc_title("**总结**\n详情") == "总结"
    assert _extract_doc_title("# **架构方案设计**\n详情") == "架构方案设计"
    card = build_doc_card(
        "https://feishu.cn/docx/doc_1",
        "🤖 一个非常非常长的飞书文档标题用于测试手机端窄屏截断",
        "摘要",
    )
    assert len(card["header"]["title"]["content"]) <= 22


def test_card_fits_limits_counts_nested_elements_recursively():
    nested_card = {
        "schema": "2.0",
        "body": {
            "elements": [
                {
                    "tag": "column_set",
                    "columns": [
                        {
                            "tag": "column",
                            "elements": [{"tag": "markdown", "content": "x"} for _ in range(200)],
                        }
                    ],
                }
            ]
        },
    }
    assert _count_card_elements(nested_card["body"]["elements"]) > 200
    assert _card_fits_limits(nested_card) is False


def test_progress_card_step_row_limit_stays_under_feishu_component_cap():
    """进度卡插满最大步骤行并展开停止确认时，递归组件总数仍须低于飞书 200 上限。"""
    from feishu_codex_bridge.feishu import MAX_CARD_ELEMENTS, _count_card_elements
    from feishu_codex_bridge.streaming import (
        MAX_DISPLAYED_STEP_ROWS,
        build_step_row_element,
    )

    client = _make_cardkit_client(cardkit_ok=True)
    sess = TaskStreamSession(
        client,
        "oc_1",
        backend_label="Antigravity",
        task_id="t_cap_rows",
        prompt_preview="cap",
        config={"streaming_enabled": True},
    )
    sess._completed_rows = [
        build_step_row_element(i + 1, "cmd", 0.1)
        for i in range(MAX_DISPLAYED_STEP_ROWS)
    ]
    sess._confirming_stop = True
    card = sess._build_progress_card(streaming_mode=True)
    assert _count_card_elements(card) <= MAX_CARD_ELEMENTS


def test_long_task_failure_compact_card_uses_error_icon_not_checkmark():
    client = _make_cardkit_client(cardkit_ok=True)
    sess = TaskStreamSession(
        client,
        "oc_1",
        backend_label="Antigravity",
        task_id="t_err",
        prompt_preview="测试失败",
        config={"streaming_enabled": True, "long_task_notify_sec": 60},
        reply_to_message_id="om_u",
    )
    sess.start()
    sess.started_at = time.monotonic() - 90.0
    sess.finish("❌ 编译失败", title="🤖 Antigravity 执行结果", status="error")

    # 检查收口后的进度卡内容用的是 ❌ 而不是 ✅
    upd_call = client.cardkit.v1.card.update.call_args[0][0]
    card_data = json.loads(upd_call.request_body.card.data)
    compact_md = card_data["body"]["elements"][0]["content"]
    assert compact_md.startswith("❌")
    assert "✅" not in compact_md


def test_preuploaded_outbox_image_not_lost_on_doc_fallback_and_cleaned_after_delivery(
    tmp_path, monkeypatch
):
    """长文走云文档路径（图片无法内嵌卡片）时，预上传的 outbox 图片必须通过 image_key 补发，且仅在投递后清理。"""
    ws = tmp_path / "ws"
    outbox = ws / ".feishu_outbox"
    outbox.mkdir(parents=True)
    img_path = outbox / "plot.png"
    img_path.write_bytes(b"\x89PNG\r\n\x1a\nfakeimg")

    client = _make_cardkit_client(cardkit_ok=False)
    img_resp = MagicMock()
    img_resp.success.return_value = True
    img_resp.data.image_key = "img_v3_plot"
    client.im.v1.image.create.return_value = img_resp

    # 模拟超过 doc_threshold 触发云文档卡片
    doc_resp = MagicMock()
    doc_resp.success.return_value = True
    doc_resp.data.document.document_id = "doc_big"
    client.docx.v1.document.create.return_value = doc_resp
    client.docx.v1.document.convert.return_value = MagicMock(success=lambda: False)
    client.docx.v1.document_block_children.create.return_value = MagicMock(success=lambda: True)

    sent_img_keys = []
    monkeypatch.setattr(
        bridge_mod,
        "send_image_by_key",
        lambda c, cid, key: (assert_exists(img_path) or sent_img_keys.append(key) or key),
    )

    def assert_exists(p):
        # 补发时 outbox 文件尚未被提前误删
        assert p.exists()
        return None

    long_reply = ("详细分析正文内容。\n" * 60) + f"\n![图表]({img_path})"
    monkeypatch.setattr(bridge_mod, "run_task", lambda *a, **k: long_reply)
    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", tmp_path / ".feishu_sessions.json")
    monkeypatch.setattr(bridge_mod, "_STATE_FILE", tmp_path / ".bridge_state.json")

    ev = P2ImMessageReceiveV1(
        {
            "event": {
                "sender": {"sender_id": {"open_id": "ou_test"}},
                "message": {
                    "message_id": "om_img_doc",
                    "chat_id": "oc_1",
                    "chat_type": "p2p",
                    "message_type": "text",
                    "content": json.dumps({"text": "出个长报告带图"}),
                },
            }
        }
    )
    cfg = {
        "backend": "agy",
        "workdir": str(ws),
        "allowed_open_ids": ["ou_test"],
        "doc_threshold": 200,
        "embed_images_in_card": True,
        "media_auto_send": True,
    }
    bridge_mod.handle_message(ev, cfg, client)

    assert sent_img_keys == ["img_v3_plot"]
    # 投递完成后，.feishu_outbox/ 临时图片已被安全清理
    assert not img_path.exists()


def test_build_safe_doc_summary_never_splits_markdown_tokens():
    text = (
        "# 架构方案\n\n"
        "核心结论是 **升级到 Card JSON 2.0 并引入流式打字机**，兼顾手机与电脑。\n\n"
        "## 一、视觉升级\n详细说明。\n"
        "## 二、长任务保障\n详细说明。\n"
    )
    summary = build_safe_doc_summary(text, max_chars=26)
    assert summary.count("**") % 2 == 0
    assert "文档目录" in summary
    assert "一、视觉升级" in summary


def test_split_text_chunks_keeps_code_fences_balanced():
    code = "```python\n" + "\n".join(f"print({i})" for i in range(40)) + "\n```"
    chunks = _split_text_chunks(code, max_chars=120)
    assert len(chunks) > 1
    for c in chunks:
        assert c.count("```") % 2 == 0


# ---------------------------------------------------------------------------
# 2. Docx 官方 Markdown 转换 + merge_info 剥离 + 本地富文本降级
# ---------------------------------------------------------------------------


def test_create_feishu_doc_uses_official_convert_and_strips_merge_info():
    mock_client = MagicMock()
    create_resp = MagicMock()
    create_resp.success.return_value = True
    create_resp.data.document.document_id = "doc_conv_1"
    mock_client.docx.v1.document.create.return_value = create_resp

    table_prop = SimpleNamespace(row_size=2, column_size=2, merge_info=[{"row_span": 1}])
    table_block = SimpleNamespace(
        block_id="blk_tbl",
        children=["blk_cell_1"],
        table=SimpleNamespace(property=table_prop),
    )
    cell_block = SimpleNamespace(block_id="blk_cell_1", children=[])

    conv_resp = MagicMock()
    conv_resp.success.return_value = True
    conv_resp.data = SimpleNamespace(
        first_level_block_ids=["blk_tbl"],
        blocks=[table_block, cell_block],
    )
    mock_client.docx.v1.document.convert.return_value = conv_resp

    desc_resp = MagicMock()
    desc_resp.success.return_value = True
    mock_client.docx.v1.document_block_descendant.create.return_value = desc_resp

    doc_id, doc_url = create_feishu_doc(mock_client, "测试文档", "| A | B |\n|---|---|\n| 1 | 2 |")
    assert doc_id == "doc_conv_1"
    assert doc_url == "https://feishu.cn/docx/doc_conv_1"
    # 官方避坑：只读 merge_info 必须已被清除
    assert table_prop.merge_info is None
    mock_client.docx.v1.document_block_descendant.create.assert_called_once()
    mock_client.docx.v1.document_block_children.create.assert_not_called()


def test_local_docx_blocks_preserve_inline_styles_and_code_language():
    md = "包含 **加粗**、*斜体*、`行内代码` 和 [官网](https://example.com)\n\n```python\nprint(1)\n```"
    blocks = _md_to_docx_blocks(md)
    text_block = blocks[0]
    elems = text_block.text.elements
    assert any(
        getattr(getattr(e.text_run, "text_element_style", None), "bold", False)
        for e in elems
    )
    assert any(
        getattr(getattr(e.text_run, "text_element_style", None), "inline_code", False)
        for e in elems
    )
    code_block = blocks[1]
    assert code_block.block_type == 14
    assert code_block.code.style.language == 49  # Python


# ---------------------------------------------------------------------------
# 3. CardKit 纯事件驱动双元素流式 + patch 降级 + 60s 长任务分流
# ---------------------------------------------------------------------------


def _make_cardkit_client(*, cardkit_ok: bool = True):
    client = MagicMock()
    if cardkit_ok:
        ck_resp = MagicMock()
        ck_resp.success.return_value = True
        ck_resp.data.card_id = "card_live_1"
        client.cardkit.v1.card.create.return_value = ck_resp
    else:
        ck_resp = MagicMock()
        ck_resp.success.return_value = False
        ck_resp.code = 99991672
        ck_resp.msg = "no cardkit:card:write"
        client.cardkit.v1.card.create.return_value = ck_resp

    client.cardkit.v1.card_element.content.return_value = MagicMock(success=lambda: True)
    client.cardkit.v1.card_element.create.return_value = MagicMock(success=lambda: True)
    client.cardkit.v1.card_element.update.return_value = MagicMock(success=lambda: True)
    client.cardkit.v1.card.settings.return_value = MagicMock(success=lambda: True)
    client.cardkit.v1.card.update.return_value = MagicMock(success=lambda: True)

    msg_resp = MagicMock()
    msg_resp.success.return_value = True
    msg_resp.data.message_id = "om_card_1"
    client.im.v1.message.reply.return_value = msg_resp
    client.im.v1.message.create.return_value = msg_resp
    client.im.v1.message.patch.return_value = MagicMock(success=lambda: True)
    return client


def test_stream_session_cardkit_short_task_in_place_finalize():
    client = _make_cardkit_client(cardkit_ok=True)
    sess = TaskStreamSession(
        client,
        "oc_1",
        backend_label="Antigravity",
        task_id="t1",
        prompt_preview="测试一下",
        config={"streaming_enabled": True, "long_task_notify_sec": 60, "card_session_actions": True},
        reply_to_message_id="om_user_1",
    )
    sess.start()
    assert sess._mode == "cardkit"
    assert sess.card_id == "card_live_1"

    sess.handle_event({"type": "tool_start", "tool": "read_file", "detail": "feishu.py"})
    sess.handle_event({"type": "tool_done", "tool": "read_file", "duration": 0.4})
    sess.handle_event({"type": "text_delta", "delta": "处理完成！"})

    msg_id = sess.finish("处理完成！", title="🤖 Antigravity 执行结果", status="success")
    assert msg_id == "om_card_1"
    # 短任务原位关闭 streaming_mode 并更新同一张卡片，不再新发第二条结果消息
    client.cardkit.v1.card.settings.assert_called()
    client.cardkit.v1.card.update.assert_called()
    assert client.im.v1.message.reply.call_count == 1  # 只有启动时发的一次


def test_stream_session_auto_degrades_to_patch_when_cardkit_denied():
    client = _make_cardkit_client(cardkit_ok=False)
    sess = TaskStreamSession(
        client,
        "oc_1",
        backend_label="Antigravity",
        task_id="t2",
        prompt_preview="测试降级",
        config={"streaming_enabled": True, "long_task_notify_sec": 60, "card_session_actions": True},
        reply_to_message_id="om_user_2",
    )
    sess.start()
    assert sess._mode == "patch"
    sess.finish("最终回复", title="🤖 Antigravity 执行结果", status="success")
    client.im.v1.message.patch.assert_called()


def test_stream_session_long_task_splits_into_new_reply_card():
    client = _make_cardkit_client(cardkit_ok=True)
    sess = TaskStreamSession(
        client,
        "oc_1",
        backend_label="Antigravity",
        task_id="t3",
        prompt_preview="编译固件",
        config={"streaming_enabled": True, "long_task_notify_sec": 60, "card_session_actions": True},
        reply_to_message_id="om_user_3",
    )
    sess.start()
    # 模拟已运行 75 秒（超过 60s 阈值）
    sess.started_at = time.monotonic() - 75.0
    sess.finish("# 编译成功\n固件已输出。", title="🤖 Antigravity 执行结果", status="success")

    # 原进度卡收口为紧凑摘要 + 新发引用回复卡触发推送（共 2 次 reply）
    assert client.im.v1.message.reply.call_count == 2
    client.cardkit.v1.card.settings.assert_called()


def test_adaptive_flush_interval_tiers():
    assert adaptive_flush_interval(5.0) == 0.6
    assert adaptive_flush_interval(60.0) == 1.5
    assert adaptive_flush_interval(300.0) == 3.0


def test_stream_session_event_driven_no_idle_updates_and_dual_element_append():
    """纯事件驱动：无新事件时零 API 更新；已完成步骤严格 Append-Only（steps_md 前缀永远不变，不从头重刷）。"""
    client = _make_cardkit_client(cardkit_ok=True)
    sess = TaskStreamSession(
        client,
        "oc_1",
        backend_label="Antigravity",
        task_id="t_ev",
        prompt_preview="深度思考测试",
        config={"streaming_enabled": True, "long_task_notify_sec": 60},
        reply_to_message_id="om_u",
    )
    sess.start()
    time.sleep(0.1)
    assert client.cardkit.v1.card_element.content.call_count == 0
    assert client.cardkit.v1.card.update.call_count == 0

    # 工具 1 开始 -> 只更新 active_step_md（且剥离冗余 cd ... && 前缀）
    sess._last_flush_at = 0.0
    sess.handle_event({
        "type": "tool_start",
        "call_id": "c1",
        "tool": "bash",
        "detail": "cd /Users/zhaojingtao/Documents/feishu-bridge && pytest -q",
    })
    assert sess.wait_for_flush(timeout=2.0)
    req_active = client.cardkit.v1.card_element.content.call_args_list[-1][0][0]
    assert req_active.element_id == "active_step_md"
    assert "pytest -q" in req_active.request_body.content
    assert "cd /Users" not in req_active.request_body.content

    # 工具 1 完成 -> 通过 card_element.create(insert_before="active_step_md") 增量插入左置定宽耗时+原生单行省略步骤行
    sess._last_flush_at = 0.0
    sess.handle_event({"type": "tool_done", "call_id": "c1", "duration": 0.8})
    assert sess.wait_for_flush(timeout=2.0)
    sess._last_flush_at = 0.0
    sess.handle_event({"type": "tool_start", "call_id": "c2", "tool": "read_file", "detail": "config.agy.example.json"})
    assert sess.wait_for_flush(timeout=2.0)
    sess._last_flush_at = 0.0
    sess.handle_event({"type": "tool_done", "call_id": "c2", "duration": 0.2})
    assert sess.wait_for_flush(timeout=2.0)

    insert_calls = client.cardkit.v1.card_element.create.call_args_list
    assert len(insert_calls) == 2
    row1 = json.loads(insert_calls[0][0][0].request_body.elements)[0]
    row2 = json.loads(insert_calls[1][0][0].request_body.elements)[0]
    assert insert_calls[0][0][0].request_body.type == "insert_before"
    assert insert_calls[0][0][0].request_body.target_element_id == "active_step_md"
    assert row1["tag"] == "column_set"
    # 左列：定宽 66px + 原生 done_outlined 绿勾 + 灰色 12px 耗时
    assert row1["columns"][0]["width"] == "66px"
    left1 = row1["columns"][0]["elements"][0]
    assert left1["tag"] == "div"
    assert left1["icon"]["token"] == "done_outlined"
    assert left1["icon"]["color"] == "green"
    assert left1["text"]["content"] == "0.8s"
    assert left1["text"]["text_size"] == "notation"
    # 右列：weighted 全宽 + div.text.lines=1 原生单行自适应省略（长文件名完整保留，不提前硬截断）
    assert row1["columns"][1]["width"] == "weighted"
    right1 = row1["columns"][1]["elements"][0]
    assert right1["tag"] == "div"
    assert right1["text"]["lines"] == 1
    assert right1["text"]["content"] == "pytest -q"
    assert row2["columns"][0]["elements"][0]["text"]["content"] == "0.2s"
    assert row2["columns"][1]["elements"][0]["text"]["content"] == "读取文件 · config.agy.example.json"

    # 正文增量只向 stream_md 做严格前缀追加（Append-Only）
    sess._last_flush_at = 0.0
    sess.handle_event({"type": "text_delta", "delta": "第一句。"})
    assert sess.wait_for_flush(timeout=2.0)
    sess._last_flush_at = 0.0
    sess.handle_event({"type": "text_delta", "delta": "第二句。"})
    assert sess.wait_for_flush(timeout=2.0)

    stream_reqs = [
        call[0][0]
        for call in client.cardkit.v1.card_element.content.call_args_list
        if call[0][0].element_id == "stream_md"
    ]
    assert [r.request_body.content for r in stream_reqs] == ["第一句。", "第一句。第二句。"]
    assert client.cardkit.v1.card.update.call_count == 0
    sess.finish("第一句。第二句。", title="🤖 Antigravity 执行结果", status="success")


# ---------------------------------------------------------------------------
# 4. agy / claude stream-json 解析与 cancel_event 即时中止
# ---------------------------------------------------------------------------


def test_agy_stream_json_events_and_early_session_callback(tmp_path):
    script = tmp_path / "fake-agy"
    script.write_text(
        """#!/bin/sh
echo '{"event":"init","conversation_id":"11111111-1111-4111-8111-111111111111"}'
echo '{"event":"step_update","step_update":{"step_type":"tool","state":"ACTIVE","tool_name":"run_command","tool_info":{"parameters":{"CommandLine":"pytest"}}}}'
echo '{"event":"step_update","step_update":{"step_type":"tool","state":"DONE","tool_name":"run_command","duration_seconds":0.5}}'
echo '{"event":"step_update","step_update":{"step_type":"agent_response","state":"ACTIVE","text_delta":"全部通过"}}'
echo '{"event":"result","result":{"conversation_id":"11111111-1111-4111-8111-111111111111","status":"SUCCESS","response":"全部通过","duration_seconds":1.2}}'
""",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)

    events = []
    cids = []
    out = agy.run_agy(
        "跑测试",
        str(script),
        str(tmp_path),
        30,
        on_event=events.append,
        on_session_id=cids.append,
    )
    assert out == "全部通过"
    assert cids == ["11111111-1111-4111-8111-111111111111"]
    etypes = [e["type"] for e in events]
    assert etypes == ["init", "tool_start", "tool_done", "text_delta", "result"]


def test_agy_cancel_event_stops_immediately_and_preserves_partial(tmp_path):
    script = tmp_path / "slow-agy"
    script.write_text(
        """#!/bin/sh
echo '{"event":"step_update","step_update":{"step_type":"agent_response","state":"ACTIVE","text_delta":"已写一半的内容"}}'
sleep 30
""",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)

    cancel = threading.Event()
    got_delta = threading.Event()

    def on_ev(ev):
        if ev.get("type") == "text_delta":
            got_delta.set()
            cancel.set()

    t0 = time.monotonic()
    out = agy.run_agy("慢任务", str(script), str(tmp_path), 30, on_event=on_ev, cancel_event=cancel)
    assert time.monotonic() - t0 < 5.0
    assert out.startswith("⏹")
    assert "已写一半的内容" in out


def test_claude_stream_json_and_cancel(tmp_path):
    script = tmp_path / "fake-claude-stream"
    script.write_text(
        """#!/bin/sh
echo '{"type":"stream_event","event":{"type":"content_block_delta","delta":{"type":"text_delta","text":"半截"}}}'
echo '{"type":"result","result":"完整回复","is_error":false}'
""",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)

    events = []
    res = claude_mod.run_claude(
        "测试", str(script), str(tmp_path), 30, on_event=events.append
    )
    assert res == "完整回复"
    assert any(e["type"] == "text_delta" and e["delta"] == "半截" for e in events)


# ---------------------------------------------------------------------------
# 5. 免锁 /stop /status、按需转云文档回调、重启僵尸卡自愈
# ---------------------------------------------------------------------------


def test_stop_status_commands_and_save_doc_callback(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge_mod, "_STATE_FILE", tmp_path / ".bridge_state.json")
    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", tmp_path / ".feishu_sessions.json")

    cancel_ev = threading.Event()
    bridge_mod._active_task = {
        "task_id": "t_active",
        "preview": "构建固件",
        "started_at": time.monotonic() - 12.0,
        "cancel_event": cancel_ev,
        "stream_session": SimpleNamespace(current_action="执行命令：`make`", steps=[{"done": False}]),
    }
    try:
        from feishu_codex_bridge.backend import get_backend

        backend = get_backend({"backend": "agy"})
        status_txt = bridge_mod.handle_commands("/status", backend)
        assert "构建固件" in status_txt
        assert "make" in status_txt

        stop_txt = bridge_mod.handle_commands("/stop", backend)
        assert "停止" in stop_txt
        assert cancel_ev.is_set()
    finally:
        bridge_mod._active_task = None

    # 测试卡片「转存云文档」回调
    doc_key = bridge_mod._cache_doc_payload("方案标题", "# 方案标题\n正文内容", "ou_owner")
    done = threading.Event()
    created_docs = []

    monkeypatch.setattr(
        bridge_mod,
        "create_feishu_doc",
        lambda c, title, text, open_id="": (created_docs.append((title, open_id)) or ("doc_1", "https://feishu.cn/docx/doc_1")),
    )
    monkeypatch.setattr(
        bridge_mod,
        "send_doc_card",
        lambda *a, **k: done.set(),
    )

    ev = P2CardActionTrigger(
        {
            "schema": "2.0",
            "header": {"event_id": "ev_save_doc", "event_type": "card.action.trigger"},
            "event": {
                "operator": {"open_id": "ou_owner"},
                "token": "tok",
                "action": {"tag": "button", "value": {"cmd": "/save_doc", "doc_key": doc_key}},
                "context": {"open_chat_id": "oc_1", "open_message_id": "om_1"},
            },
        }
    )
    resp = bridge_mod.handle_card_action(ev, {"backend": "agy", "allowed_open_ids": ["ou_owner"]}, MagicMock())
    assert resp.toast.type == "info"
    assert done.wait(timeout=2.0)
    assert created_docs == [("方案标题", "ou_owner")]


def test_recover_orphaned_card_on_startup(tmp_path, monkeypatch):
    state_file = tmp_path / ".bridge_state.json"
    monkeypatch.setattr(bridge_mod, "_STATE_FILE", state_file)
    bridge_mod._save_active_card_state("oc_1", "om_orphan", "card_orphan", "帮我排查路由", open_id="ou_1")

    client = _make_cardkit_client(cardkit_ok=True)
    bridge_mod._recover_orphaned_card(client)

    client.cardkit.v1.card.settings.assert_called_once()
    client.cardkit.v1.card.update.assert_called_once()
    # 恢复后 active_card 已清除，避免下次启动重复提示
    assert "active_card" not in json.loads(state_file.read_text(encoding="utf-8"))


def test_terminate_process_group_graceful_sigterm_and_sigkill_escalation(tmp_path):
    """两段式停止：响应 SIGTERM 时优雅触发清理退出；忽略 SIGTERM 时宽限期满升级 SIGKILL。"""
    import subprocess
    from feishu_codex_bridge.proc import terminate_process_group

    # 1) 响应 SIGTERM：应触发 trap 写标记文件并优雅返回 True
    flag = tmp_path / "cleaned.flag"
    graceful_sh = tmp_path / "graceful.sh"
    graceful_sh.write_text(
        f"""#!/bin/sh
sleep 30 &
child=$!
trap 'kill "$child" 2>/dev/null; echo ok > "{flag}"; exit 0' TERM
echo ready
wait "$child"
""",
        encoding="utf-8",
    )
    graceful_sh.chmod(graceful_sh.stat().st_mode | stat.S_IEXEC)
    p1 = subprocess.Popen(
        [str(graceful_sh)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    assert p1.stdout.readline().strip() == "ready"
    t0 = time.monotonic()
    was_graceful = terminate_process_group(p1, grace_sec=1.5)
    assert time.monotonic() - t0 < 2.0
    assert flag.exists()
    assert p1.poll() is not None
    # 注：若 sleep 子进程被同组 SIGTERM 一并带走则 was_graceful 为 True
    assert was_graceful is True

    # 2) 忽略 SIGTERM：宽限期满后自动升级 SIGKILL，返回 False 且立刻终止
    stubborn_sh = tmp_path / "stubborn.sh"
    stubborn_sh.write_text(
        """#!/bin/sh
trap '' TERM
echo ready
sleep 30
""",
        encoding="utf-8",
    )
    stubborn_sh.chmod(stubborn_sh.stat().st_mode | stat.S_IEXEC)
    p2 = subprocess.Popen(
        [str(stubborn_sh)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    assert p2.stdout.readline().strip() == "ready"
    t1 = time.monotonic()
    was_graceful_2 = terminate_process_group(p2, grace_sec=0.2)
    assert was_graceful_2 is False
    assert time.monotonic() - t1 < 2.0
    assert p2.poll() is not None


def test_split_text_chunks_closing_fence_at_boundary_and_long_code_line():
    """1) 结束围栏恰好落在分块边界时必须闭合当前块；2) 代码块内超长单行拆分后每块围栏都平衡。"""
    # 结束围栏刚好超过 max_chars=40
    md_boundary = "```python\n" + "a = 1234567890\n" * 2 + "```\n后文说明\n"
    chunks = _split_text_chunks(md_boundary, max_chars=40)
    assert len(chunks) >= 2
    for c in chunks:
        assert c.count("```") % 2 == 0
    assert not any(c.strip() == "```" for c in chunks)

    # 代码块内含超长单行
    long_code = "```python\n" + ("x" * 260) + "\n```"
    chunks2 = _split_text_chunks(long_code, max_chars=100)
    assert len(chunks2) >= 3
    for c in chunks2:
        assert c.count("```") % 2 == 0
        assert c.startswith("```python")


def test_remote_url_same_basename_not_inlined_with_local_image():
    """远程 URL 与本地图片同名时，绝不能把远程 URL 误替换成本地图片的 img_key。"""
    md = "远程图：![官网图](https://example.com/chart.png)\n本地图：![本地图](/tmp/chart.png)"
    elements = _md_to_card_elements(
        md,
        images=[{"img_key": "img_v3_local", "name": "chart.png", "path": "/tmp/chart.png"}],
    )
    md_content = next(e["content"] for e in elements if e["tag"] == "markdown")
    assert "[官网图](https://example.com/chart.png)" in md_content
    assert "![本地图](img_v3_local)" in md_content
    assert md_content.count("img_v3_local") == 1


def test_table_image_cell_sanitized_and_local_image_rendered_below_table():
    """表格单元格内的图片不原位塞入 lark_md（转为安全标签），本地图片保留在底部 img 组件正常展示。"""
    md = "| 名称 | 预览 |\n| --- | --- |\n| 架构 | ![架构图](/tmp/arch.png) |\n| 远程 | ![官网](https://example.com/logo.png) |\n"
    elements = _md_to_card_elements(
        md,
        images=[{"img_key": "img_v3_arch", "name": "arch.png", "path": "/tmp/arch.png"}],
    )
    tbl = next(e for e in elements if e["tag"] == "table")
    assert tbl["rows"][0]["c1"] == "🖼️ 架构图"
    assert tbl["rows"][1]["c1"] == "[官网](https://example.com/logo.png)"
    # 本地图没被吞掉，留在表格下方真实展示
    imgs = [e for e in elements if e["tag"] == "img"]
    assert len(imgs) == 1
    assert imgs[0]["img_key"] == "img_v3_arch"


def test_double_backtick_code_span_inside_table_cell():
    """双反引号代码跨度（如 `` `a | b` ``）内的 `|` 不应拆裂表格列。"""
    row = _split_md_table_row("| 语法 | `` `a | b` `` | 说明 |")
    assert row == ["语法", "`` `a | b` ``", "说明"]

    md = "| 语法 | 示例 | 说明 |\n| --- | --- | --- |\n| 双反引号 | `` `x | y` `` | 完整一列 |\n"
    elements = _md_to_card_elements(md)
    tbl = next(e for e in elements if e["tag"] == "table")
    assert len(tbl["columns"]) == 3
    assert tbl["rows"][0]["c1"] == "`` `x | y` ``"
    assert tbl["rows"][0]["c2"] == "完整一列"


def test_doc_threshold_zero_does_not_hang_on_fallback(monkeypatch):
    """doc_threshold=0 且云文档失败降级分卡时，不会卡死或触发无限循环。"""
    monkeypatch.setattr(feishu_mod, "create_feishu_doc", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("fail")))
    sent = []

    def fake_create(req):
        sent.append(req)
        resp = MagicMock()
        resp.success.return_value = True
        resp.data.message_id = f"om_{len(sent)}"
        return resp

    client = MagicMock()
    client.im.v1.message.create.side_effect = fake_create

    # 直接测 _split_text_chunks(max_chars=0) 和 send_card(doc_threshold=0, chunk_on_fallback=True)
    assert len(_split_text_chunks("abc", max_chars=0)) == 3
    send_card(
        client,
        "oc_1",
        "一段测试内容。\n" * 40,
        config={"doc_threshold": 0, "auto_create_doc": True, "chunk_on_fallback": True},
    )
    assert 1 <= len(sent) <= 5


def test_doc_card_failure_falls_back_to_text_with_doc_url(monkeypatch):
    """云文档卡片发送失败时必须降级为包含云文档链接的纯文本，绝不静默丢消息或返回 None。"""
    sent_texts = []

    def fake_send_text(client, chat_id, text):
        sent_texts.append((chat_id, text))
        return "om_fallback_txt"

    monkeypatch.setattr(feishu_mod, "send_text", fake_send_text)
    monkeypatch.setattr(
        feishu_mod,
        "create_feishu_doc",
        lambda *a, **k: ("doc_ok", "https://feishu.cn/docx/doc_ok"),
    )

    mock_client = MagicMock()
    fail_resp = MagicMock()
    fail_resp.success.return_value = False
    fail_resp.code = 230099
    fail_resp.msg = "card failed"
    mock_client.im.v1.message.create.return_value = fail_resp

    msg_id = send_card(
        mock_client,
        "oc_1",
        "# 长文档\n" + ("正文段落。\n" * 80),
        title="🤖 执行结果",
        config={"doc_threshold": 100, "auto_create_doc": True},
    )
    assert msg_id == "om_fallback_txt"
    assert len(sent_texts) == 1
    assert "https://feishu.cn/docx/doc_ok" in sent_texts[0][1]


def test_absolute_path_same_basename_not_inlined_and_nested_fence_collapse():
    """1) 不同目录的绝对路径同名图片不误内联；2) 含三反引号的长代码块在折叠面板里自动升级四反引号。"""
    md = "其他目录：![他图](/other/dir/chart.png)\n正确目录：![本图](/ws/chart.png)"
    elements = _md_to_card_elements(
        md,
        images=[{"img_key": "img_v3_ws", "name": "chart.png", "path": "/ws/chart.png"}],
    )
    md_content = next(e["content"] for e in elements if e["tag"] == "markdown")
    assert "🖼️ 他图" in md_content
    assert "![本图](img_v3_ws)" in md_content
    assert md_content.count("img_v3_ws") == 1

    # 含内部 ``` 的长 markdown 代码块
    inner_lines = ["line"] * 35 + ["```python", "print(1)", "```"]
    nested_code_md = "````markdown\n" + "\n".join(inner_lines) + "\n````"
    elems2 = _md_to_card_elements(nested_code_md, collapse_code_lines=35)
    panel = next(e for e in elems2 if e["tag"] == "collapsible_panel")
    panel_md = panel["elements"][0]["content"]
    assert panel_md.startswith("````markdown\n")
    assert panel_md.endswith("\n````")

    # 分段补围栏不引入多余空行
    chunks = _split_text_chunks("```python\n" + "a = 1\n" * 20 + "```", max_chars=50)
    assert len(chunks) >= 2
    assert "\n\n```" not in chunks[0]


def test_dsh_stream_events_from_stderr_and_per_bot_theme_colors(tmp_path):
    """DSH 后端开启 DSH_STREAM_EVENTS=1 解析 stderr 实时工具/正文事件，且各机器人使用独立主题色。"""
    from feishu_codex_bridge import dsh as dsh_mod
    from feishu_codex_bridge.backend import BACKENDS

    assert BACKENDS["dsh"].theme_color == "carmine"
    assert BACKENDS["agy"].theme_color == "turquoise"
    assert BACKENDS["claude"].theme_color == "blue"

    dsh_card = build_result_card("审查通过", title="🤖 DSH 执行结果", theme_color=BACKENDS["dsh"].theme_color)
    assert dsh_card["header"]["template"] == "carmine"
    agy_card = build_result_card("已完成", title="🤖 Antigravity 执行结果", theme_color=BACKENDS["agy"].theme_color)
    assert agy_card["header"]["template"] == "turquoise"
    # 报错依然强制红色语义色
    err_dsh = build_result_card("❌ 执行失败", status="error", theme_color=BACKENDS["dsh"].theme_color)
    assert err_dsh["header"]["template"] == "red"

    script = tmp_path / "fake-dsh"
    script.write_text(
        """#!/bin/sh
if [ "$DSH_STREAM_EVENTS" = "1" ]; then
  echo '__DSH_EVENT__:{"type":"tool_start","call_id":"c1","tool":"bash","detail":"pytest"}' >&2
  echo '__DSH_EVENT__:{"type":"tool_done","call_id":"c1","duration":1.2}' >&2
  echo '__DSH_EVENT__:{"type":"text_delta","delta":"审查完毕"}' >&2
fi
echo "审查完毕"
""",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)

    events = []
    out = dsh_mod.run_dsh("审查", str(script), str(tmp_path), 30, on_event=events.append)
    assert out == "审查完毕"
    assert [e["type"] for e in events] == ["tool_start", "tool_done", "text_delta"]
    assert events[0]["tool"] == "bash"
    assert events[0]["detail"] == "pytest"


def test_progress_card_omits_prompt_quote_and_truncates_long_cmd_by_display_width():
    """进度卡不再重复展示 `> 指令：...`；命令类工具隐藏「执行命令：」并按视觉宽度截断。"""
    from feishu_codex_bridge.streaming import (
        MAX_TOOL_DETAIL_DISPLAY_WIDTH,
        MAX_TOOL_LABEL_DISPLAY_WIDTH,
        _char_display_width,
        format_tool_label,
    )

    client = _make_cardkit_client(cardkit_ok=True)
    sess = TaskStreamSession(
        client,
        "oc_1",
        backend_label="Antigravity",
        task_id="t_ui",
        prompt_preview="这段不应重复显示在卡片正文里",
        config={"streaming_enabled": True},
    )
    card = sess._build_progress_card(streaming_mode=True)
    contents = [e.get("content", "") for e in card["body"]["elements"] if e.get("tag") == "markdown"]
    assert all("指令：" not in c for c in contents)
    assert [e["element_id"] for e in card["body"]["elements"] if e.get("tag") == "markdown"] == [
        "active_step_md",
        "stream_md",
    ]

    # 中英混排长命令按视觉宽度截断且以 ... 结尾
    lbl = format_tool_label("bash", 'grep -rn "无事件流\\|一次性\\|dsh\\.py" AGENTS.md README.md')
    assert lbl.startswith("`")
    assert "执行命令" not in lbl
    assert lbl.endswith("...`")
    inner = lbl[1:-1]
    width = sum(_char_display_width(ch) for ch in inner)
    assert width <= MAX_TOOL_DETAIL_DISPLAY_WIDTH

    # 完成后的整行（状态图标 + 时间 + 命令 + 耗时）应保持手机单行展示
    completed = f"✅ `13:16:08` {lbl} (0.1s)"
    line_width = sum(_char_display_width(ch) for ch in completed)
    assert line_width <= 48

    # 常见短文件名完整展示，长文件名按宽度上限截断且不产生四连点 `....`
    assert format_tool_label("read_file", "streaming.py") == "读取文件：`streaming.py`"
    read_lbl = format_tool_label("read_file", "test_feishu_output_v2.py")
    assert read_lbl.startswith("读取文件：`")
    assert read_lbl.endswith("...`")
    assert "...." not in format_tool_label("read_file", "config.agy.example.json")
    read_line = f"✅ `13:16:08` {read_lbl} (0.1s)"
    assert sum(_char_display_width(ch) for ch in read_line) <= 14 + MAX_TOOL_LABEL_DISPLAY_WIDTH + 7


def test_stream_md_caps_strictly_append_only_without_breaking_prefix():
    """流式正文超过 3800 字时只在既有前缀末尾追加一次提示并冻结更新，绝不裁切开头破坏 Append-Only。"""
    client = _make_cardkit_client(cardkit_ok=True)
    sess = TaskStreamSession(
        client,
        "oc_1",
        backend_label="Antigravity",
        task_id="t_cap",
        prompt_preview="长报告",
        config={"streaming_enabled": True, "long_task_notify_sec": 60},
    )
    sess.start()

    sess._last_flush_at = 0.0
    sess.handle_event({"type": "text_delta", "delta": "A" * 2000})
    assert sess.wait_for_flush(timeout=2.0)
    sess._last_flush_at = 0.0
    sess.handle_event({"type": "text_delta", "delta": "B" * 2500})  # 超 3800 字触发冻结追加提示
    assert sess.wait_for_flush(timeout=2.0)
    sess._last_flush_at = 0.0
    sess.handle_event({"type": "text_delta", "delta": "C" * 1000})  # 冻结后不再重复刷该元素
    assert sess.wait_for_flush(timeout=2.0)

    stream_reqs = [
        call[0][0].request_body.content
        for call in client.cardkit.v1.card_element.content.call_args_list
        if call[0][0].element_id == "stream_md"
    ]
    assert len(stream_reqs) == 2
    assert stream_reqs[1].startswith(stream_reqs[0])
    assert "内容较长" in stream_reqs[1]
    assert sess.streamed_text == ""  # 冻结后释放预览缓冲，不再无限拼接内存
    sess.finish("A" * 2000 + "B" * 2500 + "C" * 1000, title="🤖 长报告", status="success")


def test_stream_flush_does_not_block_triggering_or_other_event_threads():
    """首次触发与在途刷新均走后台异步线程，触发事件线程本身与并发线程都不会被慢 HTTP 阻塞。"""
    client = _make_cardkit_client(cardkit_ok=True)
    in_http = threading.Event()
    release_http = threading.Event()

    def _slow_content(req):
        if req.element_id == "active_step_md":
            in_http.set()
            release_http.wait(timeout=2.0)
        return _ok_resp()

    client.cardkit.v1.card_element.content.side_effect = _slow_content
    sess = TaskStreamSession(
        client,
        "oc_1",
        backend_label="Antigravity",
        task_id="t_lock",
        prompt_preview="lock test",
        config={"streaming_enabled": True},
    )
    sess.start()
    sess._last_flush_at = 0.0

    # 1) 触发线程本身（immediate=True 且 wait_sec<=0）必须立刻异步返回，不被慢 HTTP 卡住
    t0 = time.monotonic()
    sess.handle_event({"type": "tool_start", "call_id": "c1", "tool": "bash", "detail": "echo hi"})
    trigger_elapsed = time.monotonic() - t0
    assert trigger_elapsed < 0.15, f"触发线程本身被慢 HTTP 阻塞了 {trigger_elapsed:.2f}s"
    assert in_http.wait(timeout=1.0), "后台线程未进入慢 HTTP 请求"

    # 2) HTTP 正在进行中，后续事件到达也必须毫秒级返回
    t1 = time.monotonic()
    sess.handle_event({"type": "text_delta", "delta": "hello"})
    next_elapsed = time.monotonic() - t1
    release_http.set()
    assert sess.wait_for_flush(timeout=2.0)
    sess.finish("hello", title="🤖 测试", status="success")
    assert next_elapsed < 0.15, f"后续 handle_event 被阻塞了 {next_elapsed:.2f}s"


def test_cardkit_insert_failure_caps_retries_and_falls_back_to_full_update():
    """CardKit 动态插行连续失败达到上限后停止重试，改走一次性全量同步，杜绝无限轮询重试。"""
    client = _make_cardkit_client(cardkit_ok=True)
    client.cardkit.v1.card_element.create.return_value = SimpleNamespace(
        success=lambda: False, code=999, msg="unsupported"
    )
    sess = TaskStreamSession(
        client,
        "oc_1",
        backend_label="Antigravity",
        task_id="t_ins_fail",
        prompt_preview="insert fail",
        config={"streaming_enabled": True},
    )
    sess.start()

    sess._last_flush_at = 0.0
    sess.handle_event({"type": "tool_start", "call_id": "c1", "tool": "bash", "detail": "echo 1"})
    assert sess.wait_for_flush(timeout=2.0)
    sess._last_flush_at = 0.0
    sess.handle_event({"type": "tool_done", "call_id": "c1", "duration": 0.2})
    assert sess.wait_for_flush(timeout=2.0)

    # 连续触发剩余两次失败（跳过真实退避等待直接驱动 _flush_pending）
    sess._flush_pending()
    sess._flush_pending()

    assert client.cardkit.v1.card_element.create.call_count == 3
    assert client.cardkit.v1.card.update.call_count == 1  # 第 3 次失败后一次性全量同步
    assert sess._insert_disabled is True

    # 之后再有新步骤完成也不再反复调用 card_element.create
    sess._last_flush_at = 0.0
    sess.handle_event({"type": "tool_start", "call_id": "c2", "tool": "bash", "detail": "echo 2"})
    assert sess.wait_for_flush(timeout=2.0)
    sess._last_flush_at = 0.0
    sess.handle_event({"type": "tool_done", "call_id": "c2", "duration": 0.3})
    assert sess.wait_for_flush(timeout=2.0)
    assert client.cardkit.v1.card_element.create.call_count == 3
    sess.finish("完成", title="🤖 测试", status="success")


def test_send_card_parses_markdown_only_once_with_and_without_extras(monkeypatch):
    """无论是否携带操作栏/耗时等扩展项，send_card 对整段 Markdown 都严格只解析一次。"""
    from feishu_codex_bridge import feishu as feishu_mod

    client = _make_cardkit_client(cardkit_ok=True)
    real_parse = feishu_mod._md_to_card_elements
    calls = []

    def _counting_parse(*args, **kwargs):
        calls.append(1)
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(feishu_mod, "_md_to_card_elements", _counting_parse)
    # 1) 有扩展项
    feishu_mod.send_card(
        client,
        "oc_1",
        "**粗体内容**",
        title="🤖 Antigravity 执行结果",
        config={"card_session_actions": True, "auto_create_doc": False},
        duration_sec=1.2,
    )
    assert len(calls) == 1

    # 2) 无扩展项且含 Markdown（需发卡片）
    calls.clear()
    feishu_mod.send_card(
        client,
        "oc_1",
        "**无扩展项的粗体回复**",
        title="🤖 Antigravity 执行结果",
        config={"card_session_actions": False, "auto_create_doc": False},
    )
    assert len(calls) == 1

    # 3) 无扩展项纯文本（退化为 send_text）
    calls.clear()
    feishu_mod.send_card(
        client,
        "oc_1",
        "纯文本回复",
        title="🤖 Antigravity 执行结果",
        config={"card_session_actions": False, "auto_create_doc": False},
    )
    assert len(calls) == 1


def test_two_step_stop_confirmation_focuses_continue_and_auto_reverts(monkeypatch):
    """两段式停止确认：点击停止后原位左置主焦点「继续运行」、右置「确认停止」，支持取消/超时自动收起/确认中止。"""
    client = _make_cardkit_client(cardkit_ok=True)
    sess = TaskStreamSession(
        client,
        "oc_1",
        backend_label="Antigravity",
        task_id="t_two_step",
        prompt_preview="两段停止测试",
        config={"streaming_enabled": True},
    )
    sess.start()
    cancel_ev = threading.Event()
    monkeypatch.setattr(
        bridge_mod,
        "_active_task",
        {
            "task_id": "t_two_step",
            "preview": "两段停止测试",
            "started_at": time.monotonic(),
            "cancel_event": cancel_ev,
            "stream_session": sess,
        },
    )

    # 初始卡片底栏为 /stop_ask（无系统弹窗）
    init_card = json.loads(client.cardkit.v1.card.create.call_args[0][0].request_body.data)
    stop_row = init_card["body"]["elements"][-1]
    assert stop_row["element_id"] == "stop_actions_row"
    init_btn = stop_row["columns"][0]["elements"][0]
    assert init_btn["behaviors"][0]["value"] == {"cmd": "/stop_ask", "task_id": "t_two_step"}
    assert "confirm" not in init_btn

    # 1) 第一次点停止 -> 展开两段式确认，绝不立即中止任务
    ev_ask = SimpleNamespace(
        event=SimpleNamespace(
            operator=SimpleNamespace(open_id="ou_1"),
            context=SimpleNamespace(open_chat_id="oc_1"),
            action=SimpleNamespace(value={"cmd": "/stop_ask", "task_id": "t_two_step"}, tag="button", option=""),
        )
    )
    resp_ask = bridge_mod.handle_card_action(ev_ask, {"backend": "agy"}, client)
    assert not cancel_ev.is_set()
    assert resp_ask.toast is None  # 按钮已原地切换，不弹多余 Toast 提示框

    # 等待异步局部更新完成并校验按钮布局：左=蓝色主按钮「继续运行」，右=次按钮「确认停止」
    deadline = time.monotonic() + 2.0
    while client.cardkit.v1.card_element.update.call_count < 1 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert client.cardkit.v1.card_element.update.call_count >= 1
    upd_req = client.cardkit.v1.card_element.update.call_args_list[0][0][0]
    assert upd_req.element_id == "stop_actions_row"
    confirm_row = json.loads(upd_req.request_body.element)
    left_btn = confirm_row["columns"][0]["elements"][0]
    right_btn = confirm_row["columns"][1]["elements"][0]
    assert left_btn["text"]["content"] == "继续运行"
    assert left_btn["type"] == "primary_filled"
    assert left_btn["behaviors"][0]["value"] == {"cmd": "/stop_cancel", "task_id": "t_two_step"}
    assert right_btn["text"]["content"] == "确认停止"
    assert right_btn["type"] == "danger"
    assert right_btn["behaviors"][0]["value"] == {"cmd": "/stop_confirm", "task_id": "t_two_step"}

    # 2) 点左侧「继续运行」-> 恢复单按钮，任务仍不中止
    ev_cancel = SimpleNamespace(
        event=SimpleNamespace(
            operator=SimpleNamespace(open_id="ou_1"),
            context=SimpleNamespace(open_chat_id="oc_1"),
            action=SimpleNamespace(value={"cmd": "/stop_cancel", "task_id": "t_two_step"}, tag="button", option=""),
        )
    )
    resp_cancel = bridge_mod.handle_card_action(ev_cancel, {"backend": "agy"}, client)
    assert resp_cancel.toast is None  # 取消恢复单按钮也不弹多余 Toast 提示框
    deadline = time.monotonic() + 2.0
    while client.cardkit.v1.card_element.update.call_count < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not cancel_ev.is_set()
    reverted_row = json.loads(
        client.cardkit.v1.card_element.update.call_args_list[1][0][0].request_body.element
    )
    assert len(reverted_row["columns"]) == 1
    assert reverted_row["columns"][0]["elements"][0]["behaviors"][0]["value"]["cmd"] == "/stop_ask"

    # 3) 超时自动收起验证
    sess.set_stop_confirming(True, auto_revert_sec=0.05)
    deadline = time.monotonic() + 1.0
    while sess._confirming_stop and time.monotonic() < deadline:
        time.sleep(0.02)
    assert sess._confirming_stop is False

    # 4) 点右侧「确认停止」-> 真正触发 cancel_event
    ev_confirm = SimpleNamespace(
        event=SimpleNamespace(
            operator=SimpleNamespace(open_id="ou_1"),
            context=SimpleNamespace(open_chat_id="oc_1"),
            action=SimpleNamespace(value={"cmd": "/stop_confirm", "task_id": "t_two_step"}, tag="button", option=""),
        )
    )
    resp_confirm = bridge_mod.handle_card_action(ev_confirm, {"backend": "agy"}, client)
    assert resp_confirm.toast is None  # 确认停止也不弹多余 Toast 提示框
    assert cancel_ev.is_set()
    sess.finish("⏹ 任务已手动停止。", title="🤖 测试", status="stopped")


def test_preupload_image_failure_recovered_by_retry_does_not_report_error(tmp_path, monkeypatch):
    """图片预上传失败但随后 send_outgoing_media 重试成功时，不应误报「部分图片/文件回传失败」。"""
    from feishu_codex_bridge import bridge as bridge_mod

    img = tmp_path / "chart.png"
    monkeypatch.setattr(bridge_mod, "_STATE_FILE", tmp_path / ".bridge_state.json")
    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", tmp_path / ".feishu_sessions.json")

    client = _make_cardkit_client(cardkit_ok=True)
    # 第一次 image.create（预上传）失败，第二次（send_outgoing_media 重试）成功
    ok_upload = SimpleNamespace(
        success=lambda: True,
        data=SimpleNamespace(image_key="img_recovered"),
    )
    fail_upload = SimpleNamespace(success=lambda: False, code=99991, msg="transient error")
    client.im.v1.image.create.side_effect = [fail_upload, ok_upload]

    sent_texts: list[str] = []
    monkeypatch.setattr(bridge_mod, "send_text", lambda c, cid, txt: sent_texts.append(txt))

    def fake_run_task(*a, **kw):
        # 模拟 AI 在本次任务中生成图片
        img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
        return f"图已生成：{img}"

    monkeypatch.setattr(bridge_mod, "run_task", fake_run_task)

    bridge_mod._execute_prompt(
        client=client,
        config={"backend": "agy", "workdir": str(tmp_path), "auto_create_doc": False, "media_auto_send": True},
        backend=bridge_mod.get_backend({"backend": "agy"}),
        chat_id="oc_retry_img",
        open_id="ou_1",
        prompt="画图",
        title_text="画图",
        ack_summary="画图",
        workdir=str(tmp_path),
        idle_sec=None,
        downloaded_paths=[],
        media_cfg=bridge_mod._media_settings({"media_auto_send": True}),
        user_message_id="om_u",
        chat_type="p2p",
    )

    assert client.im.v1.image.create.call_count == 2
    assert not any("回传失败" in t for t in sent_texts)


def test_session_controls_separated_from_task_actions_and_follow_ups():
    """常驻会话栏（新建对话 + 历史会话）应经分割线与任务按钮区隔，且 Follow-up 气泡不重复「新会话」。"""
    from feishu_codex_bridge.feishu import build_save_doc_column, build_session_action_elements

    elems = build_session_action_elements(
        include_new=True,
        history_options=[{"label": "1. 历史会话一", "value": "sid-1"}],
        extra_columns=[build_save_doc_column("doc_k1")],
    )
    # 结构：[任务动作行(转存云文档), hr 分割线, 常驻会话栏(新建对话 + 历史会话)]
    assert len(elems) == 3
    assert elems[0]["tag"] == "column_set"
    assert len(elems[0]["columns"]) == 1
    assert "转存云文档" in elems[0]["columns"][0]["elements"][0]["text"]["content"]
    assert elems[1] == {"tag": "hr"}
    assert elems[2]["tag"] == "column_set"
    assert len(elems[2]["columns"]) == 2
    assert elems[2]["columns"][0]["vertical_align"] == "center"
    assert elems[2]["columns"][1]["vertical_align"] == "center"
    assert elems[2]["columns"][0]["elements"][0]["text"]["content"] == "新建对话"
    assert elems[2]["columns"][1]["elements"][0]["placeholder"]["content"] == "历史会话"

    # Follow-up 追问气泡只放内容追问，绝不混入「新会话」
    for txt, st in [("短答复", "success"), ("长" * 700, "success"), ("错", "error")]:
        sug = bridge_mod._build_follow_up_suggestions(txt, st)
        assert sug
        assert all("新会话" not in item and "新建对话" not in item for item in sug)

    # 停止/超时卡片已带「接着继续」按钮，气泡不得重复
    for st in ("stopped", "timeout"):
        assert bridge_mod._build_follow_up_suggestions("停了", st) == []


def test_short_model_name_and_header_subtitle():
    """模型简称为纯字符串处理，并作为卡片副标题；兜底降级事件更新简称。"""
    from feishu_codex_bridge.feishu import build_result_card, short_model_name
    from feishu_codex_bridge.streaming import TaskStreamSession

    assert short_model_name("claude-sonnet-5-5-high") == "Sonnet 5.5"
    assert short_model_name("gemini-4-neon-high") == "Neon 4"
    assert short_model_name("") == ""
    assert short_model_name(None) == ""

    card = build_result_card("ok", model_label="Sonnet 5.5")
    assert card["header"]["subtitle"]["content"] == "Sonnet 5.5"
    assert "subtitle" not in build_result_card("ok")["header"]

    sess = TaskStreamSession(
        object(), "c", backend_label="Antigravity", task_id="t", prompt_preview="p",
        config={}, model_label="Sonnet 5.5",
    )
    sess._mode = "patch"
    sess.handle_event({"type": "model", "model": "gemini-4-neon-high"})
    assert sess.model_label == "Neon 4"
