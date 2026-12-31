# 飞书远程控制桥接服务（feishu-codex-bridge）

通过飞书官方 WebSocket 长连接，把飞书消息转发给本机 **Antigravity**（`agy -p`）、**Claude Code**（`claude -p`）或 **DSH**（`dsh --profile headless`）执行，并以 **Card JSON 2.0 / CardKit 2.0** 实时回传进度与结果。无需公网 IP、域名或回调服务器，支持单应用切换后端及**多机器人实例并行运行**。

> 版本变更与历史记录见 [CHANGELOG.md](CHANGELOG.md)。

## 核心能力

- **Card JSON 2.0 双端排版**：智能宽度（普通文本 `default`、表格/代码/折叠面板/多图自动 `fill`）、原生 `table` 首列冻结、长代码块（>35 行）自动折叠、图文一体原位内嵌与多图宫格、单卡 28KB / 180 组件保护与代码块安全分卡。
- **CardKit 2.0 纯事件驱动流式卡片**：
  - 收到消息毫秒级贴 `Typing` Reaction，完成后自动撤销；
  - `agy` / `claude` / `dsh` 统一输出实时工具执行轨迹：左置定宽绿勾 + 耗时、右侧原生 `lines: 1` 单行自适应省略（电脑端显示完整命令，手机端不换行），每步按 `insert_before` 增量插入、零重刷；
  - 下方流式正文严格 Append-Only 前缀追加，支持自动降级为 `im.v1.message.patch`；
  - 各后端按独立顶栏配色区分（DSH `carmine` / Antigravity `turquoise` / Claude `blue`，可用 `card_theme_color` 覆盖）。
- **长任务与并发保障**：
  - **两段式停止防误触**：进度卡底部点 `⏹ 停止任务` 后，原位切换为左侧蓝色主按钮「继续运行」+ 右侧「确认停止」（10 秒未操作自动收起）；两段式进程组优雅停止（先 `SIGTERM` 等 1.5s 再 `SIGKILL`），保留已生成部分正文；
  - **长短任务分流**：≤60s 原位定稿（一问一卡）；>60s 原进度卡收口为摘要并另发新引用回复卡触发强推送；
  - **排队与自愈**：支持排队透明卡片与「取消排队」、免锁 `/stop` 与 `/status`、超时/中止后「🔄 接着继续」断点续跑、服务重启自动恢复悬空进度卡并附「🔄 重试原指令」按钮。
- **飞书云文档交付**：回复超过 `doc_threshold`（默认 `1500` 字）自动生成飞书云文档并发送摘要卡片（优先官方 `docx` Markdown 转换 API，自动降级本地富文本解析），`1200~1500` 字附底部「📄 转存云文档」按需按钮。
- **图片与文件双向收发**：支持入站图片、文件（PDF / Office / ZIP 等）与图文混发（`post` 图片及 `files` 附件），自动下载至 `<workdir>/.feishu_inbox/`；出站仅自动回传本次任务新生成/修改的文件与 `.feishu_outbox/` 交付物，并跳过 `.feishu_inbox/`、入站附件同哈希副本及仅作引用/归档说明的历史档案文件（用户明确要求「发我」等例外），按 TTL 与容量上限自动清理临时目录（绝不删除用户正式文件）。
- **固定会话续聊与历史切换**：按后端分区维护持久化会话（真·多轮上下文），保留前 10 个历史会话，支持卡片底部「新建对话」+「历史会话」下拉框直达切换与 `/new`、`/before` 命令。
- **免模型直通命令（0 token / 不带历史）**：常用只读巡检、日志分析、配额查询、设备查询、月度开票与桥接重启命令在桥接层直接调本地脚本并返回手机端紧凑卡片（DSH / AGY 双机器人通用，不进大模型、不抢长任务锁）；Antigravity 桌面 App / CLI 可通过 `~/.gemini/config/hooks.json` 的 `PreInvocation` Hook 复用同一模块实现 0-token 直通。
- **模型自动降级与冷却记忆**：`agy` 后端主模型（如 Claude）遇到额度/限流错误时自动切换 `agy_fallback_model`（如 Gemini）重试，并在内存中精确记住 `Resets in` 重置时间（周限额冷却上限 24h，每天最多试探 1 次；发 `配额` 即时校准解锁）；卡片顶栏副标题展示当前实际使用的模型简称（如 `Sonnet 5.5` / `Neon 4`）。

---

## 一、飞书开放平台配置

完整图文步骤见 **[FEISHU_SETUP.md](FEISHU_SETUP.md)**，核心要点如下：

