import json
import threading
from unittest.mock import MagicMock

import lark_oapi as lark
from lark_oapi.core.json import JSON
from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTrigger

from feishu_codex_bridge.backend import get_backend
from feishu_codex_bridge.bridge import (
    _processed_messages,
    handle_card_action,
    make_card_action_handler,
)
from feishu_codex_bridge.feishu import (
    build_session_action_elements,
    send_action_card,
    send_card,
    send_chunked_cards,
    send_doc_card,
)


def _make_card_event(
    value: dict,
    *,
    open_id: str = "ou_owner",
    chat_id: str = "oc_chat",
    event_id: str = "ev_1",
) -> P2CardActionTrigger:
    return P2CardActionTrigger(
        {
            "schema": "2.0",
            "header": {
                "event_id": event_id,
                "event_type": "card.action.trigger",
            },
            "event": {
                "operator": {"open_id": open_id},
                "token": "c-token",
                "action": {"tag": "button", "value": value},
                "context": {
                    "open_chat_id": chat_id,
                    "open_message_id": "om_msg",
                },
            },
        }
    )


def _make_mock_client():
    sent = []

    def fake_create(req):
        sent.append(req)
        resp = MagicMock()
        resp.success.return_value = True
        resp.code = 0
        resp.msg = "ok"
        return resp

    client = MagicMock()
    client.im.v1.message.create.side_effect = fake_create
    return client, sent


def test_build_session_action_elements_has_new_and_before_buttons():
    elems = build_session_action_elements()
    assert elems[0] == {"tag": "hr"}
    col_set = elems[1]
    assert col_set["tag"] == "column_set"
    assert col_set["flex_mode"] == "flow"
    cmds = [
        col["elements"][0]["behaviors"][0]["value"]["cmd"]
        for col in col_set["columns"]
    ]
    labels = [
        col["elements"][0]["text"]["content"]
        for col in col_set["columns"]
    ]
    assert cmds == ["/new", "/before"]
    assert labels == ["新建对话", "上一会话"]
    for col in col_set["columns"]:
        btn = col["elements"][0]
        assert btn["type"] == "text"
        assert btn["size"] == "small"
        assert btn["icon"]["tag"] == "standard_icon"


def test_send_card_uses_schema_2_with_buttons_even_for_plain_text():
    client, sent = _make_mock_client()
    send_card(
        client,
        "oc_1",
        "好的，已经完成。",
        title="🤖 Antigravity 执行结果",
        config={"card_session_actions": True},
    )
    assert len(sent) == 1
    body = sent[0].request_body
    assert body.msg_type == "interactive"
    payload = json.loads(body.content)
    assert payload["schema"] == "2.0"
    assert payload["config"] == {"update_multi": True, "width_mode": "fill"}
    assert payload["header"]["title"]["content"] == "🤖 Antigravity 执行结果"
    elements = payload["body"]["elements"]
    assert elements[0] == {"tag": "markdown", "content": "好的，已经完成。"}
    assert elements[-2] == {"tag": "hr"}
    assert elements[-1]["tag"] == "column_set"
    cmds = [
        c["elements"][0]["behaviors"][0]["value"]["cmd"]
        for c in elements[-1]["columns"]
    ]
    assert cmds == ["/new", "/before"]


def test_send_doc_card_includes_session_buttons_in_schema_2():
    client, sent = _make_mock_client()
    send_doc_card(
        client,
        "oc_1",
        "https://feishu.cn/docx/doc_1",
        "🤖 Antigravity 执行结果",
        "摘要内容",
        show_session_actions=True,
    )
    assert len(sent) == 1
    payload = json.loads(sent[0].request_body.content)
    assert payload["schema"] == "2.0"
    btn_row = payload["body"]["elements"][-1]
    assert btn_row["tag"] == "column_set"
    buttons = [c["elements"][0] for c in btn_row["columns"]]
    encoded = "https%3A%2F%2Ffeishu.cn%2Fdocx%2Fdoc_1"
    expected_pc = f"https://applink.feishu.cn/client/web_url/open?mode=appCenter&url={encoded}"
    expected_mobile = f"https://applink.feishu.cn/client/docs/open?url={encoded}"
    assert buttons[0]["behaviors"] == [
        {
            "type": "open_url",
            "default_url": expected_pc,
            "pc_url": expected_pc,
            "android_url": expected_mobile,
            "ios_url": expected_mobile,
        }
    ]
    assert buttons[1]["behaviors"] == [{"type": "callback", "value": {"cmd": "/new"}}]
    assert buttons[2]["behaviors"] == [{"type": "callback", "value": {"cmd": "/before"}}]


