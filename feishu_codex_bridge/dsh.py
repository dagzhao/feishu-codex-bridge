"""调用本机 DSH（DeepSeek Harness）headless 模式执行任务，把结果回传飞书。

`dsh --profile headless <任务>` 通过本地插件
`headless-session`（~/.dsh/profiles/headless/plugins/headless-session.js）运行：
- 固定会话续聊：经环境变量 `DSH_SESSION_ID` 复用/创建 `~/.dsh/sessions` 下的持久化会话
  （不传则每次全新会话）；
- 实时事件流：当 `on_event` 非空时注入 `DSH_STREAM_EVENTS=1`，插件订阅运行时的
  `session/event`（`tool/call`、`tool/result`）与 `agent/assistant-stream`（`text-delta`），
  以 `__DSH_EVENT__:<json>` 行格式经 `stderr` 实时推送给桥接层，同时保持 `stdout` 为纯净的
  最终 Markdown 答复；
- 优雅中止与超时：支持外部 `cancel_event` 与超时触发两段式优雅停止（先 `SIGTERM` 等待
  1.5s，再 `SIGKILL` 整组清理），并保留已流式生成的部分正文。
"""

from collections import deque
import json
import logging
import os
import re
import subprocess
import threading
import time
from typing import Callable, Optional

from .proc import terminate_process_group

LOGGER = logging.getLogger("feishu_codex_bridge.dsh")
_DSH_EVENT_PREFIX = "__DSH_EVENT__:"
_API_KEY_RE = re.compile(r"\s*DEEPSEEK_API_KEY:\s*(\S+)")
_CACHED_CRED: tuple[str, float, str] | None = None


def _load_api_key() -> str:
    """取 DEEPSEEK_API_KEY: 优先环境变量, 否则从 DSH 凭据文件读（带 mtime 缓存避免每轮重读磁盘）。

    launchd 起的进程没有登录 shell 的环境, 而 `dsh` 在 standalone 运行时
    不会自动从凭据服务取到这个 route 的 key(报 MISSING_CREDENTIAL),
    所以在调 headless 前显式补上。
    """
    global _CACHED_CRED
    if os.environ.get("DEEPSEEK_API_KEY"):
        return os.environ["DEEPSEEK_API_KEY"]
    path = os.path.expanduser("~/.dsh/.credentials.yaml")
    try:
        mtime = os.path.getmtime(path)
        if _CACHED_CRED and _CACHED_CRED[0] == path and _CACHED_CRED[1] == mtime:
            return _CACHED_CRED[2]
        with open(path, encoding="utf-8") as f:
            for line in f:
                m = _API_KEY_RE.match(line)
                if m:
                    key = m.group(1)
                    _CACHED_CRED = (path, mtime, key)
                    return key
    except OSError:
        pass
    return ""


