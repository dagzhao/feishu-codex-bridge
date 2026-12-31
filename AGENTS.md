# AGENTS.md

## 项目简介

飞书机器人 → 本机 AI CLI（Antigravity / Claude Code / DSH）的桥接服务：用户在飞书发消息，
服务按配置文件的 `backend` 开关（`agy` / `claude` / `dsh`）调用对应 headless CLI 执行任务，并把结果发回
飞书。使用飞书官方长连接模式，无需公网服务器。支持**固定会话续聊**：桥接层
为每个后端维护一个固定会话 id（**所有飞书消息共用一个会话**，不区分用户），
存在 `.feishu_sessions*.json` 的 `sessions.<backend>` 分区里（真·多轮上下文）；
「新会话」命令轮换当前后端的 id，下次对话走全新上下文；旧会话文件由各自
后端侧管理（桥接不删会话文件）。切换 backend 时各分区独立保留，切回来
仍能延续该后端的上下文。

- **agy 后端**（Antigravity CLI）：`agy -p <prompt> --output-format stream-json` 执行非交互实时流式任务；
  首轮对话自动生成会话 id，后续多轮通过 `--conversation <uuid>` 延续；权限默认
  `bypassPermissions`（映射为 `--dangerously-skip-permissions`）；支持独立机器人配置
  `config.agy.json` 与 LaunchAgent `com.antigravity.feishu-bridge`。
- **claude 后端**：首次消息 `--session-id <uuid>` 创建会话，之后
  `--resume <uuid>` 续聊（会话文件在 `~/.claude/projects/<workdir 转义>/`）；
  双向自动回退：resume 报 `No conversation found` → 改 create，create 报
  `already in use` → 改 resume；超时绝不回退（会话可能仍在工作中）。
- **dsh 后端**：headless profile 挂载本地插件 `headless-session`
  （`~/.dsh/profiles/headless/plugins/headless-session.js`），经环境变量
  `DSH_SESSION_ID` 复用持久化会话（不传时每次新建会话）；传入 `DSH_STREAM_EVENTS=1`
  时订阅运行时 `session/event` 与 `agent/assistant-stream`，经 `stderr` 实时输出
  工具步骤与正文增量事件，卡片体验与 `agy` 保持一致。

环境要点：
- **认证**：launchd 启动的桥接进程拿不到 `~/.zshrc` 里的
  `ANTHROPIC_AUTH_TOKEN`，必须写在 `config.json` 的 `claude_env` 里
  （BASE_URL / 模型由 `~/.claude/settings.json` 提供，无需重复配置）。
- **可执行文件解析**：`claude_bin` 留空时自动解析（PATH → `~/.local/bin/claude`，
  launchd 的 PATH 不含后者，靠此兜底到绝对路径）；`dsh_bin` 留空时
  PATH → npx 缓存扫描。
- 桥接工作目录（`workdir`）：Bot 1（DSH）为独立工作区 `~/Documents/feishu-workspace-dsh`，Bot 2（Antigravity）为独立工作区 `~/Documents/feishu-workspace-agy`。
- 权限：`claude_permission_mode`（默认 `bypassPermissions` → 传
  `--dangerously-skip-permissions`，其它值传 `--permission-mode`）；
  `dsh_permission_mode`（默认 `danger-full-access`）经 `DSH_PERMISSION_MODE`
  传给 headless。
- **桥接不负责删除会话**：「新会话」仅轮换映射 id；claude 会话文件在
  `~/.claude/projects/`（可用 `claude --resume <id>` 在终端打开），dsh 会话
  文件在 `~/.dsh/sessions/`（Web GUI 删除由社区插件
  `dsh-plugin-session-delete` 提供）。
- **空闲自动结束会话**：`.feishu_sessions.json` 记录各分区 `active_at` 与按时间顺序保留的前 10 个旧会话 `previous`（列表）；距上次消息超过 `session_idle_timeout_min`（默认 0 = 不启用）时，下一条消息把旧会话记入 `previous`（最多保留 10 条）并自动轮换全新会话 id；未超时沿用同一会话。
- **切换历史会话（卡片「历史会话」下拉框 / `/before`）**：卡片底部提供「历史会话」`select_static` 下拉菜单直接选择最近会话（当前 + 前 10 个历史会话，本地展开浏览、选中一步切换并仅弹 Toast）；文本命令 `/before`（以及 `/before <续聊内容>`、中文别名「上一会话」「上一个会话」等）支持按时间顺序循环切换；若当前会话已空闲超时尚未轮换，则先重新激活。
- **免模型直通命令（`direct_commands.py`）**：全后端通用（DSH / AGY / Claude），收到 `配额`、`分析日志`/`分析网络`、`网络巡检`、`查温度`、`查功耗`、`查无线`/`无线网络`、`信道扫描`、`在线设备`、`查设备 <IP|MAC>`、`生成YYYYMM发票`、`重启agt`/`重启dsh`、`快捷命令` 等严格匹配口令时，免锁直接用系统 Python（`/opt/homebrew/bin/python3`，含 `paramiko`/`lxml`/`PIL`）执行对应 Skill 脚本并按飞书手机端规范返回，零 token、不带上下文；Antigravity 桌面端通过 `~/.gemini/config/hooks.json` + `~/.gemini/config/hooks/direct_dispatch.py`（`PreInvocation` Hook）复用同一模块实现 0-token 直通。
- **模型自动降级与冷却记忆（`agy.py`）**：`agy_model`（如 `claude-sonnet-5-5-high`）命中 quota/限流错误时自动切 `agy_fallback_model`（如 `gemini-4-neon-high`）重试，并纯内存记录 `Resets in` 冷却期（5h 限额精确等待 +30s 缓冲；周限额冷却上限 24h，每天最多试探 1 次；无重置时间默认 10 分钟；查 `配额` 自动同步/解锁冷却）。卡片顶栏副标题显示当前模型简称（`short_model_name`）。
- **日志轮转与去重（`config.py`）**：采用 `RotatingFileHandler`（默认 `log_max_mb=5`、`log_backups=4`，共 5 份 ≈ 25 MB 循环覆盖）；仅在交互式 TTY 下附挂 `StreamHandler(stdout)`，避免 launchd 下重复写入 `/tmp/bridge*.log`。

