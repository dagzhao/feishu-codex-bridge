import json
import os
import time
from types import SimpleNamespace

import pytest
from lark_oapi.api.im.v1.model.p2_im_message_receive_v1 import P2ImMessageReceiveV1

from feishu_codex_bridge.feishu import extract_text, is_allowed, md_table_to_codeblock, send_card


def make_event(text: str, open_id: str = "ou_test", chat_id: str = "oc_test"):
    return P2ImMessageReceiveV1(
        {
            "event": {
                "sender": {"sender_id": {"open_id": open_id}},
                "message": {
                    "message_id": "om_test",
                    "chat_id": chat_id,
                    "chat_type": "p2p",
                    "message_type": "text",
                    "content": json.dumps({"text": text}, ensure_ascii=False),
                },
            }
        }
    )


def test_md_table_to_codeblock_wraps_table():
    text = "标题\n\n| 列A | 列B |\n| --- | --- |\n| 1 | 2 |\n\n结尾"
    out = md_table_to_codeblock(text)
    assert "```" in out
    assert "| 列A | 列B |" in out
    # 表格被整体包进一个代码块
    assert out.count("```") == 2
    assert out.index("| 列A | 列B |") > out.index("```")


def test_md_table_to_codeblock_leaves_plain_text():
    text = "纯文本，没有表格"
    assert md_table_to_codeblock(text) == text


def test_send_card_sends_interactive_for_markdown(monkeypatch):
    import feishu_codex_bridge.feishu as feishu_mod

    captured = {}

    class RequestBody:
        def __init__(self):
            self.values = {}

        def receive_id(self, v):
            self.values["receive_id"] = v
            return self

        def msg_type(self, v):
            self.values["msg_type"] = v
            return self

        def content(self, v):
            self.values["content"] = v
            return self

        def build(self):
            return SimpleNamespace(**self.values)

    class RequestBuilder:
        def __init__(self):
            self._body = None

        def receive_id_type(self, _):
            return self

        def request_body(self, body):
            self._body = body
            return self

        def build(self):
            return {"request_body": self._body}

    class FakeMessage:
        def create(self, request):
            captured["request"] = request
            return type("R", (), {"success": lambda self: True, "code": 0, "msg": "ok"})()

    fake_lark = type(
        "lark",
        (),
        {"im": type("im", (), {"v1": type("v1", (), {
            "CreateMessageRequest": type("C", (), {"builder": staticmethod(RequestBuilder)}),
            "CreateMessageRequestBody": type("B", (), {"builder": staticmethod(RequestBody)}),
        })()})()},
    )
    monkeypatch.setattr(feishu_mod, "lark", fake_lark)
    client = type("C", (), {"im": type("im", (), {"v1": type("v1", (), {
        "message": FakeMessage()})()})()})()

    send_card(client, "oc_1", "**加粗** 和 `代码`")
    body = captured["request"]["request_body"]
    assert body.msg_type == "interactive"
    payload = json.loads(body.content)
    # content 只含 card 对象本身（无 msg_type / card 包装），统一为 Card JSON 2.0
    assert "msg_type" not in payload
    assert payload["schema"] == "2.0"
    assert payload["body"]["elements"][0]["tag"] == "markdown"
    assert payload["header"]["title"]["content"] == "🤖 DSH 执行结果"


def test_send_card_falls_back_to_text_without_markdown(monkeypatch):
    import feishu_codex_bridge.feishu as feishu_mod

    send_text_calls = []
    monkeypatch.setattr(feishu_mod, "send_text",
                        lambda client, chat_id, text: send_text_calls.append((chat_id, text)))
    send_card(object(), "oc_1", "简单的一句话")
    assert send_text_calls == [("oc_1", "简单的一句话")]


def test_extract_text_strips_mention():
    event = make_event('<at user_id="ou_test"></at> 帮我查一下路由器状态')
    assert extract_text(event) == "帮我查一下路由器状态"


def test_extract_text_plain():
    event = make_event("查询系统状态")
    assert extract_text(event) == "查询系统状态"


def test_extract_text_empty():
    event = make_event("   ")
    assert extract_text(event) == ""


def make_post_event(content: dict, message_type: str = "post"):
    return P2ImMessageReceiveV1(
        {
            "event": {
                "sender": {"sender_id": {"open_id": "ou_test"}},
                "message": {
                    "message_id": "om_test",
                    "chat_id": "oc_test",
                    "chat_type": "p2p",
                    "message_type": message_type,
                    "content": json.dumps(content, ensure_ascii=False),
                },
            }
        }
    )


def test_extract_text_post_real_payload():
    """真实案例（2026-10-31 09:43 丢消息）：飞书把带编号的输入转成了 post。"""
    event = make_post_event({
        "title": "",
        "content": [[
            {"tag": "text", "text": "1. ", "style": []},
            {"tag": "text", "text": "已经配置了 2.已验证过 3.写吧 4.在forti 已实现了单方向策略，你可以看策略", "style": []},
        ]],
    })
    assert extract_text(event) == "1. 已经配置了 2.已验证过 3.写吧 4.在forti 已实现了单方向策略，你可以看策略"