def run_dsh(
    prompt: str,
    dsh_bin: str,
    workdir: str,
    timeout: int,
    on_progress: Optional[Callable[[str], None]] = None,
    progress_interval: float = 10.0,
    session_id: Optional[str] = None,
    permission_mode: Optional[str] = None,
    on_session_id: Optional[Callable[[str], None]] = None,
    on_event: Optional[Callable[[dict], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    **kwargs,
) -> str:
    """运行 dsh --profile headless 并返回最终答复文本。

    - 传入 `on_event` 时启用 `DSH_STREAM_EVENTS=1` 实时事件订阅（工具步骤 + 正文增量），
      累计已流出的 `text_delta` 以便在取消或超时时保留现场；
    - 完整保留 `stdout` 中的代码缩进与段落空行；
    - 传入 `cancel_event` 时支持两段式优雅中止。
    """
    cmd = [dsh_bin, "--profile", "headless", prompt]
    LOGGER.info("调用 DSH headless: %s (session=%s)", prompt[:200], session_id or "-")

    env = dict(os.environ)
    if session_id:
        env["DSH_SESSION_ID"] = session_id
    else:
        env.pop("DSH_SESSION_ID", None)
    if permission_mode:
        env["DSH_PERMISSION_MODE"] = permission_mode
    else:
        env.pop("DSH_PERMISSION_MODE", None)
    if on_event is not None:
        env["DSH_STREAM_EVENTS"] = "1"
    else:
        env.pop("DSH_STREAM_EVENTS", None)
    api_key = _load_api_key()
    if api_key:
        env.setdefault("DEEPSEEK_API_KEY", api_key)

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
    stderr_lines: deque[str] = deque(maxlen=200)
    stream_lock = threading.Lock()
    stream_state = {"got_text_delta": False}
    streamed_parts: list[str] = []

    def _drain_stderr() -> None:
        if proc.stderr is None:
            return
        for raw in proc.stderr:
            if on_event is not None and raw.startswith(_DSH_EVENT_PREFIX):
                payload_str = raw[len(_DSH_EVENT_PREFIX):].strip()
                try:
                    ev = json.loads(payload_str)
                except json.JSONDecodeError:
                    continue
                if isinstance(ev, dict):
                    if ev.get("type") == "text_delta":
                        delta = str(ev.get("delta") or "")
                        with stream_lock:
                            stream_state["got_text_delta"] = True
                            if delta:
                                streamed_parts.append(delta)
                    try:
                        on_event(ev)
                    except Exception:
                        LOGGER.debug("dsh on_event 回调异常", exc_info=True)
                continue
            stderr_lines.append(raw)

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    state = {"timed_out": False, "cancelled": False, "progressed": False}
    done_ev = threading.Event()

    def _progress(text: str) -> None:
        now = time.monotonic()
        if on_progress and (not state["progressed"] or now - state["_last"] >= progress_interval):
            state["progressed"] = True
            state["_last"] = now
            try:
                on_progress(text)
            except Exception:
                LOGGER.exception("发送过程提示失败")

    kill_lock = threading.Lock()
    killed = {"done": False}

    def _kill_pg() -> None:
        with kill_lock:
            if killed["done"]:
                return
            killed["done"] = True
        terminate_process_group(proc)

    def _kill() -> None:
        if proc.poll() is None and not state["cancelled"]:
            state["timed_out"] = True
            _kill_pg()

    def _watch_cancel() -> None:
        if cancel_event is None:
            return
        while not done_ev.is_set():
            if cancel_event.wait(timeout=0.25):
                state["cancelled"] = True
                _kill_pg()
                return

    timer = threading.Timer(timeout, _kill)
    timer.daemon = True
    timer.start()

    cancel_thread: Optional[threading.Thread] = None
    if cancel_event is not None:
        cancel_thread = threading.Thread(target=_watch_cancel, daemon=True)
        cancel_thread.start()

    out_chunks: list[str] = []
    try:
        if on_event is None:
            _progress("🧠 DSH 正在处理…")
        if proc.stdout is not None:
            for raw in proc.stdout:
                out_chunks.append(raw)
        proc.wait()
    except Exception:
        _kill_pg()
        proc.wait()
        raise
    finally:
        done_ev.set()
        timer.cancel()
        if cancel_thread is not None:
            cancel_thread.join(timeout=0.5)
        stderr_thread.join(timeout=2.0)

    # 完整保留 stdout 的代码缩进与段落空行，只去掉首尾多余换行符
    stdout_text = "".join(out_chunks).strip("\r\n")
    with stream_lock:
        got_delta = stream_state["got_text_delta"]
        streamed_text = "".join(streamed_parts).strip("\r\n")

    partial = stdout_text if stdout_text.strip() else streamed_text

    if state["cancelled"]:
        if partial.strip():
            return f"⏹ 任务已手动停止。\n\n**已生成的部分内容：**\n{partial}"
        return "⏹ 任务已手动停止。"

    if state["timed_out"]:
        base = f"⚠️ DSH 任务超过 {timeout} 秒未完成，已终止。可以换更简单的指令重试。"
        if partial.strip():
            return f"{base}\n\n**超时前已生成的部分内容：**\n{partial}"
        return base

    err = "".join(stderr_lines).strip()
    if proc.returncode != 0:
        head = f"❌ DSH 执行失败（退出码 {proc.returncode}）"
        msg = f"{head}：\n{err[-1500:]}" if err else f"{head}。"
        if partial.strip():
            msg += f"\n\n**失败前已生成的部分内容：**\n{partial}"
        return msg

    # 仅在正常完成且 stderr 线程已完全退出、未收到流式 text_delta 时兜底回推
    if (
        on_event is not None
        and not stderr_thread.is_alive()
        and not got_delta
        and stdout_text.strip()
    ):
        try:
            on_event({"type": "text_delta", "delta": stdout_text})
        except Exception:
            LOGGER.debug("dsh stdout 兜底 on_event 回调异常", exc_info=True)

    if stdout_text.strip():
        return stdout_text
    if streamed_text.strip():
        return streamed_text
    return err or "✅ 处理完成。"
