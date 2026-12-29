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
    tag: str = "button",
    option: str = "",
    open_id: str = "ou_owner",
    chat_id: str = "oc_chat",
    event_id: str = "ev_1",
) -> P2CardActionTrigger:
    action = {"tag": tag, "value": value}
    if option:
        action["option"] = option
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
                "action": action,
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


def test_build_session_action_elements_has_new_button_and_history_select():
    # 无历史选项时只渲染「新建对话」按钮，不渲染空 select_static
    elems_no_hist = build_session_action_elements()
    assert elems_no_hist[0] == {"tag": "hr"}
    cols_no_hist = elems_no_hist[1]["columns"]
    assert len(cols_no_hist) == 1
    new_btn = cols_no_hist[0]["elements"][0]
    assert new_btn["tag"] == "button"
    assert new_btn["text"]["content"] == "新建对话"
    assert new_btn["behaviors"] == [{"type": "callback", "value": {"cmd": "/new"}}]
    assert new_btn["type"] == "default"
    assert new_btn["size"] == "medium"
    assert new_btn["icon"]["tag"] == "standard_icon"

    # 有历史选项时渲染「新建对话」+「历史会话」下拉单选（Card JSON 2.0 select_static + behaviors）
    opts = [
        {"label": "1. 讨论需求", "value": "sid-2"},
        {"label": "2. 体检报告", "value": "sid-1"},
    ]
    elems = build_session_action_elements(history_options=opts)
    col_set = elems[1]
    assert col_set["tag"] == "column_set"
    assert col_set["flex_mode"] == "flow"
    assert len(col_set["columns"]) == 2
    sel = col_set["columns"][1]["elements"][0]
    assert sel["tag"] == "select_static"
    assert sel["type"] == "default"
    assert sel["placeholder"]["content"] == "历史会话"
    assert sel["behaviors"] == [{"type": "callback", "value": {"cmd": "/switch"}}]
    assert "value" not in sel
    assert sel["options"] == [
        {"text": {"tag": "plain_text", "content": "1. 讨论需求"}, "value": "sid-2"},
        {"text": {"tag": "plain_text", "content": "2. 体检报告"}, "value": "sid-1"},
    ]


def test_send_card_uses_schema_2_with_buttons_even_for_plain_text():
    client, sent = _make_mock_client()
    opts = [{"label": "1. 历史一", "value": "sid-1"}]
    send_card(
        client,
        "oc_1",
        "好的，已经完成。",
        title="🤖 Antigravity 执行结果",
        config={"card_session_actions": True},
        history_options=opts,
    )
    assert len(sent) == 1
    body = sent[0].request_body
    assert body.msg_type == "interactive"
    payload = json.loads(body.content)
    assert payload["schema"] == "2.0"
    assert payload["config"] == {"update_multi": True, "width_mode": "default"}
    assert payload["header"]["title"]["content"] == "🤖 Antigravity 执行结果"
    elements = payload["body"]["elements"]
    assert elements[0] == {"tag": "markdown", "content": "好的，已经完成。"}
    assert elements[-2] == {"tag": "hr"}
    assert elements[-1]["tag"] == "column_set"
    cols = elements[-1]["columns"]
    assert cols[0]["elements"][0]["behaviors"] == [{"type": "callback", "value": {"cmd": "/new"}}]
    assert cols[1]["elements"][0]["tag"] == "select_static"
    assert cols[1]["elements"][0]["placeholder"]["content"] == "历史会话"


