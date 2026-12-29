"""tests for Antigravity (agy) backend and CLI integration."""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from feishu_codex_bridge import agy
from feishu_codex_bridge.backend import BACKENDS, get_backend, run_task
from feishu_codex_bridge.config import get_config_path, get_instance_name, resolve_agy_bin


@pytest.fixture(autouse=True)
def _reset_agy_cooldowns():
    agy.clear_model_cooldown()
    yield
    agy.clear_model_cooldown()


def test_agy_backend_registered():
    assert "agy" in BACKENDS
    backend = BACKENDS["agy"]
    assert backend.name == "agy"
    assert backend.label == "Antigravity"
    assert backend.bin_key == "agy_bin"
    assert backend.looks_like("c1065aa3-fc90-485d-a9c5-6de0990fefa9")
    assert not backend.looks_like("session-feishu-12345678")


def test_build_cmd():
    cmd = agy._build_cmd("agy", "hello", session_id="abc-123", model="gemini-3.8-flash", effort="high")
    assert cmd == [
        "agy",
        "--output-format",
        "json",
        "--conversation",
        "abc-123",
        "--model",
        "gemini-3.8-flash",
        "--effort",
        "high",
        "--dangerously-skip-permissions",
        "-p",
        "hello",
    ]


def test_parse_result_success():
    raw = json.dumps({
        "conversation_id": "test-uuid",
        "status": "SUCCESS",
        "response": "Here is the response",
        "duration_seconds": 1.23,
    })
    res = agy._parse_result(raw)
    assert res is not None
    assert res["conversation_id"] == "test-uuid"
    assert res["response"] == "Here is the response"


def test_parse_result_with_warnings():
    raw = "warning: conversation abc not found\n" + json.dumps({
        "conversation_id": "new-uuid",
        "status": "SUCCESS",
        "response": "Responded",
    })
    res = agy._parse_result(raw)
    assert res is not None
    assert res["conversation_id"] == "new-uuid"


def test_format_result():
    res = agy._format_result({"status": "SUCCESS", "response": "Done!"})
    assert res == "Done!"

    err = agy._format_result({"status": "ERROR", "response": "Something broke"})
    assert "❌ Antigravity 执行失败" in err


@patch.object(agy, "_run_once")
def test_run_agy_updates_session_id(mock_run):
    mock_run.return_value = (
        0,
        json.dumps({
            "conversation_id": "cid-999",
            "status": "SUCCESS",
            "response": "Hello world",
        }),
        "",
        False,
    )
    saved_cid = []
    text = agy.run_agy(
        "hi",
        "agy",
        "/tmp",
        300,
        on_session_id=lambda cid: saved_cid.append(cid),
    )
    assert text == "Hello world"
    assert saved_cid == ["cid-999"]


def test_instance_helpers():
    cfg_path = get_config_path(["--config", "config.agy.json"])
    assert cfg_path.name == "config.agy.json"

    instance = get_instance_name({}, cfg_path)
    assert instance == "agy"

    instance_explicit = get_instance_name({"instance": "custom"}, cfg_path)
    assert instance_explicit == "custom"


@patch.object(agy, "_run_once")
def test_run_agy_quota_error_retries_with_fallback_model(mock_run):
    """主模型返回 quota 错误时自动切换备用模型重试一次。"""
    models = []

    def fake_run(cmd, workdir, env, timeout):
        models.append(cmd[cmd.index("--model") + 1])
        if len(models) == 1:
            return (
                0,
                json.dumps({
                    "conversation_id": "cid-quota",
                    "status": "ERROR",
                    "response": "",
                    "error": "third-party quota reached: Claude and GPT models quota exhausted",
                }),
                "",
                False,
            )
        return (
            0,
            json.dumps({
                "conversation_id": "cid-quota",
                "status": "SUCCESS",
                "response": "fallback ok",
            }),
            "",
            False,
        )

    mock_run.side_effect = fake_run
    saved = []
    text = agy.run_agy(
        "hi",
        "agy",
        "/tmp",
        300,
        model="claude-sonnet-5-5-high",
        fallback_model="gemini-4-neon-high",
        on_session_id=saved.append,
    )
    assert text == "fallback ok"
    assert models == ["claude-sonnet-5-5-high", "gemini-4-neon-high"]
    assert saved == ["cid-quota"]


