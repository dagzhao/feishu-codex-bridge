import stat

from feishu_codex_bridge.dsh import run_dsh


def _fake_dsh(tmp_path, script: str) -> str:
    path = tmp_path / "fake-dsh"
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def test_run_dsh_returns_stdout_text(tmp_path):
    script = """#!/bin/sh
echo '这是 DSH 的最终答复'
"""
    result = run_dsh(
        "测试任务",
        _fake_dsh(tmp_path, script),
        str(tmp_path),
        timeout=30,
    )
    assert result == "这是 DSH 的最终答复"


def test_run_dsh_passes_permission_mode_env(tmp_path):
    script = """#!/bin/sh
echo "mode=$DSH_PERMISSION_MODE"
"""
    result = run_dsh(
        "测试任务",
        _fake_dsh(tmp_path, script),
        str(tmp_path),
        timeout=30,
        permission_mode="danger-full-access",
    )
    assert result == "mode=danger-full-access"


def test_run_dsh_unset_permission_mode_without_arg(tmp_path):
    script = """#!/bin/sh
echo "mode=${DSH_PERMISSION_MODE:-unset}"
"""
    result = run_dsh(
        "测试任务",
        _fake_dsh(tmp_path, script),
        str(tmp_path),
        timeout=30,
    )
    assert result == "mode=unset"


def test_run_dsh_sends_start_progress(tmp_path):
    script = """#!/bin/sh
sleep 0.2
echo '完成'
"""
    progress = []
    result = run_dsh(
        "测试任务",
        _fake_dsh(tmp_path, script),
        str(tmp_path),
        timeout=30,
        on_progress=progress.append,
        progress_interval=0,
    )
    assert result == "完成"
    assert any("DSH 正在处理" in text for text in progress)


def test_run_dsh_timeout_kills_process(tmp_path):
    script = """#!/bin/sh
sleep 30
"""
    result = run_dsh(
        "测试任务",
        _fake_dsh(tmp_path, script),
        str(tmp_path),
        timeout=1,
    )
    assert "超过 1 秒未完成" in result


def test_run_dsh_returns_error_without_output(tmp_path):
    script = """#!/bin/sh
echo 'oops' >&2
exit 2
"""
    result = run_dsh(
        "测试任务",
        _fake_dsh(tmp_path, script),
        str(tmp_path),
        timeout=30,
    )
    assert "退出码 2" in result and "oops" in result


def test_run_dsh_accepts_extra_kwargs_and_on_session_id(tmp_path):
    script = """#!/bin/sh
echo 'ok'
"""
    result = run_dsh(
        "测试任务",
        _fake_dsh(tmp_path, script),
        str(tmp_path),
        timeout=30,
        on_session_id=lambda sid: None,
        extra_arbitrary_arg=123,
    )
    assert result == "ok"


def test_run_dsh_preserves_markdown_indentation_and_blank_lines(tmp_path):
    """最终 stdout 必须完整保留代码块缩进和段落之间的空行。"""
    script = """#!/bin/sh
printf '第一段\\n\\n```python\\ndef foo():\\n    if True:\\n        return 1\\n```\\n\\n第二段\\n'
"""
    result = run_dsh("代码", _fake_dsh(tmp_path, script), str(tmp_path), timeout=30)
    assert result == "第一段\n\n```python\ndef foo():\n    if True:\n        return 1\n```\n\n第二段"


def test_run_dsh_cancel_preserves_streamed_stderr_text_delta(tmp_path):
    """中途手动取消时，必须保留已通过 stderr 流式输出的 text_delta 正文。"""
    import threading

    script = """#!/bin/sh
echo '__DSH_EVENT__:{"type":"text_delta","delta":"已流式输出的前半段内容"}' >&2
sleep 30
"""
    cancel = threading.Event()

    def on_ev(ev):
        if ev.get("type") == "text_delta":
            cancel.set()

    result = run_dsh(
        "慢任务",
        _fake_dsh(tmp_path, script),
        str(tmp_path),
        timeout=30,
        on_event=on_ev,
        cancel_event=cancel,
    )
    assert result.startswith("⏹")
    assert "已流式输出的前半段内容" in result


