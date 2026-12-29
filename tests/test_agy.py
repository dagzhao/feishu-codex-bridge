"""tests for Antigravity (agy) backend and CLI integration."""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from feishu_codex_bridge import agy
from feishu_codex_bridge.backend import BACKENDS, get_backend, run_task
from feishu_codex_bridge.config import get_config_path, get_instance_name, resolve_agy_bin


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