@patch.object(agy, "_run_once")
def test_run_agy_non_quota_error_does_not_fallback(mock_run):
    """普通错误不应触发跨模型重试，避免重复执行任务。"""
    mock_run.return_value = (
        0,
        json.dumps({
            "conversation_id": "cid-err",
            "status": "ERROR",
            "response": "",
            "error": "invalid request: prompt rejected",
        }),
        "",
        False,
    )
    text = agy.run_agy(
        "hi",
        "agy",
        "/tmp",
        300,
        model="claude-sonnet-5-5-high",
        fallback_model="gemini-4-neon-high",
    )
    assert "Antigravity 执行失败" in text
    assert mock_run.call_count == 1


def test_run_agy_stream_quota_error_retries_with_fallback_model():
    """流式模式同样在 quota 错误时切换备用模型一次，并推送状态提示。"""
    calls = []
    events = []

    def fake_stream(cmd, workdir, env, timeout, **kwargs):
        calls.append(cmd[cmd.index("--model") + 1])
        if len(calls) == 1:
            return (
                0,
                {
                    "conversation_id": "cid-stream",
                    "status": "ERROR",
                    "response": "",
                    "error": "resource exhausted: quota limit reached",
                },
                "",
                "",
                False,
                False,
            )
        return (
            0,
            {
                "conversation_id": "cid-stream",
                "status": "SUCCESS",
                "response": "stream fallback ok",
            },
            "",
            "",
            False,
            False,
        )

    with patch.object(agy, "_run_stream", side_effect=fake_stream):
        text = agy.run_agy(
            "hi",
            "agy",
            "/tmp",
            300,
            model="claude-sonnet-5-5-high",
            fallback_model="gemini-4-neon-high",
            on_event=events.append,
        )
    assert text == "stream fallback ok"
    assert calls == ["claude-sonnet-5-5-high", "gemini-4-neon-high"]
    assert any(
        ev.get("type") == "status" and "自动切换" in ev.get("message", "")
        for ev in events
    )


def test_backend_passes_agy_fallback_model_from_config(monkeypatch):
    captured = {}

    def fake_run(prompt, bin_path, workdir, timeout, **kwargs):
        captured.update(kwargs)
        return "ok"

    monkeypatch.setattr(BACKENDS["agy"], "run", fake_run)
    out = run_task(
        BACKENDS["agy"],
        {
            "backend": "agy",
            "agy_model": "claude-sonnet-5-5-high",
            "agy_fallback_model": "gemini-4-neon-high",
        },
        "hi",
        workdir="/tmp",
        timeout=30,
    )
    assert out == "ok"
    assert captured["model"] == "claude-sonnet-5-5-high"
    assert captured["fallback_model"] == "gemini-4-neon-high"


def test_quota_regex_not_too_broad():
    from feishu_codex_bridge.agy import _is_quota_error

    assert _is_quota_error("429 Too Many Requests")
    assert _is_quota_error("RESOURCE_EXHAUSTED: quota exceeded")
    assert _is_quota_error("no capacity available for model")
    assert not _is_quota_error("file /tmp/x4290.txt not found")
    assert not _is_quota_error("increase capacity of the buffer")


def test_parse_reset_seconds_and_cooldown_cap():
    assert agy._parse_reset_seconds("Resets in 4h16m31s.") == 4 * 3600 + 16 * 60 + 31
    assert agy._parse_reset_seconds("Resets in 5d 6h") == 5 * 86400 + 6 * 3600
    assert agy._parse_reset_seconds("no reset info") is None

    # 5 小时限额：精准等待 +30s 缓冲
    sec_5h = agy.mark_model_cooldown("claude-sonnet-5-5-high", "Resets in 2h10m.")
    assert sec_5h == 2 * 3600 + 10 * 60 + 30

    # 周限额（5天）：封顶 24 小时，确保每天最多试探一次
    sec_week = agy.mark_model_cooldown("claude-sonnet-5-5-high", "Resets in 5d 6h.")
    assert sec_week == agy._MAX_COOLDOWN_SEC

    # 无重置时间：默认 10 分钟
    sec_def = agy.mark_model_cooldown("claude-sonnet-5-5-high", "429 too many requests")
    assert sec_def == agy._DEFAULT_COOLDOWN_SEC