def test_send_chunked_cards_attaches_session_buttons_only_on_last_chunk():
    client, sent = _make_mock_client()
    text = "\n".join(f"- 第 {i} 行说明" for i in range(60))
    send_chunked_cards(
        client,
        "oc_1",
        text,
        title="测试",
        chunk_size=200,
        show_session_actions=True,
    )
    assert len(sent) > 1
    first = json.loads(sent[0].request_body.content)
    last = json.loads(sent[-1].request_body.content)
    assert "schema" not in first
    assert last["schema"] == "2.0"
    assert last["body"]["elements"][-1]["tag"] == "column_set"


def test_send_action_card_lightweight_and_fallback(monkeypatch):
    import feishu_codex_bridge.feishu as feishu_mod

    client, sent = _make_mock_client()
    send_action_card(
        client,
        "oc_1",
        "🆕 已开启新会话",
        include_new=False,
        include_before=True,
    )
    payload = json.loads(sent[0].request_body.content)
    assert payload["schema"] == "2.0"
    assert "header" not in payload
    cols = payload["body"]["elements"][-1]["columns"]
    assert len(cols) == 1
    assert cols[0]["elements"][0]["behaviors"][0]["value"] == {"cmd": "/before"}

    # 卡片发送失败时降级纯文本
    fallback_texts = []
    monkeypatch.setattr(feishu_mod, "send_text", lambda c, cid, t: fallback_texts.append(t))
    fail_client = MagicMock()
    fail_resp = MagicMock()
    fail_resp.success.return_value = False
    fail_resp.code = 230099
    fail_resp.msg = "bad card"
    fail_client.im.v1.message.create.return_value = fail_resp
    send_action_card(fail_client, "oc_1", "状态提示")
    assert fallback_texts == ["状态提示"]


def test_handle_card_action_new_resets_session_and_sends_card(tmp_path, monkeypatch):
    import feishu_codex_bridge.bridge as bridge_mod

    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", tmp_path / ".feishu_sessions.json")
    monkeypatch.setattr(bridge_mod, "_STATE_FILE", tmp_path / ".bridge_state.json")

    cleared = []
    sent_cards = []
    done = threading.Event()

    def fake_clear(workdir):
        cleared.append(workdir)

    def fake_send_action_card(client, chat_id, text, **kwargs):
        sent_cards.append((chat_id, text, kwargs))
        done.set()

    monkeypatch.setattr(bridge_mod, "clear_inbox", fake_clear)
    monkeypatch.setattr(bridge_mod, "send_action_card", fake_send_action_card)

    agy = get_backend({"backend": "agy"})
    cid1 = "11111111-1111-4111-8111-111111111111"
    bridge_mod._shared_session_id(agy, title="旧话题")
    bridge_mod._update_session_id(agy, cid1)

    config = {
        "backend": "agy",
        "workdir": str(tmp_path),
        "allowed_open_ids": ["ou_owner"],
    }
    resp = handle_card_action(_make_card_event({"cmd": "/new"}), config, object())
    assert resp.toast.type == "success"
    assert "新会话" in resp.toast.content

    assert done.wait(timeout=2)
    assert cleared == [str(tmp_path)]
    assert len(sent_cards) == 1
    assert sent_cards[0][0] == "oc_chat"
    assert sent_cards[0][2] == {"include_new": False, "include_before": True}

    # 当前会话已重置，旧会话保存在 previous
    saved = json.loads((tmp_path / ".feishu_sessions.json").read_text(encoding="utf-8"))["sessions"]["agy"]
    assert saved["id"] == ""
    assert saved["previous"]["id"] == cid1


