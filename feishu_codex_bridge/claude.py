"""调用本机 Claude Code（claude CLI）headless 模式执行任务，把结果回传飞书。

- 普通模式：`claude -p --output-format json`
- 流式模式：`claude -p --output-format stream-json --verbose --include-partial-messages`，
  实时解析工具调用与文本增量，并支持 `cancel_event` 即时中止。

会话续聊：用 `--session-id <uuid>` 创建 / `--resume <uuid>` 复用持久化会话
（存 ~/.claude/projects/<工作目录转义>/<uuid>.jsonl），桥接层所有飞书消息
共用一个固定会话 id（UUID 格式）。

认证：claude 需要 ANTHROPIC_AUTH_TOKEN（本机配在 ~/.zshrc，launchd 启动的
桥接进程拿不到），由桥接层通过 config 的 claude_env 注入子进程环境。

备用 key：config 的 claude_env_backup 可配一组备用环境变量；主 key 执行
失败（非超时/非取消）时自动叠加备用环境重试一次，结果里会明确标注「已切换备用 key」。
"""

from collections import deque
import json
import logging
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, NamedTuple, Optional

from .proc import terminate_process_group

LOGGER = logging.getLogger("feishu_codex_bridge.claude")

_NO_CONVERSATION_RE = re.compile(r"No conversation found with session ID", re.IGNORECASE)
_ALREADY_IN_USE_RE = re.compile(r"is already in use", re.IGNORECASE)


def _claude_projects_dir(workdir: str) -> Path:
    """claude 会话文件根目录：~/.claude/projects/<转义后的工作目录>/。"""
    escaped = re.sub(r"[^A-Za-z0-9]", "-", workdir)
    return Path.home() / ".claude" / "projects" / escaped


def session_exists(
    session_id: str, workdir: str, projects_dir: Optional[Path] = None
) -> bool:
    """会话文件是否存在（仅作快路径优化，正确性靠运行时双向回退兜底）。"""
    try:
        root = projects_dir if projects_dir is not None else _claude_projects_dir(workdir)
        return (root / f"{session_id}.jsonl").is_file()
    except OSError:
        return False


def _build_cmd(
    claude_bin: str,
    prompt: str,
    session_id: Optional[str],
    *,
    resume: bool,
    permission_mode: Optional[str],
    model: Optional[str] = None,
    stream: bool = False,
) -> list:
    """组装 claude 命令行；prompt 放在末尾的 ``--`` 之后。"""
    if stream:
        cmd = [
            claude_bin,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
        ]
    else:
        cmd = [claude_bin, "-p", "--output-format", "json"]
    if session_id:
        cmd += ["--resume", session_id] if resume else ["--session-id", session_id]
    if model:
        cmd += ["--model", model]
    if permission_mode == "bypassPermissions":
        cmd.append("--dangerously-skip-permissions")
    elif permission_mode:
        cmd += ["--permission-mode", permission_mode]
    cmd += ["--", prompt]
    return cmd


def _kill_process_group(proc: subprocess.Popen) -> None:
    """两段式优雅终止进程组：先 SIGTERM 等待收尾，超时再 SIGKILL 强杀。"""
    terminate_process_group(proc)


def _run_once(
    cmd: list, workdir: str, env: dict, timeout: float
) -> tuple:
    """跑一次 claude，返回 (returncode, stdout, stderr, timed_out)。"""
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
        LOGGER.debug("claude on_event 回调异常", exc_info=True)


def _extract_claude_tool_detail(inp: object) -> str:
    if not isinstance(inp, dict):
        return ""
    for key in ("command", "file_path", "path", "pattern", "query", "url", "description"):
        val = inp.get(key)
        if val:
            s = str(val).strip()
            if key in ("file_path", "path") and "/" in s:
                s = s.rsplit("/", 1)[-1]
            return s
    return ""


