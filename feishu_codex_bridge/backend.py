"""后端注册表：按 config 的 backend 开关分派 dsh / claude 任务执行。

每个后端一条元数据（可执行文件配置键、权限配置键、会话 id 规则、运行函数），
bridge 层只依赖 ``get_backend`` / ``run_task``，不再直接 import 具体后端模块。
新增后端 = 加一条注册表条目。
"""

import logging
import re
import uuid
from dataclasses import dataclass
from typing import Callable, Optional

from .agy import run_agy
from .claude import run_claude
from .dsh import run_dsh

LOGGER = logging.getLogger("feishu_codex_bridge.backend")

DEFAULT_BACKEND = "claude"

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _new_claude_session_id() -> str:
    """claude 会话 id：必须是合法 UUID（--session-id 的要求）。"""
    return str(uuid.uuid4())


def _new_dsh_session_id() -> str:
    """dsh 会话 id：沿用历史格式 session-feishu-<hex8>。"""
    return f"session-feishu-{uuid.uuid4().hex[:8]}"


def _looks_like_uuid(sid: str) -> bool:
    return bool(_UUID_RE.match(str(sid)))


def _looks_like_dsh_session(sid: str) -> bool:
    return str(sid).startswith("session-feishu-")


@dataclass
class Backend:
    name: str
    label: str  # 用户可见文案/卡片标题用的显示名
    bin_key: str  # config 里可执行文件路径的键
    perm_key: str  # config 里权限模式的键
    default_perm: str
    new_session_id: Callable[[], str]
    looks_like: Callable[[str], bool]
    run: Callable[..., str]
    env_key: Optional[str] = None  # config 里额外注入子进程环境变量的键（可空）
    backup_env_key: Optional[str] = None  # config 里备用环境变量的键（主 key 失败时叠加重试）
    model_key: Optional[str] = None  # config 里模型名的键（可空；留空 = 用后端默认模型）
    fallback_model_key: Optional[str] = None  # config 里备用模型键（主模型 quota 耗尽时切换重试）
    effort_key: Optional[str] = None  # config 里推理深度/思考深度的键（可空）
    supports_session_callback: bool = False  # 是否支持异步/执行后回传 session_id
    theme_color: str = "blue"  # 飞书卡片默认主题色（可被 config.card_theme_color 覆盖）


BACKENDS: dict[str, Backend] = {
    "claude": Backend(
        name="claude",
        label="Claude",
        bin_key="claude_bin",
        perm_key="claude_permission_mode",
        default_perm="bypassPermissions",
        new_session_id=_new_claude_session_id,
        looks_like=_looks_like_uuid,
        run=run_claude,
        env_key="claude_env",
        backup_env_key="claude_env_backup",
        model_key="claude_model",
        supports_session_callback=False,
        theme_color="blue",
    ),
    "dsh": Backend(
        name="dsh",
        label="DSH",
        bin_key="dsh_bin",
        perm_key="dsh_permission_mode",
        default_perm="danger-full-access",
        new_session_id=_new_dsh_session_id,
        looks_like=_looks_like_dsh_session,
        run=run_dsh,
        supports_session_callback=False,
        theme_color="carmine",
    ),
    "agy": Backend(
        name="agy",
        label="Antigravity",
        bin_key="agy_bin",
        perm_key="agy_permission_mode",
        default_perm="bypassPermissions",
        new_session_id=lambda: "",
        looks_like=_looks_like_uuid,
        run=run_agy,
        env_key="agy_env",
        model_key="agy_model",
        fallback_model_key="agy_fallback_model",
        effort_key="agy_effort",
        supports_session_callback=True,
        theme_color="turquoise",
    ),
}


def get_backend(config: dict) -> Backend:
    """读取 config 的 backend 开关；未知值回落到默认后端（不退出）。"""
    name = (config or {}).get("backend") or DEFAULT_BACKEND
    backend = BACKENDS.get(name)
    if backend is None:
        LOGGER.warning("未知的 backend 配置 %r，回落到 %s", name, DEFAULT_BACKEND)
        return BACKENDS[DEFAULT_BACKEND]
    return backend


def run_task(
    backend: Backend,
    config: dict,
    prompt: str,
    *,
    workdir: str,
    timeout: int,
    on_progress: Optional[Callable[[str], None]] = None,
    progress_interval: float = 10.0,
    session_id: Optional[str] = None,
    on_session_id: Optional[Callable[[str], None]] = None,
    on_event: Optional[Callable[[dict], None]] = None,
    cancel_event=None,
) -> str:
    """按后端元数据取配置并执行任务；可执行文件缺失时返回友好文案。"""
    bin_path = config.get(backend.bin_key) or backend.name
    kwargs = {}
    if backend.env_key:
        env = config.get(backend.env_key)
        if isinstance(env, dict) and env:
            kwargs["extra_env"] = env
    if backend.backup_env_key:
        backup = config.get(backend.backup_env_key)
        if isinstance(backup, dict) and backup:
            kwargs["backup_env"] = backup
    if backend.model_key:
        model = config.get(backend.model_key)
        if model:
            kwargs["model"] = model
    if backend.fallback_model_key:
        fallback_model = config.get(backend.fallback_model_key)
        if fallback_model:
            kwargs["fallback_model"] = fallback_model
    if backend.effort_key:
        effort = config.get(backend.effort_key)
        if effort:
            kwargs["effort"] = effort
    if backend.supports_session_callback and on_session_id is not None:
        kwargs["on_session_id"] = on_session_id
    if on_event is not None:
        kwargs["on_event"] = on_event
    if cancel_event is not None:
        kwargs["cancel_event"] = cancel_event
    try:
        return backend.run(
            prompt,
            bin_path,
            workdir,
            timeout,
            on_progress=on_progress,
            progress_interval=progress_interval,
            session_id=session_id,
            permission_mode=config.get(backend.perm_key, backend.default_perm),
            **kwargs,
        )
    except (FileNotFoundError, PermissionError):
        LOGGER.exception("后端可执行文件不可用: %s", bin_path)
        return (
            f"❌ 找不到 {backend.label} 可执行文件（{bin_path}），"
            f"请检查 config.json 的 {backend.bin_key} 配置。"
        )