def test_extract_text_post_multi_paragraph_drops_at_and_img():
    event = make_post_event({
        "title": "巡检结果",
        "content": [
            [{"tag": "at", "user_id": "ou_bot"}, {"tag": "text", "text": "第一段"}],
            [{"tag": "text", "text": "第二段"}, {"tag": "img", "image_key": "img_x"}],
            [{"tag": "a", "href": "https://example.com", "text": "链接文字"}],
        ],
    })
    assert extract_text(event) == "巡检结果\n第一段\n第二段\n链接文字"


def test_extract_text_image_returns_empty():
    event = make_post_event({"image_key": "img_v3_abc"}, message_type="image")
    assert extract_text(event) == ""


def test_is_allowed_whitelisted_user():
    event = make_event("x", open_id="ou_owner")
    config = {"allowed_open_ids": ["ou_owner"], "allowed_chat_ids": []}
    assert is_allowed(event, config) is True


def test_is_allowed_rejects_unknown_user():
    event = make_event("x", open_id="ou_stranger")
    config = {"allowed_open_ids": ["ou_owner"], "allowed_chat_ids": []}
    assert is_allowed(event, config) is False


def test_is_allowed_whitelisted_chat():
    event = make_event("x", open_id="ou_stranger", chat_id="oc_family")
    config = {"allowed_open_ids": [], "allowed_chat_ids": ["oc_family"]}
    assert is_allowed(event, config) is True


def test_is_allowed_empty_lists_allows_everyone():
    event = make_event("x", open_id="ou_stranger")
    config = {"allowed_open_ids": [], "allowed_chat_ids": []}
    assert is_allowed(event, config) is True


def test_handle_empty_prompt_sends_hint(monkeypatch):
    """空内容不再静默丢弃：回一条提示，且不触发后端执行。"""
    import feishu_codex_bridge.bridge as bridge_mod
    from feishu_codex_bridge.bridge import handle_message

    sent = []
    called = []
    monkeypatch.setattr(bridge_mod, "send_text",
                        lambda client, chat_id, text: sent.append(text))
    monkeypatch.setattr(bridge_mod, "run_task",
                        lambda *a, **k: called.append(1) or "不该执行")

    event = make_event("  ")
    handle_message(event, {"dsh_bin": "", "workdir": ""}, object())
    assert len(sent) == 1
    assert "没有可读文字" in sent[0]
    assert called == []


def test_mark_processed_deduplicates():
    from feishu_codex_bridge.bridge import _mark_processed, _processed_messages

    _processed_messages.clear()
    assert _mark_processed("om_dup") is False
    assert _mark_processed("om_dup") is True
    assert _mark_processed("om_other") is False


def test_handle_commands_clear_acknowledges_shared_session_mode():
    from feishu_codex_bridge.backend import get_backend
    from feishu_codex_bridge.bridge import handle_commands

    backend = get_backend({})
    reply = handle_commands("新会话", backend)
    assert "全新上下文" in reply
    reply = handle_commands("退出会话", backend)
    assert "全新上下文" in reply
    assert handle_commands("查看会话", backend) is None
    assert handle_commands("查询系统状态", backend) is None


