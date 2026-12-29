"""调用本机 Antigravity（agy CLI）headless 模式执行任务，把结果回传飞书。

- 普通模式：`agy --output-format json -p <prompt>`
- 流式模式：`agy --output-format stream-json -p <prompt>`，实时解析 NDJSON 事件
  （`init` / `step_update` 工具调用与文本增量 / `result`），支持中途 `cancel_event` 即时中止。

会话续聊：首轮或重置后无需传 `--conversation`（agy 自动生成新 conversation_id 并返回），
后续多轮消息通过 `--conversation <id>` 延续上下文；流式模式下在 `init` 事件即可拿到并
落盘 `conversation_id`，即使中途超时或停止也能保留上下文断点续跑。
"""

from collections import deque
import json
import logging
import os
import re
import subprocess
import threading
from pathlib import Path
from typing import Callable, Optional

from .proc import terminate_process_group

LOGGER = logging.getLogger("feishu_codex_bridge.agy")

_QUOTA_ERROR_RE = re.compile(
    r"(quota|rate[\s_-]*limit|too many requests|resource[\s_-]*exhausted|"
    r"usage limit|limit reached|out of (?:credits|quota)|insufficient.*(?:quota|credit)|"
    r"no capacity|capacity (?:exhausted|limit)|\b429\b|额度|配额|限额)",
    re.IGNORECASE,
)


def _is_quota_error(text: str) -> bool:
    """判断错误文本是否属于额度耗尽 / 限流 / 容量不足，可切换模型额度组重试。"""
    return bool(text and _QUOTA_ERROR_RE.search(text))

_PARAM_PREVIEW_KEYS = (
    "CommandLine",
    "Path",
    "TargetFile",
    "AbsolutePath",
    "query",
    "Query",
    "Pattern",
    "Url",
    "Description",
    "SearchPath",
    "DirectoryPath",
    "command",
    "file_path",
    "path",
)


def _extract_tool_detail(tool_info: object) -> str:
    """从 agy step_update.tool_info 里提取简洁可读的关键参数摘要。"""
    if not isinstance(tool_info, dict):
        return ""
    params = tool_info.get("parameters")
    if not isinstance(params, dict):
        return ""
    for key in _PARAM_PREVIEW_KEYS:
        val = params.get(key)
        if val:
            s = str(val).strip()
            if key in ("Path", "TargetFile", "AbsolutePath", "file_path", "path") and "/" in s:
                s = s.rsplit("/", 1)[-1]
            return s
    return ""


def _build_cmd(
    agy_bin: str,
    prompt: str,
    session_id: Optional[str] = None,
    *,
    permission_mode: Optional[str] = "bypassPermissions",
    model: Optional[str] = None,
    effort: Optional[str] = None,
    output_format: str = "json",
) -> list:
    """组装 agy 命令行；-p 后直接跟 prompt。"""
    cmd = [agy_bin, "--output-format", output_format]
    if session_id:
        cmd += ["--conversation", session_id]
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--effort", effort]
    if permission_mode == "bypassPermissions":
        cmd.append("--dangerously-skip-permissions")
    elif permission_mode:
        cmd += ["--mode", permission_mode]
    cmd += ["-p", prompt]
    return cmd


def _kill_process_group(proc: subprocess.Popen) -> None:
    """两段式优雅终止进程组：先 SIGTERM 等待收尾，超时再 SIGKILL 强杀。"""
    terminate_process_group(proc)