1. 在 <https://open.feishu.cn> 创建企业自建应用并启用**机器人**能力，记录 **App ID** 与 **App Secret**。
2. 在「权限管理」开通：
   - 必需：`im:message`、`im:message:send_as_bot`、`im:resource`
   - 推荐：`cardkit:card:write`（CardKit 2.0 实时流式）、`docx:document.block:convert`（官方 Markdown 转云文档）
   - 可选：`im:chat:readonly`（群聊白名单）
3. 在「事件与回调」启用**长连接模式**，订阅事件 `im.message.receive_v1` 并添加卡片回传回调 `card.action.trigger`。
4. 创建版本并发布，进入机器人单聊获取自己的 `open_id`。

---

## 二、本地配置

以 [config.example.json](config.example.json)（DSH / Claude）或 [config.agy.example.json](config.agy.example.json)（Antigravity）为模板创建本地配置文件（`config.json` / `config.agy.json`，均已在 `.gitignore` 中排除）：

### 基础与安全
- `instance`：多实例名称（如 `"agy"`），自动隔离 pid、状态文件、会话映射与日志
- `app_id` / `app_secret`：飞书应用凭证
- `allowed_open_ids`：允许访问的用户 `open_id` 白名单（**强烈建议填写**；留空数组表示允许所有人）
- `allowed_chat_ids`：允许访问的群 `chat_id` 白名单（留空不限制）
- `workdir`：后端任务执行目录（如 `~/Documents/feishu-workspace-dsh`、`~/Documents/feishu-workspace-agy`）
- `session_idle_timeout_min`：会话空闲自动轮换分钟数（默认 `0` = 不按空闲轮换）
- `task_timeout_sec`：单任务超时秒数（默认 `300`，Antigravity 示例为 `1200`）

### 后端选择
- `backend`：`"agy"`、`"claude"`（默认）或 `"dsh"`
- **Antigravity（`agy`）**：
  - `agy_bin`：`agy` 路径（留空自动解析 `PATH` → `~/.local/bin/agy`）
  - `agy_permission_mode`：默认 `"bypassPermissions"`（`--dangerously-skip-permissions`）
  - `agy_model` / `agy_fallback_model` / `agy_effort`：主模型（默认建议 `claude-sonnet-5-5-high`）、备用模型（主模型返回 quota 错误时自动切换，如 `gemini-4-neon-high`）与推理强度（如 `"high"`）
- **Claude Code（`claude`）**：
  - `claude_bin`：`claude` 路径（留空自动解析 `PATH` → `~/.local/bin/claude`）
  - `claude_env`：注入子进程的环境变量字典（LaunchAgent 不读 `~/.zshrc`，`ANTHROPIC_AUTH_TOKEN` 需填在此处）
  - `claude_env_backup`：可选备用认证环境；主 key 非超时失败时自动切换重试一次
  - `claude_permission_mode` / `claude_model`：权限模式（默认 `"bypassPermissions"`）与可选模型名
- **DSH（`dsh`）**：
  - `dsh_bin`：`dsh` 路径（留空自动解析）
  - `dsh_permission_mode`：默认 `"danger-full-access"`
  - 需挂载本地插件 `~/.dsh/profiles/headless/plugins/headless-session.js`（负责持久化会话复用与 `DSH_STREAM_EVENTS=1` 实时事件流）

### 卡片、流式、云文档与媒体
- `streaming_enabled`（默认 `true`）：开启 CardKit 2.0 实时进度与流式正文
- `long_task_notify_sec`（默认 `60`）：长任务分流发新卡阈值（秒）
- `doc_threshold`（默认 `1500`）：超过该字数自动生成飞书云文档
- `doc_button_threshold`（默认 `1200`）：达到该字数且未自动转文档时附带「📄 转存云文档」按钮
- `card_session_actions`（默认 `true`）：卡片底部展示「新建对话」与「历史会话」下拉框
- `card_theme_color`：可选，覆盖机器人默认顶栏配色
- `embed_images_in_card`（默认 `true`）：出站图片优先内嵌进卡片
- `enable_reactions`（默认 `true`）：消息处理期间贴 `Typing` 表情
- `enable_follow_up`（默认 `true`）：单聊结果附加悬浮追问气泡
- `media_auto_send`（默认 `true`）、`media_retention_hours`（默认 `24`，`0` 为用完即删）、`media_max_inbox_mb`（默认 `100`）、`media_max_download_mb`（默认 `30`）、`media_max_send_per_reply`（默认 `5`）

---

## 三、启动与运维

### 安装与测试

```bash
cd /Users/zhaojingtao/Documents/feishu-bridge
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest -q
```

### LaunchAgent 托管（本机双机器人）

```bash
# 重启 DSH 机器人（config.json）
launchctl kickstart -k gui/501/com.dsh.feishu-bridge

# 重启 Antigravity 机器人（config.agy.json）
launchctl kickstart -k gui/501/com.antigravity.feishu-bridge
```