def _run_stream(
    cmd: list,
    workdir: str,
    env: dict,
    timeout: float,
    *,
    on_event: Optional[Callable[[dict], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> tuple[int, Optional[dict], str, str, bool, bool]:
    """流式运行 claude stream-json，返回 (rc, result_data, partial_text, err, timed_out, cancelled)。"""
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
    seen_tool_ids: set[str] = set()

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

                etype = ev.get("type")
                if etype == "stream_event":
                    inner = ev.get("event") or {}
                    if isinstance(inner, dict) and inner.get("type") == "content_block_delta":
                        delta = inner.get("delta") or {}
                        if isinstance(delta, dict) and delta.get("type") == "text_delta":
                            chunk = str(delta.get("text") or "")
                            if chunk:
                                partial_parts.append(chunk)
                                _emit(on_event, {"type": "text_delta", "delta": chunk})
                elif etype == "assistant":
                    msg = ev.get("message") or {}
                    content = msg.get("content") if isinstance(msg, dict) else None
                    if isinstance(content, list):
                        for item in content:
                            if not isinstance(item, dict):
                                continue
                            if item.get("type") == "tool_use":
                                tid = str(item.get("id") or "")
                                if tid and tid in seen_tool_ids:
                                    continue
                                if tid:
                                    seen_tool_ids.add(tid)
                                tname = str(item.get("name") or "")
                                detail = _extract_claude_tool_detail(item.get("input"))
                                _emit(on_event, {"type": "tool_start", "tool": tname, "detail": detail})
                elif etype == "user":
                    msg = ev.get("message") or {}
                    content = msg.get("content") if isinstance(msg, dict) else None
                    if isinstance(content, list) and any(
                        isinstance(it, dict) and it.get("type") == "tool_result" for it in content
                    ):
                        _emit(on_event, {"type": "tool_done"})
                elif etype == "result":
                    result_data = ev
                    _emit(on_event, {"type": "result", "turns": ev.get("num_turns")})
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
    """从 stdout 解析 claude 的结果 JSON（整段或最后一行非空行）。"""
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
        if isinstance(data, dict) and "result" in data:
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
        if isinstance(data, dict) and ("result" in data or data.get("type") == "result"):
            return data
    return None


def _format_result(data: dict) -> str:
    """把结果 JSON 转成给飞书的文本。"""
    sid = data.get("session_id")
    LOGGER.info(
        "Claude 完成: duration=%sms turns=%s cost=$%s session=%s",
        data.get("duration_ms"),
        data.get("num_turns"),
        data.get("total_cost_usd"),
        sid,
    )
    if data.get("is_error"):
        subtype = data.get("subtype") or "error"
        text = str(data.get("result") or "").strip()
        if text:
            return f"❌ Claude 执行失败（{subtype}）：\n{text}"
        return f"❌ Claude 执行失败（{subtype}）。"
    text = str(data.get("result") or "").strip()
    return text or "✅ 处理完成。"


def _notify_progress(on_progress: Optional[Callable[[str], None]], text: str) -> None:
    if not on_progress:
        return
    try:
        on_progress(text)
    except Exception:
        LOGGER.exception("发送过程提示失败")


def run_claude(
    prompt: str,
    claude_bin: str,
    workdir: str,
    timeout: int,
    on_progress: Optional[Callable[[str], None]] = None,
    progress_interval: float = 10.0,
    session_id: Optional[str] = None,
    permission_mode: Optional[str] = "bypassPermissions",
    extra_env: Optional[dict] = None,
    backup_env: Optional[dict] = None,
    model: Optional[str] = None,
    on_session_id: Optional[Callable[[str], None]] = None,
    on_event: Optional[Callable[[dict], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    **kwargs,
) -> str:
    """运行 claude headless 并返回最终答复文本。"""
    env = dict(os.environ)
    if extra_env:
        env.update({str(k): str(v) for k, v in extra_env.items()})
    if not (env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY")):
        LOGGER.error(
            "未检测到 ANTHROPIC_AUTH_TOKEN / ANTHROPIC_API_KEY，"
            "claude 调用可能认证失败（launchd 环境需在 config.json 的 claude_env 中注入）"
        )

    result = _run_attempts(
        prompt,
        claude_bin,
        workdir,
        timeout,
        env,
        on_progress,
        session_id=session_id,
        permission_mode=permission_mode,
        model=model,
        on_event=on_event,
        cancel_event=cancel_event,
    )

    if result.failed and not result.timed_out and not result.cancelled and backup_env:
        LOGGER.warning("主 key 执行失败（%s），改用备用 key 重试", result.text[:200])
        if on_event is not None:
            _emit(on_event, {"type": "status", "message": "主 key 失败，切换备用 key 重试…"})
        else:
            _notify_progress(on_progress, "⚠️ 主 key 执行失败，已自动切换备用 key 重试…")
        env_backup = dict(env)
        env_backup.update({str(k): str(v) for k, v in backup_env.items()})
        retry = _run_attempts(
            prompt,
            claude_bin,
            workdir,
            timeout,
            env_backup,
            on_progress,
            session_id=session_id,
            permission_mode=permission_mode,
            model=model,
            on_event=on_event,
            cancel_event=cancel_event,
        )
        if not retry.failed:
            return "⚠️ 主 key 出错，已自动切换备用 key 完成本次任务：\n\n" + retry.text
        return (
            retry.text
            + "\n\n（备用 key 也执行失败；主 key 的原始错误："
            + result.text[:300]
            + "）"
        )

    return result.text


class _AttemptResult(NamedTuple):
    text: str
    failed: bool
    timed_out: bool
    cancelled: bool = False


def _run_attempts(
    prompt: str,
    claude_bin: str,
    workdir: str,
    timeout: int,
    env: dict,
    on_progress: Optional[Callable[[str], None]],
    *,
    session_id: Optional[str],
    permission_mode: Optional[str],
    model: Optional[str],
    on_event: Optional[Callable[[dict], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> _AttemptResult:
    """在同一套子进程环境里跑会话尝试序列（resume/create 互备）。"""
    deadline = time.monotonic() + timeout
    if session_id is None:
        attempts = [False]
    elif session_exists(session_id, workdir):
        attempts = [True, False]
    else:
        attempts = [False, True]

    use_stream = on_event is not None or cancel_event is not None

    for idx, resume in enumerate(attempts):
        mode = "resume" if resume else "create"
        cmd = _build_cmd(
            claude_bin,
            prompt,
            session_id,
            resume=resume,
            permission_mode=permission_mode,
            model=model,
            stream=use_stream,
        )
        LOGGER.info(
            "调用 Claude Code: %s (session=%s, mode=%s, stream=%s)",
            prompt[:200],
            session_id or "-",
            mode,
            use_stream,
        )
        budget = max(min(float(timeout), 5.0), deadline - time.monotonic())
        if idx == 0 and not use_stream:
            _notify_progress(on_progress, "🧠 Claude 正在处理…")

        if use_stream:
            rc, data, partial_text, err, timed_out, cancelled = _run_stream(
                cmd,
                workdir,
                env,
                budget,
                on_event=on_event,
                cancel_event=cancel_event,
            )
            if cancelled:
                msg = (
                    f"⏹ 任务已手动停止。\n\n**已生成的部分内容：**\n{partial_text}"
                    if partial_text
                    else "⏹ 任务已手动停止。"
                )
                return _AttemptResult(msg, True, False, True)
            if timed_out:
                base = f"⚠️ Claude 任务超过 {timeout} 秒未完成，已终止。可以换更简单的指令重试。"
                if partial_text:
                    base += f"\n\n**超时前已生成的部分内容：**\n{partial_text}"
                return _AttemptResult(base, True, True, False)
            if rc == 0:
                if data is not None:
                    return _AttemptResult(
                        _format_result(data), bool(data.get("is_error")), False, False
                    )
                return _AttemptResult(partial_text or err.strip() or "✅ 处理完成。", False, False, False)
            out = partial_text
        else:
            rc, out, err, timed_out = _run_once(cmd, workdir, env, budget)
            if timed_out:
                return _AttemptResult(
                    f"⚠️ Claude 任务超过 {timeout} 秒未完成，已终止。可以换更简单的指令重试。",
                    True,
                    True,
                    False,
                )
            if rc == 0:
                data = _parse_result(out)
                if data is not None:
                    return _AttemptResult(
                        _format_result(data), bool(data.get("is_error")), False, False
                    )
                return _AttemptResult(out.strip() or err.strip() or "✅ 处理完成。", False, False, False)

        has_next = idx + 1 < len(attempts)
        if has_next and _should_flip(err, tried_resume=resume):
            LOGGER.info(
                "会话 %s 的 %s 失败（会话状态不匹配），自动改用 %s 重试",
                session_id,
                mode,
                "create" if resume else "resume",
            )
            continue

        detail = (err or "").strip() or (out or "").strip()
        if detail:
            return _AttemptResult(
                f"❌ Claude 执行失败（退出码 {rc}）：\n{detail[-1500:]}", True, False, False
            )
        return _AttemptResult(f"❌ Claude 执行失败（退出码 {rc}），无输出。", True, False, False)

    return _AttemptResult("❌ Claude 执行失败：未知错误。", True, False, False)


def _should_flip(err: str, *, tried_resume: bool) -> bool:
    """失败是否属于「换另一种会话方式可解决」的情况。"""
    if tried_resume:
        return bool(_NO_CONVERSATION_RE.search(err or ""))
    return bool(_ALREADY_IN_USE_RE.search(err or ""))
