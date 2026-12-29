"""调用本机 Antigravity（agy CLI）headless 模式执行任务，把结果回传飞书。

- 普通模式：`agy --output-format json -p <prompt>`
- 流式模式：`agy --output-format stream-json -p <prompt>`，实时解析 NDJSON 事件
  （`init` / `step_update` 工具调用与文本增量 / `result`），支持中途 `cancel_event` 即时中止。

会话续聊：首轮或重置后无需传 `--conversation`（agy 自动生成新 conversation_id 并返回），
后续多轮消息通过 `--conversation <id>` 延续上下文；流式模式下在 `init` 事件即可拿到并
落盘 `conversation_id`，即使中途超时或停止也能保留上下文断点续跑。
"""

from collections import deque
from datetime import datetime, timezone
import json
import logging
import os
import re
import subprocess
import threading
import time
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


_RESET_IN_RE = re.compile(
    r"resets?\s+in\s+((?:\d+\s*[dhms]\s*)+)",
    re.IGNORECASE,
)
_DUR_PART_RE = re.compile(r"(\d+)\s*([dhms])", re.IGNORECASE)

# 内存级主模型额度冷却表：model -> 冷却截止 Unix 时间戳（零磁盘 I/O，纯内存）
# - 5 小时限额（如 Resets in 4h16m31s）：精确等到重置时刻（+30s 缓冲）
# - 周限额（如剩余 5 天）：单次冷却上限 24 小时，每天最多试探 1 次（防提前恢复/加购额度后一直卡在备用）
# - 无明确重置时间的 429/容量不足：默认短冷却 10 分钟
_DEFAULT_COOLDOWN_SEC = 600.0
_MIN_COOLDOWN_SEC = 60.0
_MAX_COOLDOWN_SEC = 86400.0
_COOLDOWN_BUFFER_SEC = 30.0
_COOLDOWN_LOCK = threading.Lock()
_MODEL_COOLDOWNS: dict[str, float] = {}


def _is_quota_error(text: str) -> bool:
    """判断错误文本是否属于额度耗尽 / 限流 / 容量不足，可切换模型额度组重试。"""
    return bool(text and _QUOTA_ERROR_RE.search(text))


def _parse_reset_seconds(text: str) -> Optional[float]:
    """从错误文本提取 `Resets in 4h16m31s` / `Resets in 5d 6h` 这类相对等待秒数。"""
    if not text:
        return None
    m = _RESET_IN_RE.search(text)
    if not m:
        return None
    units = {"d": 86400.0, "h": 3600.0, "m": 60.0, "s": 1.0}
    total = 0.0
    for val_s, unit in _DUR_PART_RE.findall(m.group(1)):
        total += int(val_s) * units[unit.lower()]
    return total if total > 0 else None


def _fmt_cooldown(seconds: float) -> str:
    secs = max(0, int(round(seconds)))
    if secs < 60:
        return f"{secs}秒"
    mins = secs // 60
    if mins < 60:
        return f"{mins}分钟"
    hours, rem_m = divmod(mins, 60)
    if hours < 24:
        return f"{hours}小时{rem_m}分" if rem_m else f"{hours}小时"
    days, rem_h = divmod(hours, 24)
    return f"{days}天{rem_h}小时" if rem_h else f"{days}天"


def mark_model_cooldown(
    model: Optional[str],
    failure_text: str = "",
    *,
    reset_epoch: Optional[float] = None,
) -> float:
    """记录主模型额度冷却截止时间，返回实际生效的冷却秒数。"""
    if not model:
        return 0.0
    now = time.time()
    if reset_epoch is not None:
        raw_wait = reset_epoch - now + _COOLDOWN_BUFFER_SEC
    else:
        parsed = _parse_reset_seconds(failure_text)
        raw_wait = (parsed + _COOLDOWN_BUFFER_SEC) if parsed is not None else _DEFAULT_COOLDOWN_SEC
    wait_sec = max(_MIN_COOLDOWN_SEC, min(raw_wait, _MAX_COOLDOWN_SEC))
    with _COOLDOWN_LOCK:
        _MODEL_COOLDOWNS[model] = now + wait_sec
    return wait_sec