def test_run_dsh_timeout_preserves_streamed_stderr_text_delta(tmp_path):
    """超时终止时，同样保留超时前通过 stderr 流式输出的 text_delta 正文。"""
    script = """#!/bin/sh
echo '__DSH_EVENT__:{"type":"text_delta","delta":"超时前已生成的内容"}' >&2
sleep 30
"""
    result = run_dsh(
        "超时任务",
        _fake_dsh(tmp_path, script),
        str(tmp_path),
        timeout=1,
        on_event=lambda ev: None,
    )
    assert "超过 1 秒未完成" in result
    assert "超时前已生成的内容" in result


def test_run_dsh_slow_callback_does_not_duplicate_text_delta(tmp_path):
    """即使 stderr 事件回调较慢，stdout 也不会竞态重复发出同一段 text_delta。"""
    import time

    script = """#!/bin/sh
echo '__DSH_EVENT__:{"type":"text_delta","delta":"只发一次"}' >&2
echo '只发一次'
"""
    deltas = []

    def slow_on_ev(ev):
        if ev.get("type") == "text_delta":
            time.sleep(0.15)
            deltas.append(ev["delta"])

    result = run_dsh(
        "并发测试",
        _fake_dsh(tmp_path, script),
        str(tmp_path),
        timeout=30,
        on_event=slow_on_ev,
    )
    assert result == "只发一次"
    assert deltas == ["只发一次"]


def test_run_dsh_does_not_duplicate_when_stderr_join_times_out(tmp_path, monkeypatch):
    """当 stderr 线程因慢回调导致 join 超时仍在存活时，主线程绝不抢发 stdout 兜底导致重复正文。"""
    import threading
    import feishu_codex_bridge.dsh as dsh_mod

    gate = threading.Event()
    deltas = []

    script = """#!/bin/sh
echo '__DSH_EVENT__:{"type":"tool_start","tool":"bash","detail":"ls"}' >&2
echo '__DSH_EVENT__:{"type":"text_delta","delta":"完整正文"}' >&2
echo '完整正文'
"""

    def blocking_on_ev(ev):
        if ev.get("type") == "tool_start":
            gate.wait(timeout=3.0)
        elif ev.get("type") == "text_delta":
            deltas.append(ev["delta"])

    orig_join = threading.Thread.join

    def fast_join(self, timeout=None):
        # 模拟 join(2.0) 极快超时返回（stderr 线程仍存活）
        return orig_join(self, timeout=0.05)

    monkeypatch.setattr(threading.Thread, "join", fast_join)
    result = dsh_mod.run_dsh(
        "超时竞态测试",
        _fake_dsh(tmp_path, script),
        str(tmp_path),
        timeout=30,
        on_event=blocking_on_ev,
    )
    assert result == "完整正文"
    # 放行慢回调，验证仅由 stderr 推送一次，没有 stdout 重复补发
    gate.set()
    import time
    time.sleep(0.1)
    assert deltas == ["完整正文"]


def test_run_dsh_nonzero_exit_with_streamed_text_reports_error(tmp_path):
    """即使已有流式正文或 stdout 输出，只要进程非 0 退出就必须返回 ❌ 失败并保留部分内容。"""
    script = """#!/bin/sh
echo '__DSH_EVENT__:{"type":"text_delta","delta":"已经输出了一半"}' >&2
echo 'dsh: UPSTREAM_ERROR: connection reset' >&2
echo '已经输出了一半'
exit 2
"""
    result = run_dsh(
        "中途出错",
        _fake_dsh(tmp_path, script),
        str(tmp_path),
        timeout=30,
        on_event=lambda ev: None,
    )
    assert result.startswith("❌ DSH 执行失败（退出码 2）")
    assert "UPSTREAM_ERROR" in result
    assert "已经输出了一半" in result