def test_send_doc_card_includes_session_buttons_in_schema_2():
    client, sent = _make_mock_client()
    opts = [{"label": "1. 历史一", "value": "sid-1"}]
    send_doc_card(
        client,
        "oc_1",
        "https://feishu.cn/docx/doc_1",
        "🤖 Antigravity 执行结果",
        "摘要内容",
        show_session_actions=True,
        history_options=opts,
    )
    assert len(sent) == 1
    payload = json.loads(sent[0].request_body.content)
    assert payload["schema"] == "2.0"
    body_elems = payload["body"]["elements"]
    # 任务按钮行（打开飞书文档）在分割线上方，常驻会话栏（新建对话 + 历史会话）在分割线下方
    doc_row = body_elems[-3]
    assert doc_row["tag"] == "column_set"
    assert body_elems[-2] == {"tag": "hr"}
    session_row = body_elems[-1]
    assert session_row["tag"] == "column_set"

    doc_btn = doc_row["columns"][0]["elements"][0]
    encoded = "https%3A%2F%2Ffeishu.cn%2Fdocx%2Fdoc_1"
    expected_pc = f"https://applink.feishu.cn/client/web_url/open?mode=appCenter&url={encoded}"
    expected_mobile = f"https://applink.feishu.cn/client/docs/open?url={encoded}"
    assert doc_btn["behaviors"] == [
        {
            "type": "open_url",
            "default_url": expected_pc,
            "pc_url": expected_pc,
            "android_url": expected_mobile,
            "ios_url": expected_mobile,
        }
    ]
    session_elems = [c["elements"][0] for c in session_row["columns"]]
    assert session_elems[0]["behaviors"] == [{"type": "callback", "value": {"cmd": "/new"}}]
    assert session_elems[1]["tag"] == "select_static"
    assert session_elems[1]["placeholder"]["content"] == "历史会话"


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
        history_options=[{"label": "1. 历史一", "value": "sid-1"}],
    )
    assert len(sent) > 1
    first = json.loads(sent[0].request_body.content)
    last = json.loads(sent[-1].request_body.content)
    assert first["schema"] == "2.0"
    assert all(e.get("tag") != "column_set" for e in first["body"]["elements"])
    assert last["schema"] == "2.0"
    assert last["body"]["elements"][-1]["tag"] == "column_set"
    assert last["body"]["elements"][-1]["columns"][1]["elements"][0]["tag"] == "select_static"


def test_send_action_card_lightweight_and_fallback(monkeypatch):
    import feishu_codex_bridge.feishu as feishu_mod

    client, sent = _make_mock_client()
    send_action_card(
        client,
        "oc_1",
        "🆕 已开启新会话",
        include_new=False,
        history_options=[{"label": "1. 旧会话", "value": "sid-old"}],
    )
    payload = json.loads(sent[0].request_body.content)
    assert payload["schema"] == "2.0"
    assert "header" not in payload
    cols = payload["body"]["elements"][-1]["columns"]
    assert len(cols) == 1
    assert cols[0]["elements"][0]["tag"] == "select_static"
    assert cols[0]["elements"][0]["options"][0]["value"] == "sid-old"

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
    assert sent_cards[0][2] == {
        "include_new": False,
        "history_options": [{"label": "1. 旧话题", "value": cid1}],
    }

    # 当前会话已重置，旧会话保存在 previous 列表首项
    saved = json.loads((tmp_path / ".feishu_sessions.json").read_text(encoding="utf-8"))["sessions"]["agy"]
    assert saved["id"] == ""
    assert saved["previous"][0]["id"] == cid1