def clear_model_cooldown(model: Optional[str] = None) -> bool:
    """清除指定模型（或全部模型）的冷却记录；返回之前是否处于冷却中。"""
    with _COOLDOWN_LOCK:
        if model is None:
            had = bool(_MODEL_COOLDOWNS)
            _MODEL_COOLDOWNS.clear()
            return had
        return _MODEL_COOLDOWNS.pop(model, None) is not None


def get_model_cooldown_remaining(model: Optional[str]) -> float:
    """返回指定模型剩余冷却秒数（0 表示未冷却或已到期）。"""
    if not model:
        return 0.0
    now = time.time()
    with _COOLDOWN_LOCK:
        until = _MODEL_COOLDOWNS.get(model)
        if until is None:
            return 0.0
        rem = until - now
        if rem <= 0:
            _MODEL_COOLDOWNS.pop(model, None)
            return 0.0
        return rem


def select_active_model(
    model: Optional[str],
    fallback_model: Optional[str],
) -> tuple[Optional[str], bool]:
    """返回本次应优先使用的模型及是否因主模型冷却而直接走备用模型。"""
    if model and fallback_model and fallback_model != model:
        if get_model_cooldown_remaining(model) > 0:
            return fallback_model, True
    return model, False


def _parse_iso_epoch(value: object) -> Optional[float]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _model_matches_group(model: str, group: dict) -> bool:
    ml = model.lower()
    hay = f"{group.get('name') or ''} {group.get('description') or ''}".lower()
    if "claude" in ml or "gpt" in ml:
        return "claude" in hay or "gpt" in hay
    if "gemini" in ml or any(k in ml for k in ("neon", "carbon", "helium", "hydrogen", "orchestrator")):
        return "gemini" in hay
    return False


def sync_cooldown_from_usage(data: dict, primary_model: Optional[str]) -> str:
    """用 `agy usage --json` 结果校准主模型冷却状态，返回简短状态提示（可能为空）。"""
    if not primary_model or not isinstance(data, dict):
        return ""
    cmd = data.get("command") if isinstance(data.get("command"), dict) else {}
    cdata = cmd.get("data") if isinstance(cmd.get("data"), dict) else {}
    groups = cdata.get("groups")
    if not isinstance(groups, list):
        return ""

    for grp in groups:
        if not isinstance(grp, dict) or not _model_matches_group(primary_model, grp):
            continue
        buckets = grp.get("buckets")
        if not isinstance(buckets, list) or not buckets:
            continue
        zero_resets: list[float] = []
        has_zero = False
        for b in buckets:
            if not isinstance(b, dict):
                continue
            try:
                rem = float(b.get("remaining_fraction"))
            except (TypeError, ValueError):
                continue
            if rem <= 0.0:
                has_zero = True
                ep = _parse_iso_epoch(b.get("reset_time"))
                if ep is not None:
                    zero_resets.append(ep)
        if has_zero:
            target_ep = max(zero_resets) if zero_resets else None
            wait = mark_model_cooldown(primary_model, reset_epoch=target_ep)
            return f"已同步冷却：未来 {_fmt_cooldown(wait)} 内跳过主模型，直接走备用模型。"
        if clear_model_cooldown(primary_model):
            return "主模型额度已恢复，已解除冷却，下条消息将切回主模型。"
        return ""
    return ""


def _fmt_usage_pct(fraction: object) -> str:
    try:
        pct = max(0.0, float(fraction) * 100.0)
    except (TypeError, ValueError):
        return "-"
    return f"{pct:.1f}".rstrip("0").rstrip(".") + "%"


def _fmt_usage_reset(iso_text: str) -> tuple[str, str]:
    ep = _parse_iso_epoch(iso_text)
    if ep is None:
        return "-", "未提供"
    dt = datetime.fromtimestamp(ep).astimezone()
    rem = ep - time.time()
    rel = "已到重置时间" if rem <= 0 else f"约 {_fmt_cooldown(rem)}后"
    short_t = dt.strftime("%H:%M") if dt.date() == datetime.now().astimezone().date() else dt.strftime("%m-%d %H:%M")
    return short_t, f"{dt.strftime('%Y-%m-%d %H:%M %Z')}（{rel}）"