@patch.object(agy, "_run_once")
def test_cooldown_skips_primary_on_next_call_and_recovers_after_usage(mock_run):
    """主模型触发 quota 后，后续调用直接跳过主模型走备用；查配额恢复后立刻解锁。"""
    seen_models = []

    def fake_run(cmd, workdir, env, timeout):
        m = cmd[cmd.index("--model") + 1]
        seen_models.append(m)
        if m == "claude-sonnet-5-5-high" and len(seen_models) == 1:
            return (
                0,
                json.dumps({
                    "conversation_id": "cid-cd",
                    "status": "ERROR",
                    "error": "5-hour third-party usage limit reached. Resets in 3h20m.",
                }),
                "",
                False,
            )
        return (
            0,
            json.dumps({"conversation_id": "cid-cd", "status": "SUCCESS", "response": f"ok:{m}"}),
            "",
            False,
        )

    mock_run.side_effect = fake_run

    # 第 1 次：先试 Claude 撞墙 -> 记冷却 -> 切 Gemini
    r1 = agy.run_agy("q1", "agy", "/tmp", 60, model="claude-sonnet-5-5-high", fallback_model="gemini-4-neon-high")
    assert r1 == "ok:gemini-4-neon-high"
    assert seen_models == ["claude-sonnet-5-5-high", "gemini-4-neon-high"]

    # 第 2 次（冷却期内）：不再白撞 Claude，直接走 Gemini
    r2 = agy.run_agy("q2", "agy", "/tmp", 60, model="claude-sonnet-5-5-high", fallback_model="gemini-4-neon-high")
    assert r2 == "ok:gemini-4-neon-high"
    assert seen_models == ["claude-sonnet-5-5-high", "gemini-4-neon-high", "gemini-4-neon-high"]

    # 查配额发现 Claude 桶全部 >0：自动解除冷却
    note = agy.sync_cooldown_from_usage(
        {
            "status": "SUCCESS",
            "command": {
                "data": {
                    "groups": [
                        {
                            "name": "Claude and GPT models",
                            "buckets": [
                                {"window": "5h", "remaining_fraction": 0.8},
                                {"window": "weekly", "remaining_fraction": 0.5},
                            ],
                        }
                    ]
                }
            },
        },
        "claude-sonnet-5-5-high",
    )
    assert "解除冷却" in note
    assert agy.get_model_cooldown_remaining("claude-sonnet-5-5-high") == 0.0

    # 第 3 次：立刻恢复优先用 Claude
    r3 = agy.run_agy("q3", "agy", "/tmp", 60, model="claude-sonnet-5-5-high", fallback_model="gemini-4-neon-high")
    assert r3 == "ok:claude-sonnet-5-5-high"
    assert seen_models[-1] == "claude-sonnet-5-5-high"


def test_direct_usage_command_in_bridge(monkeypatch):
    """飞书发「配额」在 agy 与 dsh 后端均直通查询，不进入大模型。"""
    from feishu_codex_bridge import bridge as bridge_mod
    from feishu_codex_bridge import direct_commands as dc_mod

    calls = []

    def fake_usage(agy_bin, *, primary_model=None, timeout=25.0):
        calls.append({"bin": agy_bin, "model": primary_model})
        return "**Antigravity 剩余配额**\nOK"

    monkeypatch.setattr(dc_mod, "query_usage_direct", fake_usage)
    monkeypatch.setattr(dc_mod, "resolve_agy_bin", lambda cfg_bin=None: cfg_bin or "/fallback/agy")

    reply_agy = bridge_mod.handle_commands(
        "配额",
        BACKENDS["agy"],
        config={"agy_bin": "/opt/agy", "agy_model": "claude-sonnet-5-5-high"},
    )
    assert reply_agy and "Antigravity 剩余配额" in reply_agy

    reply_dsh = bridge_mod.handle_commands("配额", BACKENDS["dsh"], config={})
    assert reply_dsh and "Antigravity 剩余配额" in reply_dsh
    assert calls == [
        {"bin": "/opt/agy", "model": "claude-sonnet-5-5-high"},
        {"bin": "/fallback/agy", "model": None},
    ]