def test_list_recent_sessions_reads_files(tmp_path, monkeypatch):
    from feishu_codex_bridge.sessions import latest_session_id, list_recent_sessions

    home = tmp_path / "codex"
    session_dir = home / "sessions" / "2026" / "08" / "09"
    session_dir.mkdir(parents=True)
    path = session_dir / "rollout-2026-08-09T13-56-04-019fe517-b8c1-7ec0-bde7-d043fd72cddd.jsonl"
    path.write_text(
        json.dumps(
            {"type": "session_meta", "payload": {"session_id": "019fe517-b8c1-7ec0-bde7-d043fd72cddd"}}
        )
        + "\n"
        + json.dumps(
            {"type": "event_msg", "payload": {"type": "user_message", "message": "查询系统状态"}}
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_HOME", str(home))
    items = list_recent_sessions(5)
    assert len(items) == 1
    assert items[0]["id"] == "019fe517-b8c1-7ec0-bde7-d043fd72cddd"
    assert items[0]["title"] == "查询系统状态"

    exec_path = session_dir / "rollout-2026-08-09T14-00-07-019fe51b-6d58-7af2-bda8-0e385e0ec668.jsonl"
    exec_path.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {
                    "session_id": "019fe51b-6d58-7af2-bda8-0e385e0ec668",
                    "source": "exec",
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    before_exec = exec_path.stat().st_mtime

    dup_path = session_dir / "rollout-2026-08-09T14-05-00-019fe517-b8c1-7ec0-bde7-d043fd72cddd.jsonl"
    dup_path.write_text(
        json.dumps(
            {"type": "session_meta", "payload": {"session_id": "019fe517-b8c1-7ec0-bde7-d043fd72cddd"}}
        )
        + "\n"
        + json.dumps(
            {"type": "event_msg", "payload": {"type": "user_message", "message": "最新标题"}}
        )
        + "\n",
        encoding="utf-8",
    )
    dup_ids = [item["id"] for item in list_recent_sessions(5)]
    assert len(dup_ids) == len(set(dup_ids))

    assert all(item["id"] != "019fe51b-6d58-7af2-bda8-0e385e0ec668" for item in list_recent_sessions(5))
    assert latest_session_id(after=before_exec) == "019fe517-b8c1-7ec0-bde7-d043fd72cddd"
    assert latest_session_id() == "019fe517-b8c1-7ec0-bde7-d043fd72cddd"


def test_register_in_desktop_index(tmp_path, monkeypatch):
    from feishu_codex_bridge.sessions import register_in_desktop_index

    home = tmp_path / "codex"
    home.mkdir()
    index = home / "session_index.jsonl"
    index.write_text(
        json.dumps({"id": "019f-old", "thread_name": "旧会话", "updated_at": "2026-08-09T00:00:00Z"})
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_HOME", str(home))

    assert register_in_desktop_index("019f-new", "新会话的第一条消息") is True
    assert register_in_desktop_index("019f-new", "再次登记") is False
    lines = index.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[1])["id"] == "019f-new"
    assert json.loads(lines[1])["thread_name"] == "新会话的第一条消息"


def test_remember_chat_persists(tmp_path, monkeypatch):
    from feishu_codex_bridge import bridge
    from feishu_codex_bridge.bridge import _load_last_chat_id, _remember_chat

    monkeypatch.setattr("feishu_codex_bridge.bridge._STATE_FILE", tmp_path / "state.json")
    _remember_chat("oc_test_123")
    assert (tmp_path / "state.json").read_text(encoding="utf-8") == '{"last_chat_id": "oc_test_123"}'
    assert _load_last_chat_id() == "oc_test_123"


def test_notify_connection_short_downtime(monkeypatch):
    from feishu_codex_bridge import bridge

    sent = []
    monkeypatch.setattr(bridge, "_send_notice", lambda client, text: sent.append(text))
    monkeypatch.setattr(bridge, "_drop_started_at", __import__("time").monotonic() - 5)
    bridge._notify_connection(None)
    assert sent == []


def test_notify_connection_long_downtime(monkeypatch):
    from feishu_codex_bridge import bridge

    sent = []
    monkeypatch.setattr(bridge, "_send_notice", lambda client, text: sent.append(text))
    monkeypatch.setattr(bridge, "_drop_started_at", __import__("time").monotonic() - 125)
    bridge._notify_connection(None)
    assert len(sent) == 1
    assert "125" in sent[0]


def test_warn_if_still_down_sends_once(monkeypatch):
    from feishu_codex_bridge import bridge

    sent = []
    monkeypatch.setattr(bridge, "_send_notice", lambda client, text: sent.append(text))
    monkeypatch.setattr(bridge, "_LONG_DISCONNECT_WARN_SEC", 0.05)
    monkeypatch.setattr(bridge, "_reconnecting", True)
    monkeypatch.setattr(bridge, "_warned_long_disconnect", False)

    import threading
    t = threading.Thread(target=bridge._warn_if_still_down, args=(None,))
    t.start()
    t.join(timeout=2)
    assert len(sent) == 1
    assert "1 分钟" in sent[0]
    assert bridge._warned_long_disconnect is True

    # 已提醒过就不再重复发
    t2 = threading.Thread(target=bridge._warn_if_still_down, args=(None,))
    t2.start()
    t2.join(timeout=2)
    assert len(sent) == 1


def test_shared_session_roundtrip(tmp_path, monkeypatch):
    """共用会话 id：同一后端稳定复用；「新会话」轮换 id（不删文件）。"""
    import feishu_codex_bridge.bridge as bridge_mod
    from feishu_codex_bridge.backend import get_backend

    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", tmp_path / ".feishu_sessions.json")
    claude = get_backend({"backend": "claude"})

    sid1 = bridge_mod._shared_session_id(claude)
    sid2 = bridge_mod._shared_session_id(claude)
    assert sid1 == sid2  # 共用会话稳定复用
    assert claude.looks_like(sid1)  # claude 会话 id 是合法 UUID

    bridge_mod._reset_shared_session(claude)
    sid3 = bridge_mod._shared_session_id(claude)
    assert sid3 != sid1  # 重置后轮换到全新 id

    # 重置只动映射、不删会话文件；映射为新版分区格式
    data = json.loads((tmp_path / ".feishu_sessions.json").read_text(encoding="utf-8"))
    assert set(data.keys()) == {"sessions"}
    assert set(data["sessions"].keys()) == {"claude"}


def test_shared_session_idle_rotation(tmp_path, monkeypatch):
    """空闲超过阈值自动轮换新会话（会话结束）；未超时沿用同一会话。"""
    import feishu_codex_bridge.bridge as bridge_mod
    from feishu_codex_bridge.backend import get_backend

    map_file = tmp_path / ".feishu_sessions.json"
    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", map_file)
    backend = get_backend({"backend": "claude"})

    sid1 = bridge_mod._shared_session_id(backend, idle_timeout_sec=600)
    sid2 = bridge_mod._shared_session_id(backend, idle_timeout_sec=600)  # 马上又来一条
    assert sid2 == sid1  # 未超时沿用

    # 把 active_at 拨到 10 分钟前 → 应轮换新会话
    data = json.loads(map_file.read_text(encoding="utf-8"))
    data["sessions"]["claude"]["active_at"] = time.time() - 601
    map_file.write_text(json.dumps(data), encoding="utf-8")
    sid3 = bridge_mod._shared_session_id(backend, idle_timeout_sec=600)
    assert sid3 != sid1  # 空闲超时自动开启新会话

    # 不传 idle_timeout 永不因空闲轮换
    data = json.loads(map_file.read_text(encoding="utf-8"))
    data["sessions"]["claude"]["active_at"] = time.time() - 999999
    map_file.write_text(json.dumps(data), encoding="utf-8")
    sid4 = bridge_mod._shared_session_id(backend)
    assert sid4 == sid3


def test_session_map_migrates_legacy_flat_format(tmp_path, monkeypatch):
    """旧 flat 格式自动迁移：旧 dsh 会话指针保留到 dsh 分区，不丢上下文。"""
    import feishu_codex_bridge.bridge as bridge_mod
    from feishu_codex_bridge.backend import get_backend

    map_file = tmp_path / ".feishu_sessions.json"
    map_file.write_text(
        json.dumps({"shared": "session-feishu-abc12345", "shared_active_at": 123.0}),
        encoding="utf-8",
    )
    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", map_file)

    claude = get_backend({"backend": "claude"})
    sid = bridge_mod._shared_session_id(claude)
    assert claude.looks_like(sid)  # claude 分区新建 UUID

    data = json.loads(map_file.read_text(encoding="utf-8"))
    assert data["sessions"]["dsh"]["id"] == "session-feishu-abc12345"
    assert data["sessions"]["claude"]["id"] == sid


def test_session_map_backends_isolated(tmp_path, monkeypatch):
    """两个后端各存各的会话 id；重置/轮换互不影响。"""
    import feishu_codex_bridge.bridge as bridge_mod
    from feishu_codex_bridge.backend import get_backend

    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", tmp_path / ".feishu_sessions.json")
    claude = get_backend({"backend": "claude"})
    dsh = get_backend({"backend": "dsh"})

    c1 = bridge_mod._shared_session_id(claude)
    d1 = bridge_mod._shared_session_id(dsh)
    assert d1.startswith("session-feishu-")
    assert c1 != d1

    bridge_mod._reset_shared_session(claude)
    assert bridge_mod._shared_session_id(dsh) == d1  # dsh 分区不受 claude 重置影响
    assert bridge_mod._shared_session_id(claude) != c1


def test_handle_message_dispatches_to_backend(monkeypatch):
    """handle_message 按 backend 分派 run_task，并用动态标题发卡片。"""
    import feishu_codex_bridge.bridge as bridge_mod
    from feishu_codex_bridge.bridge import handle_message

    calls = {}

    def fake_run_task(backend, config, prompt, **kwargs):
        calls.update(backend=backend, config=config, prompt=prompt, **kwargs)
        return "结果文本"

    sent_texts = []
    cards = []
    monkeypatch.setattr(bridge_mod, "run_task", fake_run_task)
    monkeypatch.setattr(
        bridge_mod, "send_text", lambda client, chat_id, text: sent_texts.append(text)
    )
    monkeypatch.setattr(
        bridge_mod,
        "send_card",
        lambda client, chat_id, text, title=None, **kwargs: cards.append((text, title)),
    )

    config = {
        "backend": "claude",
        "workdir": "/tmp/x",
        "allowed_open_ids": ["ou_test"],
        "task_timeout_sec": 42,
        "progress_interval_sec": 3,
    }
    handle_message(make_event("你好"), config, object())

    assert calls["backend"].name == "claude"
    assert calls["prompt"] == "你好"
    assert calls["workdir"] == "/tmp/x"
    assert calls["timeout"] == 42
    assert calls["progress_interval"] == 3
    assert calls["session_id"]  # 固定会话 id 已生成
    assert sent_texts == []  # 默认不再发送纯文本“收到指令”刷屏
    assert cards and cards[0][0] == "结果文本"
    assert cards[0][1] == "🤖 Claude 执行结果"


def test_handle_message_truncates_ack_preview(monkeypatch):
    """兼容模式（关闭流式与 Reaction）确认提示里的用户消息预览最多显示 20 个字符。"""
    import feishu_codex_bridge.bridge as bridge_mod

    sent_texts = []
    monkeypatch.setattr(bridge_mod, "run_task", lambda *a, **kw: "结果")
    monkeypatch.setattr(
        bridge_mod, "send_text", lambda client, chat_id, text: sent_texts.append(text)
    )
    monkeypatch.setattr(
        bridge_mod, "send_card", lambda client, chat_id, text, **kw: None
    )
    config = {
        "backend": "claude",
        "workdir": "/tmp/x",
        "allowed_open_ids": ["ou_test"],
        "streaming_enabled": False,
        "enable_reactions": False,
    }
    long_text = "这是一条非常非常长的指令，需要在确认消息里被截断显示" * 10
    bridge_mod.handle_message(make_event(long_text), config, object())

    ack = next(t for t in sent_texts if "开始处理" in t)
    preview = ack.split("\n", 1)[1]
    assert len(preview) <= 20
    assert preview.endswith("…")


def test_single_instance_guard(tmp_path, monkeypatch):
    """flock 单实例保护：占用锁后第二次获取失败（拒绝重复启动）。"""
    import feishu_codex_bridge.bridge as bridge_mod

    pid_file = tmp_path / ".bridge.pid"
    monkeypatch.setattr(bridge_mod, "_PID_FILE", pid_file)
    bridge_mod._PID_LOCK_FH = None

    # 第一次获取成功，锁随进程持有
    bridge_mod._acquire_single_instance()
    assert pid_file.read_text(encoding="utf-8").strip() == str(os.getpid())

    # 锁仍被持有 → 第二次拒绝
    with pytest.raises(SystemExit):
        bridge_mod._acquire_single_instance()


def test_before_restores_session_after_reset(tmp_path, monkeypatch):
    """发送 /new 后直接发 /before，可立即切回上一个会话；连续 /new 不丢历史。"""
    import feishu_codex_bridge.bridge as bridge_mod
    from feishu_codex_bridge.backend import get_backend

    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", tmp_path / ".feishu_sessions.json")
    dsh = get_backend({"backend": "dsh"})

    sid1 = bridge_mod._shared_session_id(dsh, title="第一轮讨论路由器")
    assert bridge_mod.handle_commands("/new", dsh) == "🆕 已开启新会话：下次对话将使用全新上下文。"
    # 连续两次 /new 不应破坏已保存的历史
    assert bridge_mod.handle_commands("/new", dsh) == "🆕 已开启新会话：下次对话将使用全新上下文。"

    reply = bridge_mod.handle_commands("/before", dsh)
    assert "已切回上一个会话" in reply
    assert sid1 in reply
    assert "第一轮讨论路由器" in reply
    assert bridge_mod._shared_session_id(dsh) == sid1


def test_before_cycles_up_to_ten_previous_sessions_in_time_order(tmp_path, monkeypatch):
    """按时间顺序最多保留前 10 个历史会话，连续 /before 循环切换且不破坏原始时间顺序。"""
    import feishu_codex_bridge.bridge as bridge_mod
    from feishu_codex_bridge.backend import get_backend

    map_file = tmp_path / ".feishu_sessions.json"
    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", map_file)
    claude = get_backend({"backend": "claude"})

    # 没有任何历史时直接 /before
    assert "没有可切换的上一个会话记录" in bridge_mod.handle_commands("/before", claude)

    # 依次建立 12 个会话（时间戳递增）
    now = 1_700_000_000.0
    monkeypatch.setattr(bridge_mod.time, "time", lambda: now)
    sids = []
    for idx in range(1, 13):
        now += 60.0
        sid = bridge_mod._shared_session_id(claude, title=f"会话{idx}")
        sids.append(sid)
        if idx < 12:
            bridge_mod._reset_shared_session(claude)

    assert len(set(sids)) == 12
    s1, s2, s3, s4, s5, s6, s7, s8, s9, s10, s11, s12 = sids

    # 当前为 S12，previous 按时间由新到旧保留前 10 个 [S11..S2]，最旧的 S1 被淘汰
    saved = json.loads(map_file.read_text(encoding="utf-8"))["sessions"]["claude"]
    assert "history" not in saved
    assert saved["id"] == s12
    assert [item["id"] for item in saved["previous"]] == [
        s11, s10, s9, s8, s7, s6, s5, s4, s3, s2
    ]

    # 连续按「上一会话」：S11(2/11) -> ... -> S2(11/11) -> S12(1/11) -> S11(2/11)
    expected_cycle = [
        ("/Before", s11, "会话11", "2/11"),
        ("上一个会话", s10, "会话10", "3/11"),
        ("上一会话", s9, "会话9", "4/11"),
        ("/before", s8, "会话8", "5/11"),
        ("/before", s7, "会话7", "6/11"),
        ("/before", s6, "会话6", "7/11"),
        ("/before", s5, "会话5", "8/11"),
        ("/before", s4, "会话4", "9/11"),
        ("/before", s3, "会话3", "10/11"),
        ("/before", s2, "会话2", "11/11"),
        ("/before", s12, "会话12", "1/11"),
        ("/before", s11, "会话11", "2/11"),
    ]
    for cmd, exp_sid, exp_title, exp_pos in expected_cycle:
        now += 5.0
        reply = bridge_mod.handle_commands(cmd, claude)
        assert f"已切回上一个会话（{exp_pos}）" in reply
        assert exp_title in reply
        cur = json.loads(map_file.read_text(encoding="utf-8"))["sessions"]["claude"]
        assert cur["id"] == exp_sid

    # 在当前 S11 下发新消息后，S11 成为最新活跃会话，previous 自动恢复按时间由新到旧排序
    now += 60.0
    assert bridge_mod._shared_session_id(claude, title="继续聊会话11") == s11
    saved_after_chat = json.loads(map_file.read_text(encoding="utf-8"))["sessions"]["claude"]
    assert "switched_at" not in saved_after_chat
    assert [item["id"] for item in saved_after_chat["previous"]] == [
        s12, s10, s9, s8, s7, s6, s5, s4, s3, s2
    ]

    # 再次按 /before，优先切回最新其他会话 S12
    now += 5.0
    r_next = bridge_mod.handle_commands("/before", claude)
    assert "会话12" in r_next
    assert "2/11" in r_next


def test_session_title_locks_first_message_and_backfills_from_reply_when_placeholder(
    tmp_path, monkeypatch
):
    """同一会话锁定首条有效文字作为摘要不被后续覆盖；首轮纯附件占位时用回复标题或后续文字补填。"""
    import feishu_codex_bridge.bridge as bridge_mod
    from feishu_codex_bridge.backend import get_backend

    map_file = tmp_path / ".feishu_sessions.json"
    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", map_file)
    claude = get_backend({"backend": "claude"})

    # 1) 首轮有明确文字 → 后续追问与纯图片消息均不覆盖首句摘要
    s1 = bridge_mod._shared_session_id(claude, title="我阿姨的检测报告 看一下")
    assert bridge_mod._shared_session_id(claude, title="好的再看看") == s1
    assert bridge_mod._shared_session_id(claude, title="[图片 x1]") == s1
    bridge_mod._backfill_session_title(claude, "## 不应覆盖已有首句标题\n正文", session_id=s1)
    saved = json.loads(map_file.read_text(encoding="utf-8"))["sessions"]["claude"]
    assert saved["title"] == "我阿姨的检测报告 看一下"

    # 2) 新会话首轮为纯图片占位 → AI 回复带标题时自动补填摘要，且之后不被覆盖
    bridge_mod._reset_shared_session(claude)
    s2 = bridge_mod._shared_session_id(claude, title="[图片 x1]")
    assert s2 != s1
    bridge_mod._backfill_session_title(
        claude, "### 甲状腺彩超检测报告分析\n各项指标平稳。", session_id=s2
    )
    saved2 = json.loads(map_file.read_text(encoding="utf-8"))["sessions"]["claude"]
    assert saved2["title"] == "甲状腺彩超检测报告分析"
    assert bridge_mod._shared_session_id(claude, title="谢谢") == s2
    saved2_after = json.loads(map_file.read_text(encoding="utf-8"))["sessions"]["claude"]
    assert saved2_after["title"] == "甲状腺彩超检测报告分析"

    # 3) 首轮纯图片且回复为错误提示（不补填）→ 第二轮用户发文字时升级为有效摘要
    bridge_mod._reset_shared_session(claude)
    s3 = bridge_mod._shared_session_id(claude, title="[文件: report.pdf]")
    bridge_mod._backfill_session_title(claude, "❌ 执行失败：超时", session_id=s3)
    assert json.loads(map_file.read_text(encoding="utf-8"))["sessions"]["claude"]["title"] == "[文件: report.pdf]"
    assert bridge_mod._shared_session_id(claude, title="帮我总结这份体检 PDF") == s3
    assert json.loads(map_file.read_text(encoding="utf-8"))["sessions"]["claude"]["title"] == "帮我总结这份体检 PDF"

    # 4) 竞态保护：任务执行期间切到其他会话或重置，旧任务结束补填不会写错到当前会话
    bridge_mod._reset_shared_session(claude)
    s4 = bridge_mod._shared_session_id(claude, title="[图片 x1]")
    assert s4 != s3
    bridge_mod._backfill_session_title(
        claude, "### 旧会话回复标题", session_id=s3
    )
    assert json.loads(map_file.read_text(encoding="utf-8"))["sessions"]["claude"]["title"] == "[图片 x1]"
    bridge_mod._backfill_session_title(claude, "### 空 session_id 不应写入", session_id="")
    assert json.loads(map_file.read_text(encoding="utf-8"))["sessions"]["claude"]["title"] == "[图片 x1]"


def test_extract_reply_summary_preserves_normal_numbers_and_parentheses():
    """_extract_reply_summary 只去 Markdown 前缀与列表编号，不误删正常数字与括号开头。"""
    import feishu_codex_bridge.bridge as bridge_mod

    assert bridge_mod._extract_reply_summary("3 个要点：第一点很重要") == "3 个要点：第一点很重要"
    assert bridge_mod._extract_reply_summary("2026 年检查结果正常") == "2026 年检查结果正常"
    assert bridge_mod._extract_reply_summary("（一）检查结果汇总") == "（一）检查结果汇总"
    assert bridge_mod._extract_reply_summary("-3℃ 今日降温提醒") == "-3℃ 今日降温提醒"
    assert bridge_mod._extract_reply_summary("1. 检查结果汇总") == "检查结果汇总"
    assert bridge_mod._extract_reply_summary("2）注意事项说明") == "注意事项说明"
    assert bridge_mod._extract_reply_summary("> ### 3、**核心结论**：") == "核心结论"
    assert bridge_mod._extract_reply_summary("- 血常规指标正常") == "血常规指标正常"


def test_handle_message_sends_card_even_if_backfill_fails(tmp_path, monkeypatch):
    """_backfill_session_title 异常只记日志，不阻断结果卡片发送；agy 首轮回调后也能准确补填。"""
    import feishu_codex_bridge.bridge as bridge_mod

    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", tmp_path / ".feishu_sessions.json")
    monkeypatch.setattr(bridge_mod, "_STATE_FILE", tmp_path / ".bridge_state.json")

    cards = []
    monkeypatch.setattr(bridge_mod, "send_text", lambda *a, **k: None)
    monkeypatch.setattr(
        bridge_mod, "send_card", lambda client, chat_id, text, **kw: cards.append(text)
    )
    monkeypatch.setattr(bridge_mod, "run_task", lambda *a, **kw: "最终执行结果")
    monkeypatch.setattr(
        bridge_mod,
        "_backfill_session_title",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("模拟补填异常")),
    )

    config = {
        "backend": "claude",
        "workdir": str(tmp_path),
        "allowed_open_ids": ["ou_test"],
    }
    bridge_mod.handle_message(make_event("测试容错"), config, object())
    assert cards == ["最终执行结果"]


def test_before_cycles_ten_sessions_after_new_and_preserves_order_on_mid_cycle_new(
    tmp_path, monkeypatch
):
    """/new 后仅剩前 10 个历史会话可循环；切换中途再 /new 仍按真实时间保留最新 10 个。"""
    import feishu_codex_bridge.bridge as bridge_mod
    from feishu_codex_bridge.backend import get_backend

    map_file = tmp_path / ".feishu_sessions.json"
    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", map_file)
    claude = get_backend({"backend": "claude"})

    now = 1_700_000_000.0
    monkeypatch.setattr(bridge_mod.time, "time", lambda: now)
    sids = []
    for idx in range(1, 12):
        now += 60.0
        sids.append(bridge_mod._shared_session_id(claude, title=f"话题{idx}"))
        if idx < 11:
            bridge_mod._reset_shared_session(claude)

    s1, s2, s3, s4, s5, s6, s7, s8, s9, s10, s11 = sids

    # 切换中途停留在 S9，未发新消息直接点 /new：应按真实时间保留 [S11..S2]（淘汰最旧的 S1）
    now += 10.0
    bridge_mod.handle_commands("/before", claude)  # -> S10
    now += 10.0
    bridge_mod.handle_commands("/before", claude)  # -> S9
    now += 10.0
    bridge_mod._reset_shared_session(claude)

    saved = json.loads(map_file.read_text(encoding="utf-8"))["sessions"]["claude"]
    assert saved["id"] == ""
    assert [item["id"] for item in saved["previous"]] == [
        s11, s10, s9, s8, s7, s6, s5, s4, s3, s2
    ]

    # /new 之后连续按 /before：在 10 个历史会话之间循环 S11(1/10) -> ... -> S2(10/10) -> S11(1/10)
    expected = [
        (s11, "1/10"),
        (s10, "2/10"),
        (s9, "3/10"),
        (s8, "4/10"),
        (s7, "5/10"),
        (s6, "6/10"),
        (s5, "7/10"),
        (s4, "8/10"),
        (s3, "9/10"),
        (s2, "10/10"),
        (s11, "1/10"),
    ]
    for exp_sid, exp_pos in expected:
        now += 5.0
        reply = bridge_mod.handle_commands("/before", claude)
        assert f"（{exp_pos}）" in reply
        cur = json.loads(map_file.read_text(encoding="utf-8"))["sessions"]["claude"]
        assert cur["id"] == exp_sid


def test_before_migrates_legacy_single_previous_and_history_list(tmp_path, monkeypatch):
    """兼容旧版单条 previous 字典与旧版 history 列表格式，自动迁移为列表并按时间保留前 10 条。"""
    import feishu_codex_bridge.bridge as bridge_mod
    from feishu_codex_bridge.backend import get_backend

    map_file = tmp_path / ".feishu_sessions.json"
    s0 = "00000000-0000-4000-8000-000000000000"
    s1 = "11111111-1111-4111-8111-111111111111"
    s2 = "22222222-2222-4222-8222-222222222222"
    # 1) 旧版 history 列表（旧到新追加）
    map_file.write_text(
        json.dumps(
            {
                "sessions": {
                    "agy": {
                        "id": s2,
                        "active_at": 300.0,
                        "title": "当前会话",
                        "history": [
                            {"id": s0, "active_at": 100.0, "title": "更早会话"},
                            {"id": s1, "active_at": 200.0, "title": "上一个会话"},
                        ],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", map_file)
    agy = get_backend({"backend": "agy"})

    reply = bridge_mod.handle_commands("/before", agy)
    assert "上一个会话" in reply
    saved = json.loads(map_file.read_text(encoding="utf-8"))["sessions"]["agy"]
    assert "history" not in saved
    assert saved["id"] == s1
    assert [item["id"] for item in saved["previous"]] == [s0, s2]

    # 再按一次应切到 s0，而不是丢掉 s0
    reply2 = bridge_mod.handle_commands("/before", agy)
    assert "更早会话" in reply2
    assert json.loads(map_file.read_text(encoding="utf-8"))["sessions"]["agy"]["id"] == s0

    # 2) 旧版单条 dict 格式的 previous 也可无缝切换并升级为列表
    map_file.write_text(
        json.dumps(
            {
                "sessions": {
                    "agy": {
                        "id": s2,
                        "active_at": 300.0,
                        "title": "当前会话",
                        "previous": {
                            "id": s1,
                            "active_at": 200.0,
                            "title": "单条旧格式",
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    reply3 = bridge_mod.handle_commands("/before", agy)
    assert "单条旧格式" in reply3
    saved3 = json.loads(map_file.read_text(encoding="utf-8"))["sessions"]["agy"]
    assert saved3["id"] == s1
    assert isinstance(saved3["previous"], list)
    assert [item["id"] for item in saved3["previous"]] == [s2]


def test_before_after_idle_timeout_both_paths(tmp_path, monkeypatch):
    """空闲超时后的两种路径：超时后先发 /before 重新激活；超时后已开新会话再发 /before 切回旧会话。"""
    import feishu_codex_bridge.bridge as bridge_mod
    from feishu_codex_bridge.backend import get_backend

    map_file = tmp_path / ".feishu_sessions.json"
    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", map_file)
    claude = get_backend({"backend": "claude"})

    now = 1_700_000_000.0
    monkeypatch.setattr(bridge_mod.time, "time", lambda: now)

    s0 = bridge_mod._shared_session_id(claude, idle_timeout_sec=600, title="更早会话")
    bridge_mod._reset_shared_session(claude)
    now += 60.0
    s1 = bridge_mod._shared_session_id(claude, idle_timeout_sec=600, title="刚超时会话")

    # 路径 A：S1 已空闲超时但还没发新消息 → 发 /before 直接重新激活 S1
    now += 700.0
    r_reactivate = bridge_mod.handle_commands("/before", claude, idle_timeout_sec=600)
    assert "已重新激活" in r_reactivate
    assert "刚超时会话" in r_reactivate
    assert bridge_mod._shared_session_id(claude, idle_timeout_sec=600) == s1

    # 紧接着再发一次 /before（此时 S1 未超时）→ 退回到 S0
    now += 10.0
    r_prev = bridge_mod.handle_commands("/before", claude, idle_timeout_sec=600)
    assert "已切回上一个会话" in r_prev
    assert bridge_mod._shared_session_id(claude, idle_timeout_sec=600) == s0

    # 路径 B：S0 空闲超时后直接发消息自动轮换为 S2 → 再发 /before 按时间顺序依次切回 S0、S1
    now += 700.0
    s2 = bridge_mod._shared_session_id(claude, idle_timeout_sec=600, title="自动轮换新会话")
    assert s2 != s0
    now += 5.0
    r_back = bridge_mod.handle_commands("/before", claude, idle_timeout_sec=600)
    assert "已切回上一个会话" in r_back
    assert bridge_mod._shared_session_id(claude, idle_timeout_sec=600) == s0


def test_before_with_agy_callback_preserves_history(tmp_path, monkeypatch):
    """agy 后端首轮回传 conversation_id 时不覆盖 history 与 title，/before 可切回旧会话。"""
    import feishu_codex_bridge.bridge as bridge_mod
    from feishu_codex_bridge.backend import get_backend

    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", tmp_path / ".feishu_sessions.json")
    agy = get_backend({"backend": "agy"})

    cid1 = "11111111-1111-4111-8111-111111111111"
    cid2 = "22222222-2222-4222-8222-222222222222"

    # 首轮 agy：_shared_session_id 返回 ""，随后 _update_session_id 写入真实 UUID
    assert bridge_mod._shared_session_id(agy, title="拔牙咨询") == ""
    bridge_mod._update_session_id(agy, cid1)
    assert bridge_mod._shared_session_id(agy) == cid1

    # /new 后开第二轮 agy
    bridge_mod._reset_shared_session(agy)
    assert bridge_mod._shared_session_id(agy, title="新话题") == ""
    bridge_mod._update_session_id(agy, cid2)
    assert bridge_mod._shared_session_id(agy) == cid2

    # /before 切回 cid1
    reply = bridge_mod.handle_commands("/before", agy)
    assert "已切回上一个会话" in reply
    assert "拔牙咨询" in reply
    assert bridge_mod._shared_session_id(agy) == cid1


def test_handle_message_before_inline_prompt(tmp_path, monkeypatch):
    """/before <正文> 切回上一个会话并直接用剥离前缀后的正文续聊；无历史时不调用后端。"""
    import feishu_codex_bridge.bridge as bridge_mod
    from feishu_codex_bridge.backend import get_backend
    from feishu_codex_bridge.bridge import handle_message

    monkeypatch.setattr(bridge_mod, "_SESSION_MAP_FILE", tmp_path / ".feishu_sessions.json")
    claude = get_backend({"backend": "claude"})

    calls = []
    sent_texts = []
    cards = []

    def fake_run_task(backend, config, prompt, **kwargs):
        calls.append({"prompt": prompt, "session_id": kwargs.get("session_id")})
        return "续聊结果"

    monkeypatch.setattr(bridge_mod, "run_task", fake_run_task)
    monkeypatch.setattr(
        bridge_mod, "send_text", lambda client, chat_id, text: sent_texts.append(text)
    )
    monkeypatch.setattr(
        bridge_mod,
        "send_card",
        lambda client, chat_id, text, title=None, **kwargs: cards.append((text, title)),
    )

    config = {
        "backend": "claude",
        "workdir": str(tmp_path),
        "allowed_open_ids": ["ou_test"],
    }

    # 无历史时发 "/before 接着说"：不触发后端调用
    handle_message(make_event("/before 接着说"), config, object())
    assert calls == []
    assert any("没有可切换的上一个会话记录" in t for t in sent_texts)

    # 创建 S1 -> /new -> S2 -> 发 "/before 接着刚才的问题"
    s1 = bridge_mod._shared_session_id(claude, title="老话题")
    bridge_mod._reset_shared_session(claude)
    s2 = bridge_mod._shared_session_id(claude, title="临时话题")
    assert s2 != s1

    sent_texts.clear()
    handle_message(make_event("/before 接着刚才的问题"), config, object())
    assert len(calls) == 1
    assert calls[0]["session_id"] == s1
    assert calls[0]["prompt"] == "接着刚才的问题"
    assert any("已切回上一个会话" in t for t in sent_texts)
    assert cards and cards[0][0] == "续聊结果"