def test_handle_card_action_select_static_switches_directly_without_chat_card(
    tmp_path, monkeypatch
):
    """「历史会话」下拉框选中任意历史会话时一步直达切换，仅弹 Toast 且保留时间顺序。"""
    import feishu_codex_bridge.bridge as bridge_mod

    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", tmp_path / ".feishu_sessions.json")
    monkeypatch.setattr(bridge_mod, "_STATE_FILE", tmp_path / ".bridge_state.json")

    sent_cards = []
    monkeypatch.setattr(
        bridge_mod,
        "send_action_card",
        lambda *a, **k: sent_cards.append((a, k)),
    )

    now = 1_700_000_000.0
    monkeypatch.setattr(bridge_mod.time, "time", lambda: now)

    agy = get_backend({"backend": "agy"})
    cids = [
        f"{i}{i}{i}{i}{i}{i}{i}{i}-1111-4111-8111-111111111111"
        for i in range(1, 7)
    ]
    for idx, cid in enumerate(cids, start=1):
        now += 60.0
        bridge_mod._shared_session_id(agy, title=f"历史主题{idx}")
        bridge_mod._update_session_id(agy, cid)
        if idx < len(cids):
            bridge_mod._reset_shared_session(agy)

    # 下拉选项按时间由新到旧展示全部 6 个（当前 + 前 5 个）
    opts = bridge_mod._list_session_history_options(agy)
    assert [o["value"] for o in opts] == list(reversed(cids))
    assert opts[0]["label"] == "1. 历史主题6"
    assert opts[-1]["label"] == "6. 历史主题1"

    config = {"backend": "agy", "allowed_open_ids": ["ou_owner"]}
    # 一步直达最旧的历史会话 1（位次 6/6）
    now += 10.0
    resp = handle_card_action(
        _make_card_event({"cmd": "/switch"}, tag="select_static", option=cids[0], event_id="ev_sel_1"),
        config,
        object(),
    )
    assert resp.toast.type == "success"
    assert resp.toast.content == "已切换会话（6/6）\n历史主题1"
    assert sent_cards == []
    saved = json.loads((tmp_path / ".feishu_sessions.json").read_text(encoding="utf-8"))["sessions"]["agy"]
    assert saved["id"] == cids[0]
    assert [it["id"] for it in saved["previous"]] == list(reversed(cids[1:]))

    # 再次选中当前会话本身：提示“当前已在该会话”
    resp_same = handle_card_action(
        _make_card_event({"cmd": "/switch"}, tag="select_static", option=cids[0], event_id="ev_sel_2"),
        config,
        object(),
    )
    assert resp_same.toast.type == "success"
    assert resp_same.toast.content == "当前已在该会话（6/6）\n历史主题1"

    # 选中不存在/已淘汰的旧会话 ID：返回 warning toast
    resp_missing = handle_card_action(
        _make_card_event(
            {"cmd": "/switch"},
            tag="select_static",
            option="99999999-1111-4111-8111-111111111111",
            event_id="ev_sel_3",
        ),
        config,
        object(),
    )
    assert resp_missing.toast.type == "warning"
    assert "过期或不存在" in resp_missing.toast.content


def test_handle_card_action_before_warns_when_empty_and_restores_when_available(
    tmp_path, monkeypatch
):
    import feishu_codex_bridge.bridge as bridge_mod

    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", tmp_path / ".feishu_sessions.json")
    monkeypatch.setattr(bridge_mod, "_STATE_FILE", tmp_path / ".bridge_state.json")

    sent_cards = []
    monkeypatch.setattr(
        bridge_mod,
        "send_action_card",
        lambda client, chat_id, text, **kwargs: sent_cards.append((chat_id, text, kwargs)),
    )

    config = {"backend": "agy", "allowed_open_ids": ["ou_owner"]}

    # 无历史时仅弹 warning toast，不发多余卡片
    resp_empty = handle_card_action(_make_card_event({"cmd": "/before"}), config, object())
    assert resp_empty.toast.type == "warning"
    assert "没有可切换" in resp_empty.toast.content
    assert sent_cards == []

    # 建立历史并重置后点击「上一会话」：仅弹 toast，不再额外发送会话切换卡片消息
    agy = get_backend({"backend": "agy"})
    cid1 = "11111111-1111-4111-8111-111111111111"
    bridge_mod._shared_session_id(agy, title="之前的话题")
    bridge_mod._update_session_id(agy, cid1)
    bridge_mod._reset_shared_session(agy)

    resp_ok = handle_card_action(_make_card_event({"cmd": "/before"}), config, object())
    assert resp_ok.toast.type == "success"
    assert resp_ok.toast.content == "已切回上一个会话\n之前的话题"
    assert sent_cards == []
    assert bridge_mod._shared_session_id(agy) == cid1