停止托管服务：`launchctl bootout gui/501/<服务名>`（直接 `kill` 会被 `KeepAlive` 拉起）。

### 手动运行

```bash
# 默认实例（config.json）
.venv/bin/python -m feishu_codex_bridge

# 指定配置实例
.venv/bin/python -m feishu_codex_bridge --config config.agy.json
```

> 服务内置 `flock` 单实例保护（`.bridge*.pid`），防止重复拉起同一实例。后台手工运行建议使用 `nohup bash -c 'exec .venv/bin/python -m feishu_codex_bridge' >> bridge.log 2>&1 &`。

---

## 四、常用命令与交互

- **自然对话**：直接发送文字、图片、文件或图文混发消息即可开始执行。
- **免模型直通命令（全后端通用，零 token、不带历史）**：
  - `快捷命令` / `直通命令` / `/help`：列出全部直通命令
  - `配额` / `查配额` / `额度` / `/usage` / `/quota`：直查 Antigravity 剩余配额，并顺带校准 `agy` 主模型冷却表
  - `分析日志` / `分析网络` / `网络分析` / `分析网络日志` / `/netlog`（可附 `YYYY-MM-DD`）：OpenWrt v4ld 当天出口流量占比与异常
  - `网络巡检` / `/inspect`：全网 5 设备状态 + 各 AP 2.4G/5G 客户端汇总
  - `查温度` / `网络温度` / `设备温度` / `/temp`：OpenWrt / 3560CG 机柜温度
  - `查功耗` / `PoE功耗` / `网络功耗` / `/power`：6 台 AP PoE 实测/峰值/额度功耗
  - `查无线` / `无线巡检` / `无线网络` / `/wifi`（可附 AP 短名如 `1F`）：AP 射频与客户端信号
  - `信道扫描` / `扫信道` / `2.4G扫描` / `/scan2g`：2.4G 信道忙闲/干扰/噪声
  - `在线设备` / `在线客户端` / `/clients`：控制器在线客户端清单
  - `查设备 <IP或MAC>` / `查一下 <IP或MAC>` / `/device <IP或MAC>`：查设备归属 AP / SSID / 信号
  - `生成YYYYMM发票` / `开YYYYMM发票` / `/invoice YYYYMM`（严格 6 位年月）：一键生成商业发票 DOCX + PDF
  - `重启agt` / `重启agy` / `/restart-agy`、`重启dsh` / `/restart-dsh`：跨桥同步重启、自身延迟 1.2s 安全重启
  > 仅严格匹配上述命令词与参数格式，普通自然语言对话原样交大模型处理；Antigravity 桌面端亦可通过 `~/.gemini/config/hooks.json` 的 `PreInvocation` Hook（`~/.gemini/config/hooks/direct_dispatch.py`）复用 `feishu_codex_bridge/direct_commands.py` 实现同等 0-token 直通。
- **控制命令（免锁即时响应）**：
  - `/stop`（或「停止任务」「取消任务」）：优雅中止当前运行中的任务并保留已生成内容
  - `/status`（或「任务状态」「查看状态」）：查看当前任务耗时、步骤与排队情况
- **会话管理**：
  - `/new`（或「新会话」「新对话」「重置会话」「/reset」「/clear」）：将当前会话归档到历史（保留前 10 条）并开启全新上下文，同时清空当前工作区的临时附件缓存
  - `/before`（或「上一会话」「恢复会话」）：按时间顺序循环切换历史会话；支持 `/before <续聊内容>` 切回并直接续聊
  - **卡片底部交互**：提供「新建对话」按钮与「历史会话」下拉单选框（点击即切换并弹 Toast，不刷屏）
- **连接自通知**：服务启动后自动恢复悬空中断卡片并发送上线确认；断线超过 15 秒恢复时通知补发，断线超过 60 秒主动提醒。
- **会话存储**：桥接不删除后端原始会话文件——Antigravity 会话由 `agy` 管理，Claude 会话位于 `~/.claude/projects/`，DSH 会话位于 `~/.dsh/sessions/`。

---

## 五、更换 Claude 认证 Token

`claude` 后端的 `ANTHROPIC_AUTH_TOKEN` 保存在本地 `config.json` 的 `claude_env` 中，可用辅助脚本一键同步 `~/.zshrc` 并重启服务：

```bash
cd /Users/zhaojingtao/Documents/feishu-bridge
.venv/bin/python update_token.py
```

---

## 安全说明

- 机器人拥有本机 CLI 执行与文件读写能力，**务必配置 `allowed_open_ids` 白名单**。
- `config.json`、`config.agy.json` 含敏感凭证，已被 `.gitignore` 排除，切勿提交到仓库，建议 `chmod 600`。