## 常用命令

- 项目位置：`/Users/zhaojingtao/Documents/feishu-bridge`
- 安装依赖（开发模式）：`python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"`
- 运行：`cd <项目位置> && .venv/bin/python -m feishu_codex_bridge`
- 测试：`cd <项目位置> && .venv/bin/python -m pytest`
- 重启线上服务（LaunchAgent 托管，RunAtLoad + KeepAlive）：
  - DSH 机器人：`launchctl kickstart -k gui/501/com.dsh.feishu-bridge`
  - Antigravity 机器人：`launchctl kickstart -k gui/501/com.antigravity.feishu-bridge`
  （plist 在 `~/Library/LaunchAgents/com.dsh.feishu-bridge.plist`；直接 `kill`
  会被 KeepAlive 重新拉起）
- 更换 claude token：`.venv/bin/python update_token.py`（从 `~/.zshrc` 同步；
  也可 `... update_token.py <新token>`）——写 `config.json` 的 `claude_env`、
  `chmod 600`、kickstart 重启服务，不打印 token；步骤详见 README
  「更换 ANTHROPIC_AUTH_TOKEN」
- 手工后台运行（不用 LaunchAgent 时）：
  `nohup bash -c 'exec .venv/bin/python -m feishu_codex_bridge' >> bridge.log 2>&1 &`
  （直接 `nohup .venv/bin/python -m ... &` 在本环境会被二次拉起成双进程；bridge 自带
  flock 单实例保护 `.bridge.pid`，重复进程会被拒绝）

## 目录结构

- `feishu_codex_bridge/`：主包
  - `config.py`：配置加载、`claude_bin`/`dsh_bin` 解析、启动自检、日志初始化
  - `feishu.py`：飞书客户端、消息解析、权限判断、Card JSON 2.0 / CardKit 2.0 卡片与官方 Docx Markdown 转换
  - `streaming.py`：单卡原位演变、CardKit 2.0 异步非阻塞流式会话（增量插行流水线步骤 + Append-Only 正文 + 两段式停止确认 + patch 降级）与 60s 长任务推送分流
  - `media.py`：飞书图片与文件（PDF/Office 等）双向收发、卡片内嵌图预上传、按入站哈希/任务时间过滤历史引用、`.feishu_inbox` 过期与容量自动清理
  - `backend.py`：后端注册表（claude / dsh / agy 元数据）与统一分派 `run_task`
  - `claude.py`：调用本机 `claude -p` headless（`stream-json` 实时事件 + 会话快路径 + 双向回退 + 超时/中止）
  - `dsh.py`：调用本机 `dsh --profile headless` 执行任务（支持 `DSH_STREAM_EVENTS=1` 实时事件流、缩进保真与两段式优雅中止）
  - `proc.py`：共享子进程组两段式优雅终止工具（先 `SIGTERM` 等待 1.5s，超时再 `SIGKILL` 整组清理）
  - `agy.py`：调用本机 `agy -p` headless（`stream-json` 实时事件 + `init` 提前落盘会话 + 主/备模型自动降级与冷却记忆 + `agy usage --json` 直查校准 + 超时/中止）
  - `direct_commands.py`：免模型直通命令分发与手机端紧凑排版（复用本机 Skill 脚本与桥接重启，同时被 Antigravity `PreInvocation` Hook 复用）
  - `sessions.py`：读取 Codex 会话记录的遗留模块（当前未使用，保留参考）
  - `cleanup.py`：DSH 一次性会话清理遗留工具（bridge 不再调度，保留手动使用）
  - `bridge.py`：消息处理主逻辑、会话映射（按后端分区）、排队可视化、免锁 `/stop` & `/status`、重启僵尸卡自愈、单实例、长连接入口
- `tests/`：单元测试（用模拟事件 / 假脚本，不依赖真实飞书服务）

## 约定

- `config.json` 含真实密钥（App Secret、`ANTHROPIC_AUTH_TOKEN`），已被
  `.gitignore` 排除，**绝不提交**，建议 `chmod 600`；配置以
  `config.example.json` 为模板，新增配置项需同步更新示例文件。
- `ANTHROPIC_AUTH_TOKEN` 只放本地 `config.json` 的 `claude_env`，绝不写进
  示例文件 / 文档 / LaunchAgent plist。
- 飞书事件结构：`P2ImMessageReceiveV1`，消息内容在 `event.event.message`，
  发送者在 `event.event.sender.sender_id`。
- 代码风格：遵循 PEP 8，函数有简短 docstring。
- 修改后必须运行 `pytest` 确认测试通过。