def test_handle_card_action_before_toast_truncates_title_to_20_chars(
    tmp_path, monkeypatch
):
    """卡片「上一会话」Toast 第二行显示会话内容摘要，最多 20 个字；无标题时不追加空行，且不发送卡片消息。"""
    import feishu_codex_bridge.bridge as bridge_mod

    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", tmp_path / ".feishu_sessions.json")
    monkeypatch.setattr(bridge_mod, "_STATE_FILE", tmp_path / ".bridge_state.json")
    sent_cards = []
    monkeypatch.setattr(
        bridge_mod, "send_action_card", lambda *a, **k: sent_cards.append((a, k))
    )

    agy = get_backend({"backend": "agy"})
    cid1 = "11111111-1111-4111-8111-111111111111"
    cid2 = "22222222-2222-4222-8222-222222222222"

    # 长标题（>20 字）应截断为不超过 20 个字
    bridge_mod._shared_session_id(
        agy, title="这是一段超过二十个字的会话内容测试用来验证截断效果"
    )
    bridge_mod._update_session_id(agy, cid1)
    bridge_mod._reset_shared_session(agy)
    bridge_mod._shared_session_id(agy, title="")
    bridge_mod._update_session_id(agy, cid2)

    config = {"backend": "agy", "allowed_open_ids": ["ou_owner"]}
    resp_long = handle_card_action(
        _make_card_event({"cmd": "/before"}, event_id="ev_long"), config, object()
    )
    lines = resp_long.toast.content.split("\n")
    assert len(lines) == 2
    assert lines[0] == "已切回上一个会话（2/2）"
    assert lines[1] == "这是一段超过二十个字的会话内容测试用来…"
    assert len(lines[1]) == 20
    assert sent_cards == []

    # 无标题会话切回时仅保留单行提示，不产生多余空行
    resp_empty_title = handle_card_action(
        _make_card_event({"cmd": "/before"}, event_id="ev_no_title"), config, object()
    )
    assert resp_empty_title.toast.content == "已切回上一个会话（1/2）"
    assert sent_cards == []


def test_handle_card_action_before_cycles_multiple_sessions_with_position(
    tmp_path, monkeypatch
):
    """连续点击卡片「上一会话」按钮时按时间顺序循环切换前多个会话，并显示位次。"""
    import feishu_codex_bridge.bridge as bridge_mod

    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", tmp_path / ".feishu_sessions.json")
    monkeypatch.setattr(bridge_mod, "_STATE_FILE", tmp_path / ".bridge_state.json")

    sent_cards = []
    monkeypatch.setattr(
        bridge_mod,
        "send_action_card",
        lambda client, chat_id, text, **kwargs: sent_cards.append(text),
    )

    now = 1_700_000_000.0
    monkeypatch.setattr(bridge_mod.time, "time", lambda: now)

    agy = get_backend({"backend": "agy"})
    cids = [
        f"{i}{i}{i}{i}{i}{i}{i}{i}-1111-4111-8111-111111111111"
        for i in range(1, 5)
    ]
    for idx, cid in enumerate(cids, start=1):
        now += 60.0
        bridge_mod._shared_session_id(agy, title=f"卡片会话{idx}")
        bridge_mod._update_session_id(agy, cid)
        if idx < len(cids):
            bridge_mod._reset_shared_session(agy)

    config = {"backend": "agy", "allowed_open_ids": ["ou_owner"]}
    # 当前为第 4 个，连续点 5 次应循环：3(2/4) -> 2(3/4) -> 1(4/4) -> 4(1/4) -> 3(2/4)
    expected = [
        (cids[2], "2/4"),
        (cids[1], "3/4"),
        (cids[0], "4/4"),
        (cids[3], "1/4"),
        (cids[2], "2/4"),
    ]
    for step, (exp_cid, exp_pos) in enumerate(expected, start=1):
        now += 5.0
        resp = handle_card_action(
            _make_card_event({"cmd": "/before"}, event_id=f"ev_cycle_{step}"),
            config,
            object(),
        )
        assert resp.toast.type == "success"
        toast_lines = resp.toast.content.split("\n")
        assert len(toast_lines) == 2
        assert exp_pos in toast_lines[0]
        assert toast_lines[1].startswith("卡片会话")
        assert len(toast_lines[1]) <= 20
        assert sent_cards == []
        cur = json.loads((tmp_path / ".feishu_sessions.json").read_text(encoding="utf-8"))["sessions"]["agy"]
        assert cur["id"] == exp_cid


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