def format_usage_reply(data: dict, *, calibration_note: str = "") -> str:
    """将 `agy usage --json` 格式化为飞书手机端易读的紧凑 Markdown。"""
    status = str(data.get("status") or "").upper()
    if status and status != "SUCCESS":
        err = str(data.get("error") or data.get("response") or "未知错误").strip()
        return f"❌ 查询 agy 配额失败：{err}"
    cmd = data.get("command") if isinstance(data.get("command"), dict) else {}
    cdata = cmd.get("data") if isinstance(cmd.get("data"), dict) else {}
    groups = cdata.get("groups")
    if not isinstance(groups, list) or not groups:
        resp = str(data.get("response") or "").strip()
        return resp or "❌ 查询 agy 配额失败：未返回配额分组数据"

    now_s = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
    lines = [f"**Antigravity 剩余配额**（{now_s}）", ""]
    table = ["| 模型组 | 5h | 周 | 5h重置 |", "|---|---|---|---|"]
    details: list[str] = []

    for grp in groups:
        if not isinstance(grp, dict):
            continue
        name = str(grp.get("name") or "未知").strip()
        short_grp = "Gemini" if "gemini" in name.lower() else ("Claude" if "claude" in name.lower() else name[:8])
        buckets = grp.get("buckets") if isinstance(grp.get("buckets"), list) else []
        p5 = pw = r5 = "-"
        grp_lines: list[str] = []
        for b in buckets:
            if not isinstance(b, dict):
                continue
            win = str(b.get("window") or "").strip().lower()
            pct = _fmt_usage_pct(b.get("remaining_fraction"))
            short_t, full_t = _fmt_usage_reset(str(b.get("reset_time") or ""))
            if win == "5h":
                p5 = f"**{pct}**" if pct == "0%" else pct
                r5 = short_t
                grp_lines.append(f"5h `{pct}` · {full_t}")
            elif win == "weekly":
                pw = f"**{pct}**" if pct == "0%" else pct
                grp_lines.append(f"周 `{pct}` · {full_t}")
            else:
                lbl = str(b.get("name") or b.get("id") or "限额")
                grp_lines.append(f"{lbl} `{pct}` · {full_t}")
        table.append(f"| {short_grp} | {p5} | {pw} | {r5} |")
        if grp_lines:
            details.append(f"- **{short_grp}**：" + "；".join(grp_lines))

    lines.extend(table)
    lines.append("")
    lines.extend(details)
    if calibration_note:
        lines.append(f"\n> {calibration_note}")
    return "\n".join(lines)


def query_usage_direct(
    agy_bin: str,
    *,
    primary_model: Optional[str] = None,
    timeout: float = 25.0,
) -> str:
    """直连 `agy usage --json`（不进 LLM、零 token），顺带校准主模型冷却表。"""
    try:
        proc = subprocess.run(
            [agy_bin, "usage", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return f"❌ 找不到 agy 可执行文件：{agy_bin}"
    except subprocess.TimeoutExpired:
        return f"⏱️ 查询 agy 配额超时（>{timeout:g}s）。"
    except OSError as exc:
        return f"❌ 查询 agy 配额失败：{exc}"

    out = (proc.stdout or "").strip()
    data = _parse_result(out)
    if data is None:
        err = (proc.stderr or out).strip()
        return f"❌ 查询 agy 配额失败：{err[:300] or f'退出码 {proc.returncode}'}"
    note = sync_cooldown_from_usage(data, primary_model)
    return format_usage_reply(data, calibration_note=note)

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
    active_primary, skipped_primary = select_active_model(model, fallback_model)
    if skipped_primary:
        rem = get_model_cooldown_remaining(model)
        LOGGER.info(
            "Antigravity 主模型 %s 处于额度冷却期（剩余 %s），直接使用备用模型 %s",
            model,
            _fmt_cooldown(rem),
            fallback_model,
        )
        attempt_models: list[Optional[str]] = [active_primary]
    else:
        attempt_models = [model]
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
        """若仍有备用模型且错误属于 quota/限流，记录主模型冷却并返回 True 切换重试。"""
        nonlocal active_session_id
        if attempt_idx + 1 >= len(attempt_models):
            return False
        if not _is_quota_error(failure_text):
            return False
        cooldown_sec = mark_model_cooldown(active_model, failure_text)
        LOGGER.warning(
            "Antigravity 模型 %s 返回 quota/限流错误，冷却 %s 并自动切换备用模型 %s 重试: %s",
            active_model or "(默认)",
            _fmt_cooldown(cooldown_sec),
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
                    "message": f"{active_model or '默认模型'} 额度不足（冷却 {_fmt_cooldown(cooldown_sec)}），自动切换 {fallback_model} 重试…",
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