def _run_once(
    cmd: list, workdir: str, env: dict, timeout: float
) -> tuple[int, str, str, bool]:
    """跑一次 agy（非流式 JSON），返回 (returncode, stdout, stderr, timed_out)。"""
    proc = subprocess.Popen(
        cmd,
        cwd=workdir,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    state = {"timed_out": False}

    def _kill() -> None:
        if proc.poll() is None:
            state["timed_out"] = True
            _kill_process_group(proc)

    timer = threading.Timer(timeout, _kill)
    timer.daemon = True
    timer.start()
    try:
        out, err = proc.communicate()
    finally:
        timer.cancel()
    return proc.returncode, out, err, state["timed_out"]


def _emit(on_event: Optional[Callable[[dict], None]], ev: dict) -> None:
    if not on_event:
        return
    try:
        on_event(ev)
    except Exception:
        LOGGER.debug("on_event 回调异常", exc_info=True)


def _run_stream(
    cmd: list,
    workdir: str,
    env: dict,
    timeout: float,
    *,
    on_event: Optional[Callable[[dict], None]] = None,
    on_session_id: Optional[Callable[[str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> tuple[int, Optional[dict], str, str, bool, bool]:
    """跑一次 agy stream-json，实时推送事件。

    返回 (returncode, result_data, partial_text, stderr_text, timed_out, cancelled)。
    """
    proc = subprocess.Popen(
        cmd,
        cwd=workdir,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        start_new_session=True,
    )
    stderr_chunks: deque[str] = deque(maxlen=200)

    def _drain_stderr() -> None:
        if proc.stderr is not None:
            for line in proc.stderr:
                stderr_chunks.append(line)

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    state = {"timed_out": False, "cancelled": False}
    done_ev = threading.Event()
    kill_lock = threading.Lock()
    killed = {"done": False}

    def _safe_terminate() -> None:
        with kill_lock:
            if killed["done"]:
                return
            killed["done"] = True
        _kill_process_group(proc)

    def _on_timeout() -> None:
        if proc.poll() is None and not state["cancelled"]:
            state["timed_out"] = True
            _safe_terminate()

    timer = threading.Timer(timeout, _on_timeout)
    timer.daemon = True
    timer.start()

    def _watch_cancel() -> None:
        if cancel_event is None:
            return
        while not done_ev.is_set():
            if cancel_event.wait(timeout=0.25):
                if proc.poll() is None:
                    state["cancelled"] = True
                    _safe_terminate()
                return

    cancel_thread: Optional[threading.Thread] = None
    if cancel_event is not None:
        cancel_thread = threading.Thread(target=_watch_cancel, daemon=True)
        cancel_thread.start()

    result_data: Optional[dict] = None
    partial_parts: list[str] = []
    raw_lines: deque[str] = deque(maxlen=20)
    saved_cid = False

    def _save_cid(cid_val: object) -> None:
        nonlocal saved_cid
        cid_str = str(cid_val or "").strip()
        if cid_str and not saved_cid and on_session_id:
            saved_cid = True
            try:
                on_session_id(cid_str)
            except Exception:
                LOGGER.exception("保存 Antigravity 会话 ID 失败")

    try:
        if proc.stdout is not None:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                raw_lines.append(line)
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue

                ev_name = ev.get("event")
                if ev_name == "init":
                    cid = ev.get("conversation_id")
                    _save_cid(cid)
                    _emit(on_event, {"type": "init", "session_id": cid or ""})
                elif ev_name == "step_update":
                    su = ev.get("step_update") or {}
                    if not isinstance(su, dict):
                        continue
                    _save_cid(su.get("conversation_id"))
                    st_type = su.get("step_type")
                    st_state = su.get("state")
                    if st_type == "tool":
                        tool_name = str(su.get("tool_name") or (su.get("tool_info") or {}).get("name") or "")
                        if st_state == "ACTIVE":
                            detail = _extract_tool_detail(su.get("tool_info"))
                            _emit(on_event, {"type": "tool_start", "tool": tool_name, "detail": detail})
                        elif st_state == "DONE":
                            _emit(
                                on_event,
                                {
                                    "type": "tool_done",
                                    "tool": tool_name,
                                    "duration": su.get("duration_seconds"),
                                },
                            )
                    elif st_type == "agent_response":
                        delta = su.get("text_delta")
                        if delta:
                            delta_str = str(delta)
                            partial_parts.append(delta_str)
                            _emit(on_event, {"type": "text_delta", "delta": delta_str})
                elif ev_name == "result":
                    res = ev.get("result")
                    if isinstance(res, dict):
                        result_data = res
                        _save_cid(res.get("conversation_id"))
                        _emit(
                            on_event,
                            {
                                "type": "result",
                                "duration": res.get("duration_seconds"),
                                "turns": res.get("num_turns"),
                            },
                        )
                elif "response" in ev or "status" in ev:
                    result_data = ev
                    _save_cid(ev.get("conversation_id"))
                if cancel_event is not None and cancel_event.is_set():
                    state["cancelled"] = True
                    _safe_terminate()
                    break
        proc.wait()
    finally:
        done_ev.set()
        timer.cancel()
        if cancel_thread is not None:
            cancel_thread.join(timeout=0.5)
        stderr_thread.join(timeout=0.5)

    partial_text = "".join(partial_parts).strip()
    if result_data is None and raw_lines:
        result_data = _parse_result("\n".join(raw_lines))
    return (
        proc.returncode,
        result_data,
        partial_text,
        "".join(stderr_chunks),
        state["timed_out"],
        state["cancelled"],
    )


def _parse_result(stdout: str) -> Optional[dict]:
    """从 stdout 解析 agy 的结果 JSON（整段、stream-json 包装或最后一行非空行）。"""
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            if data.get("event") == "result" and isinstance(data.get("result"), dict):
                return data["result"]
            if "response" in data or "status" in data:
                return data
    except json.JSONDecodeError:
        pass
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            if data.get("event") == "result" and isinstance(data.get("result"), dict):
                return data["result"]
            if "response" in data or "status" in data:
                return data
    return None


def _format_result(data: dict) -> str:
    """把结果 JSON 转成给飞书的文本。"""
    cid = data.get("conversation_id")
    status = data.get("status")
    duration = data.get("duration_seconds")
    turns = data.get("num_turns")
    usage = data.get("usage") or {}
    LOGGER.info(
        "Antigravity 完成: status=%s duration=%.2fs turns=%s tokens=%s conversation=%s",
        status,
        duration or 0.0,
        turns,
        usage.get("total_tokens"),
        cid,
    )
    if status != "SUCCESS":
        err_text = str(data.get("error") or data.get("response") or "未知错误").strip()
        return f"❌ Antigravity 执行失败：\n{err_text}"
    text = str(data.get("response") or "").strip()
    return text or "✅ 处理完成。"


def run_agy(
    prompt: str,
    agy_bin: str,
    workdir: str,
    timeout: int,
    on_progress: Optional[Callable[[str], None]] = None,
    progress_interval: float = 10.0,
    session_id: Optional[str] = None,
    permission_mode: Optional[str] = "bypassPermissions",
    model: Optional[str] = None,
    fallback_model: Optional[str] = None,
    effort: Optional[str] = None,
    extra_env: Optional[dict] = None,
    on_session_id: Optional[Callable[[str], None]] = None,
    on_event: Optional[Callable[[dict], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    **kwargs,
) -> str:
    """运行 agy headless 并返回最终答复文本。

    传入 `fallback_model` 时，若主模型实际执行返回 quota/限流错误，自动切换备用模型重试一次。
    """
    use_stream = on_event is not None or cancel_event is not None
    attempt_models: list[Optional[str]] = [model]
    if fallback_model and fallback_model != model:
        attempt_models.append(fallback_model)
    active_session_id = session_id

    env = dict(os.environ)
    if isinstance(extra_env, dict) and extra_env:
        env.update(extra_env)

    notified_cids: set[str] = set()

    def _notify_cid_once(cid_val: str) -> None:
        if cid_val and cid_val not in notified_cids and on_session_id:
            notified_cids.add(cid_val)
            on_session_id(cid_val)

    def _try_fallback(
        attempt_idx: int,
        active_model: Optional[str],
        failure_text: str,
        new_cid: object = None,
    ) -> bool:
        """若仍有备用模型且错误属于 quota/限流，返回 True 表示继续下一次尝试。"""
        nonlocal active_session_id
        if attempt_idx + 1 >= len(attempt_models):
            return False
        if not _is_quota_error(failure_text):
            return False
        LOGGER.warning(
            "Antigravity 模型 %s 返回 quota/限流错误，自动切换备用模型 %s 重试: %s",
            active_model or "(默认)",
            fallback_model,
            failure_text[:300],
        )
        if new_cid and not active_session_id:
            active_session_id = str(new_cid)
        if use_stream:
            _emit(
                on_event,
                {
                    "type": "status",
                    "message": f"{active_model or '默认模型'} 额度不足，自动切换 {fallback_model} 重试…",
                },
            )
        return True

    for attempt_idx, active_model in enumerate(attempt_models):
        if cancel_event is not None and cancel_event.is_set():
            return "⏹ 任务已手动停止。"
        if attempt_idx > 0 and use_stream:
            _emit(on_event, {"type": "model", "model": active_model})
        cmd = _build_cmd(
            agy_bin,
            prompt,
            session_id=active_session_id,
            permission_mode=permission_mode,
            model=active_model,
            effort=effort,
            output_format="stream-json" if use_stream else "json",
        )
        LOGGER.info(
            "调用 Antigravity: %s (session=%s, model=%s, effort=%s, stream=%s)",
            prompt[:200],
            active_session_id or "(新建)",
            active_model or "(默认)",
            effort or "(默认)",
            use_stream,
        )

        if not use_stream:
            ret, out, err, timed_out = _run_once(cmd, workdir, env, float(timeout))
            if timed_out:
                LOGGER.warning("Antigravity 任务超时（%s 秒）", timeout)
                return f"⏱️ Antigravity 执行超时（超过 {timeout} 秒），已终止任务。"
            data = _parse_result(out)
            if data is None:
                if ret != 0:
                    err_msg = (err or out).strip()
                    if _try_fallback(attempt_idx, active_model, err_msg):
                        continue
                    LOGGER.error("Antigravity 进程异常退出: ret=%s err=%s", ret, err_msg)
                    return f"❌ Antigravity 执行出错（退出码 {ret}）：\n{err_msg[:1000]}"
                text = (out or "").strip()
                return text or "✅ 处理完成。"
            new_cid = data.get("conversation_id")
            if str(data.get("status") or "") != "SUCCESS":
                error_text = str(data.get("error") or data.get("response") or "") or err
                if _try_fallback(attempt_idx, active_model, error_text, new_cid):
                    continue
            if new_cid and on_session_id:
                try:
                    on_session_id(str(new_cid))
                except Exception:
                    LOGGER.exception("保存 Antigravity 会话 ID 失败")
            return _format_result(data)

        ret, data, partial_text, err, timed_out, cancelled = _run_stream(
            cmd,
            workdir,
            env,
            float(timeout),
            on_event=on_event,
            on_session_id=_notify_cid_once if on_session_id else None,
            cancel_event=cancel_event,
        )

        if cancelled:
            LOGGER.info("Antigravity 任务已由用户手动停止")
            if partial_text:
                return f"⏹ 任务已手动停止。\n\n**已生成的部分内容：**\n{partial_text}"
            return "⏹ 任务已手动停止。"

        if timed_out:
            LOGGER.warning("Antigravity 任务超时（%s 秒）", timeout)
            base = f"⏱️ Antigravity 执行超时（超过 {timeout} 秒），已终止任务。"
            if partial_text:
                return f"{base}\n\n**超时前已生成的部分内容：**\n{partial_text}"
            return base

        if data is None:
            if ret != 0:
                err_msg = (err or partial_text).strip()
                if _try_fallback(attempt_idx, active_model, err_msg):
                    continue
                LOGGER.error("Antigravity 进程异常退出: ret=%s err=%s", ret, err_msg)
                return f"❌ Antigravity 执行出错（退出码 {ret}）：\n{err_msg[:1000]}"
            return partial_text or "✅ 处理完成。"

        new_cid = data.get("conversation_id")
        if str(data.get("status") or "") != "SUCCESS":
            error_text = str(data.get("error") or data.get("response") or "") or err
            if _try_fallback(attempt_idx, active_model, error_text, new_cid):
                continue
        if new_cid and on_session_id:
            try:
                _notify_cid_once(str(new_cid))
            except Exception:
                LOGGER.exception("保存 Antigravity 会话 ID 失败")
        return _format_result(data)

    return "❌ Antigravity 执行失败：未找到可用模型。"
