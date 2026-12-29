"""子进程组优雅终止工具：先 SIGTERM 通知清理，超时再升级 SIGKILL 整组强杀。"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import threading

LOGGER = logging.getLogger("feishu_codex_bridge.proc")

DEFAULT_GRACE_SEC = 1.5


def _pgid_alive(pgid: int) -> bool:
    """检查指定进程组内是否仍有存活进程。"""
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _force_kill_pg(proc: subprocess.Popen) -> None:
    """对整个进程组发送 SIGKILL，并在 50ms 后补杀一次以防 macOS fork/exec 窗口残留孤儿进程。"""
    for attempt in range(2):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            try:
                proc.kill()
            except OSError:
                pass
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        if attempt == 0 and _pgid_alive(proc.pid):
            threading.Event().wait(0.05)


def terminate_process_group(
    proc: subprocess.Popen,
    *,
    grace_sec: float = DEFAULT_GRACE_SEC,
) -> bool:
    """两段式优雅终止进程组。

    1. 先向整个进程组发送 `SIGTERM`，最多等待 `grace_sec` 秒让 CLI / 子进程完成收尾与取消请求；
    2. 若超时仍未退出，或主进程已退出但进程组内仍有孤儿后代进程存活，则升级 `SIGKILL` 整组强杀。

    返回 True 表示通过 SIGTERM 优雅退出，False 表示触发了 SIGKILL 兜底强杀。
    """
    pgid = proc.pid
    # 1) 发送 SIGTERM
    if proc.poll() is None or _pgid_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            return True
        except PermissionError:
            try:
                proc.terminate()
            except OSError:
                pass

    # 2) 等待主进程在宽限期内退出
    graceful = True
    try:
        proc.wait(timeout=max(0.0, float(grace_sec)))
    except subprocess.TimeoutExpired:
        graceful = False
        LOGGER.info("进程组 %s 在 %.1fs 内未响应 SIGTERM，升级 SIGKILL 强杀", pgid, grace_sec)
        _force_kill_pg(proc)
        return False

    # 3) 主进程已退出，再检查是否有忽略 SIGTERM 的孤儿后代留在同进程组
    if _pgid_alive(pgid):
        threading.Event().wait(0.15)
        if _pgid_alive(pgid):
            graceful = False
            LOGGER.info("进程组 %s 主进程已退出但仍有残留子进程，补发 SIGKILL 清理", pgid)
            _force_kill_pg(proc)

    return graceful