def test_handle_card_action_before_warns_when_empty_and_restores_when_available(
    tmp_path, monkeypatch
):
    import feishu_codex_bridge.bridge as bridge_mod

    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", tmp_path / ".feishu_sessions.json")
    monkeypatch.setattr(bridge_mod, "_STATE_FILE", tmp_path / ".bridge_state.json")

    sent_cards = []
    done = threading.Event()

    def fake_send_action_card(client, chat_id, text, **kwargs):
        sent_cards.append((chat_id, text, kwargs))
        done.set()

    monkeypatch.setattr(bridge_mod, "send_action_card", fake_send_action_card)

    config = {"backend": "agy", "allowed_open_ids": ["ou_owner"]}

    # 无历史时仅弹 warning toast，不发多余卡片
    resp_empty = handle_card_action(_make_card_event({"cmd": "/before"}), config, object())
    assert resp_empty.toast.type == "warning"
    assert "没有可切换" in resp_empty.toast.content
    assert sent_cards == []

    # 建立历史并重置后点击「上一会话」
    agy = get_backend({"backend": "agy"})
    cid1 = "11111111-1111-4111-8111-111111111111"
    bridge_mod._shared_session_id(agy, title="之前的话题")
    bridge_mod._update_session_id(agy, cid1)
    bridge_mod._reset_shared_session(agy)

    resp_ok = handle_card_action(_make_card_event({"cmd": "/before"}), config, object())
    assert resp_ok.toast.type == "success"
    assert "已切回" in resp_ok.toast.content
    assert done.wait(timeout=2)
    assert "之前的话题" in sent_cards[0][1]
    assert bridge_mod._shared_session_id(agy) == cid1


def test_handle_card_action_rejects_unauthorized_user(tmp_path, monkeypatch):
    import feishu_codex_bridge.bridge as bridge_mod

    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", tmp_path / ".feishu_sessions.json")
    agy = get_backend({"backend": "agy"})
    cid1 = "11111111-1111-4111-8111-111111111111"
    bridge_mod._shared_session_id(agy, title="受保护会话")
    bridge_mod._update_session_id(agy, cid1)

    config = {"backend": "agy", "allowed_open_ids": ["ou_owner"]}
    resp = handle_card_action(
        _make_card_event({"cmd": "/new"}, open_id="ou_intruder"),
        config,
        object(),
    )
    assert resp.toast.type == "error"
    assert "没有权限" in resp.toast.content
    # 会话未被重置
    assert bridge_mod._shared_session_id(agy) == cid1


def test_event_dispatcher_wires_card_action_trigger_end_to_end(tmp_path, monkeypatch):
    """验证 lark.EventDispatcherHandler 能正确反序列化 card.action.trigger 并返回 toast。"""
    import feishu_codex_bridge.bridge as bridge_mod

    _processed_messages.clear()
    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", tmp_path / ".feishu_sessions.json")
    monkeypatch.setattr(bridge_mod, "_STATE_FILE", tmp_path / ".bridge_state.json")
    monkeypatch.setattr(bridge_mod, "send_action_card", lambda *a, **k: None)

    config = {"backend": "agy", "allowed_open_ids": ["ou_owner"]}
    dispatcher = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_card_action_trigger(make_card_action_handler(config, object()))
        .build()
    )
    raw_payload = json.dumps(
        {
            "schema": "2.0",
            "header": {
                "event_id": "ev_card_unique_1",
                "event_type": "card.action.trigger",
                "token": "tok",
            },
            "event": {
                "operator": {"open_id": "ou_owner"},
                "token": "c-tok",
                "action": {"tag": "button", "value": {"cmd": "/new"}},
                "context": {"open_chat_id": "oc_chat", "open_message_id": "om_1"},
            },
        }
    ).encode("utf-8")

    result = dispatcher._do_without_validation(raw_payload)
    marshaled = json.loads(JSON.marshal(result))
    assert marshaled == {"toast": {"type": "success", "content": "已开启新会话"}}

    # 同一 event_id 重复投递触发去重
    dup_result = dispatcher._do_without_validation(raw_payload)
    assert json.loads(JSON.marshal(dup_result)) == {
        "toast": {"type": "info", "content": "操作已处理"}
    }
