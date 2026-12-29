# 更新记录（Changelog）

## 2026-12-29 — 免模型直通命令体系、主模型冷却记忆、模型简称副标题与运维加固

### 新增与改动
- **免模型直通命令体系**（`feishu_codex_bridge/direct_commands.py`、`bridge.py`）：
  - 新增统一免模型直通模块（DSH / AGY / Claude 全后端通用，零 token、不带历史包袱、免锁执行、自动挂 `Typing` 表情反馈），覆盖全部高频确定性 Skill 命令：
    - `配额` / `/usage` / `/quota`（直调 `agy usage --json`，耗时 ~5s，顺带校准主模型冷却状态）
    - `分析日志` / `分析网络` / `网络分析` / `分析网络日志` / `/netlog`（可选 `YYYY-MM-DD`，遵守 `error.log` 为空只报占比口径）
    - `网络巡检` / `/inspect`（全网 5 设备 + AP 2.4G/5G 频段双表，实测 ~2.9s）
    - `查温度` / `/temp`、`查功耗` / `PoE功耗` / `/power`、`查无线` / `无线网络` / `/wifi [AP]`、`信道扫描` / `/scan2g`、`在线设备` / `/clients`、`查设备 <IP|MAC>` / `/device`
    - `生成YYYYMM发票` / `/invoice YYYYMM`（仅严格 6 位年月直通）
    - `重启agt` / `重启agy` / `重启dsh`（跨桥同步 `launchctl kickstart -k`，重启自身时脱离进程组延迟 1.2s 执行确保先回发确认卡片）
    - `快捷命令` / `直通命令` / `/help`（即时列出全部直通口令）
  - 优先使用含 `paramiko`/`lxml`/`PIL` 的系统 Python（`/opt/homebrew/bin/python3`）并强制 `PYTHONUTF8=1`；Antigravity 桌面端通过 `~/.gemini/config/hooks.json` + `~/.gemini/config/hooks/direct_dispatch.py`（`PreInvocation` Hook）直接复用 `direct_commands.py`，实现桌面端同等 0-token 直通。
- **Antigravity 主备模型自动降级与冷却记忆**（`feishu_codex_bridge/agy.py`、`backend.py`、`feishu.py`、`streaming.py`）：
  - 支持 `agy_fallback_model`（如主模型 `claude-sonnet-5-5-high` 遇到 quota/限流错误时自动切换 `gemini-4-neon-high` 重试一次），收紧 quota 错误正则防误触。
  - 纯内存维护主模型冷却表：精确解析 `Resets in` 倒计时（+30s 缓冲），5 小时限额精准等到重置时刻零撞墙；周限额冷却单次封顶 24h（每天最多试探 1 次，防提前恢复后卡死备用模型）；无时长限流默认短冷却 10 分钟；查 `配额` 时自动同步/解锁冷却。
  - 卡片顶栏副标题展示当前实际使用的模型简称（`short_model_name`，如 `Sonnet 5.5` / `Neon 4`），零额外 I/O。
- **运维与细节修复**（`config.py`、`claude.py`、`bridge.py`）：
  - 日志改用 `RotatingFileHandler`（默认 `log_max_mb=5`、`log_backups=4`，总计约 25 MB 循环覆盖），且仅在交互式 TTY 输出 stdout，消除 launchd 重复双写日志。
  - 移除停止/超时卡片下重复的「接着继续完成」悬浮气泡（卡片底部已有「🔄 接着继续」按钮）。
  - 修复 `claude.py` 单次超时下限 `max(5.0, ...)` 将小超时（如 `timeout=1`）强拉到 5s 的问题，全套测试提速并消除超时竞态。
- **测试**：新增 `tests/test_direct_commands.py` 及冷却/日志/副标题/气泡用例，全套 **194 项测试通过**。

## 2026-12-29 — 飞书输出全面升级：Card JSON 2.0、CardKit 流式打字机、双端兼容与长任务全生命周期保障

### 新增与改动
- **Card JSON 2.0 视觉与手机/电脑双端兼容重构**（`feishu_codex_bridge/feishu.py`、`media.py`）：
  - 全链路统一为 Card JSON 2.0（`schema: "2.0"`），普通文本卡片采用 `width_mode: "default"` 防桌面过宽，含表格/代码块/折叠面板/多图卡片自动切换 `fill`；底部操作栏统一 `flex_mode: "flow"` + `width: "auto"`，电脑端横排、手机端自动折行不挤压。
  - 表格改用 Card JSON 2.0 原生 `table` 组件并开启首列冻结（`freeze_first_column: true`），修复代码块内 `|`、行内代码（含双反引号）及转义 `\|` 被误拆列的问题，表格内图片单元格安全渲染且不丢失原图；单卡超出 5 表上限自动降级为原生 Markdown 表格。
  - 新增语义化顶栏配色（运行中 `indigo` / 正常 `blue` / 预警超时停止 `orange` / 错误 `red` / 云文档 `turquoise`）、首行 `#`/`##` 智能标题提炼（≤22 字防手机挤行）、右上角耗时与状态胶囊（`text_tag_list`）。
  - 超过 35 行的超长代码块自动收进 `collapsible_panel` 折叠面板；`file://` 死链自动净化为行内代码；内置 28KB / 180 递归组件红线保护与代码块安全分卡（防超长单行递归与 `doc_threshold=0` 死循环）。
  - 图文一体内嵌：新增 `upload_outgoing_images_for_card()`，正文 `![alt](本地路径)` 原位替换为 `![alt](img_key)`（不误匹配同名远程 URL），非原位图片支持单图 `img` 与多图 `img_combination`（`double` / `triple` / `bisect` / `trisect`）；走云文档/分卡/降级纯文本路径时自动按 `image_key` 补发，确认投递后再清理 `.feishu_outbox/`。
  - 云文档升级：默认自动转文档阈值保持 `1500` 字，`1200~1500` 字附底部「📄 转存云文档」按需按钮；摘要改为语法安全的首段+章节目录（纯代码/纯表格输出结构化说明）；优先调用飞书官方 `docx/v1/documents/blocks/convert` + `document_block_descendant.create`（自动剥离表格只读 `merge_info`），未开权限时自动降级本地增强版行内富文本+代码语言高亮解析。
- **CardKit 2.0 纯事件驱动流式打字机与长任务保障**（`feishu_codex_bridge/streaming.py`、`proc.py`、`agy.py`、`claude.py`、`dsh.py`、`bridge.py`）：
  - 收到消息毫秒级贴 `Typing` Reaction 并在完成后撤销，消灭「收到指令」纯文本刷屏；单聊回复附加 `push_follow_up` 悬浮追问气泡。
  - 新增 `TaskStreamSession`：纯事件订阅驱动（无空闲定时轮询、无误报阻塞警告），出站网络刷新统一异步派发且不阻塞事件读取线程；已完成步骤以 `insert_before` 动态插入「左置定宽绿勾+耗时 + 右侧原生单行省略」双列组件（零重刷，连续失败达上限自动一次性全量同步防无限重试），下方配轻量灰色 `active_step_md`（不重复展示指令引用）与严格 Append-Only `stream_md`（超 3800 字末尾追加提示并冻结）；优先使用 CardKit 2.0（`streaming_mode: true`），无 `cardkit:card:write` 权限时自动降级 `im.v1.message.patch`；「停止任务」按钮采用卡片底栏两段式确认（点击后原位切换为左侧蓝色主按钮「继续运行」+ 右侧「确认停止」，10s 未操作自动收起，防双击误触），并修复图文混发文件（`post.files`）附件解析。
  - `agy` / `claude` / `dsh` 全后端统一实时事件流与一行行工具轨迹展示（DSH 通过 `headless-session.js` 订阅 `session/event` 与 `agent/assistant-stream` 在 `DSH_STREAM_EVENTS=1` 时向 stderr 输出结构化事件）；各机器人按专属主题色区分顶栏（DSH `carmine` / Antigravity `turquoise` / Claude `blue`，支持 `card_theme_color` 覆盖），完成后在折叠面板保留完整执行轨迹、顶栏展示总耗时；全后端通过 `proc.terminate_process_group()` 实现两段式优雅停止（先 `SIGTERM` 等待 1.5s 收尾，超时再 `SIGKILL` 整组清理）并保留已生成部分正文。
  - 长任务专项保障：>60s 完成时原进度卡收口为带状态语义图标的紧凑摘要并新发引用回复结果卡以触发手机/电脑推送；支持免锁 `/stop`、`/status` 命令、排队透明化卡片与「取消排队」、超时/停止后「🔄 接着继续」断点续跑，以及服务重启时自动将悬空进度卡更新为中断态并附「🔄 重试原指令」按钮。
- **配置与测试**：
  - 同步更新 `config.example.json`、`config.agy.example.json`、`AGENTS.md`。
  - 新增 `tests/test_feishu_output_v2.py` 覆盖全部新能力。

## 2026-12-29 — 「历史会话」下拉直达与前 5 个历史会话按时间顺序保留

### 新增与改动
- **多历史会话持久化与循环切换**（`feishu_codex_bridge/bridge.py`）：
  - 将 `.feishu_sessions*.json` 中各后端分区的 `previous` 升级为最多保留 **5 条**的历史列表（兼容平滑读取旧版单条 `previous` 字典与早期 `history` 列表），按真实 `active_at` 时间由新到旧保留最近 5 个历史会话、自动淘汰更早记录。
  - 连续点击卡片「上一会话」按钮或发送 `/before` / 「上一会话」时，按时间顺序依次向前切换并在遍历完后自动循环回到最新会话；纯切换通过独立的 `switched_at` 防空闲超时误触发，不覆盖各会话原始 `active_at`。
  - 在目标会话里发送新消息或执行 `/new` 时，自动按真实时间重新排序并裁剪为前 5 条。
  - 卡片底部将「上一会话」按钮替换为「历史会话」`select_static` 下拉单选框（列出当前 + 前 5 个历史会话摘要，在客户端本地展开浏览避免连点触发飞书频控，选中后一步直达并仅弹 Toast，不再在聊天区重复发切换消息）；旧卡片「上一会话」回调仍保持兼容。
  - 会话摘要改为锁定首条有效用户文字（不再被后续追问或 `[图片 x1]` 等占位覆盖）；首轮仅发图片/文件时自动从 AI 回复标题或首句补填摘要。
- **测试与文档**：
  - 更新并补充 `tests/test_bridge.py` 与 `tests/test_card_actions.py` 单元测试，覆盖前 5 条保留与淘汰、连续循环切换、`/new` 后循环与中途 `/new` 保序、旧格式兼容迁移与卡片按钮连续点击。
  - 同步更新 `README.md` 与 `AGENTS.md`。

## 2026-12-24 — 新增 `/before` 命令：在当前与上一个会话之间轮换续聊

### 新增与改动
- **最近会话映射持久化**（`feishu_codex_bridge/bridge.py`）：
  - 在 `.feishu_sessions*.json` 的各后端分区中仅维护当前会话与最近 1 个旧会话 `previous`（含会话 ID、最后活跃时间与消息摘要），并改用临时文件 + `os.replace` 原子写盘与线程锁保护。
  - 执行 `/new` 等重置命令、空闲超时自动轮换，或 `agy` 回调更新为新会话 ID 时，自动把旧会话记为 `previous`。
- **`/before` 会话轮换命令**：
  - 支持 `/before`（大小写不敏感）及「上一个会话」「恢复上一个会话」等中文别名，适用 `agy` / `dsh` / `claude` 全部后端，各后端分区相互隔离。
  - 在当前会话与 `previous` 之间轮换切换（再次发送 `/before` 可切回原会话）；若当前会话已过 `session_idle_timeout_min` 尚未开启新会话，则先刷新 `active_at` 重新激活。
  - 支持 `/before <续聊内容>` 直接切换并在上一个会话上下文中继续处理消息。
- **测试与文档**：
  - 在 `tests/test_bridge.py` 新增 6 项单元测试，覆盖重置后恢复、当前/上一个轮换、旧 `history` 平滑迁移、空闲超时双路径、`agy` 回调保 `previous` 与 `/before <内容>` 续聊，全套 105 项测试通过。
  - 同步更新 `README.md` 与 `AGENTS.md`。

## 2026-12-22 — 图片与文件（PDF / Office）双向收发、自动资源清理与卡片图片修复

### 背景与目标
- 原桥接实现只解析纯文本与富文本文字，图片（`image`）、文件（`file`）及富文本内嵌图片会被拦截或丢弃；出站侧也仅支持纯文本、交互卡片和飞书云文档，无法把 AI 生成的图片或 PDF/Office 交付物传回飞书。
- 新增双向媒体收发能力的同时，必须严格管理本地下载缓存的生命周期，防止临时文件越积越多占满磁盘。

### 实现细节

#### 1. 新增媒体模块 `feishu_codex_bridge/media.py`
- **入站附件提取与下载**：
  - `extract_attachments()`：解析 `image`、`file` 及 `post`（兼容平铺与按语言包裹结构）里的 `image_key` / `file_key`，去重保序，纯本地解析不触发网络请求。
  - `download_attachment()` / `download_event_attachments()`：调用 `im.v1.message_resource.get` 下载到 `<workdir>/.feishu_inbox/`；对文件名做路径穿越净化（屏蔽 `../`、反斜杠与特殊字符）；对无后缀文件按文件头魔数嗅探扩展名（PNG/JPG/GIF/WEBP/BMP/PDF）；按流分块读取并校验 `media_max_download_mb`（默认 30 MB）；采用 `.tmp` 临时文件 + `os.replace` 原子落盘，失败立即删临时文件。
  - `build_prompt_with_attachments()` / `format_ack_summary()`：把本地路径注入后端 prompt，同时向用户展示简洁确认文案（如 `[图片 x1]`、`[文件: report.pdf]`）。
- **出站图片与文件回传**：
  - `extract_outgoing_media()`：扫描 AI 回复中的 Markdown 图片/链接、反引号路径和绝对路径，解析 `file://` URI（处理 URL 编码与 `#L` 锚点）与相对工作目录路径；仅匹配图片（`.png/.jpg/.jpeg/.gif/.webp/.bmp`）与交付类文件（`.pdf/.docx/.doc/.xlsx/.xls/.pptx/.ppt/.zip/.csv`），自动跳过代码文件、外链 URL 及 `.feishu_inbox/` 内的入站原附件（防止回传用户刚发来的文件）；按出现顺序去重并受 `media_max_send_per_reply`（默认 5）限制。
  - `upload_image()` / `send_image()`：校验 10 MB 上限，经 `im.v1.image.create` 上传后发 `msg_type="image"` 消息。
  - `upload_file()` / `send_file()`：校验 30 MB 上限，按扩展名映射飞书 `file_type`（`pdf`/`doc`/`xls`/`ppt`/`mp4`/`opus`/`stream`），经 `im.v1.file.create` 上传后发 `msg_type="file"` 消息。
  - `send_outgoing_media()`：逐个回传；若文件位于桥接专属临时目录 `.feishu_outbox/` 内则上传成功后立即删除，其它路径（用户的正式发票、病历、项目文件等）绝不删除。
- **多层临时资源自动清理**：
  - `cleanup_inbox()`：支持 **TTL 过期删除**（`media_retention_hours`，默认 24 小时）+ **总容量硬上限 LRU 淘汰**（`media_max_inbox_mb`，默认 100 MB，按 mtime 从旧到新删）+ 残留 `.tmp`（超 10 分钟）清理 + 空目录回收；支持 `keep_paths` 保护当前正在执行轮次的附件不被误删。
  - `clear_inbox()`：清空 `.feishu_inbox/` 与 `.feishu_outbox/`（支持 `keep_paths`）。
  - `remove_files()`：当 `media_retention_hours <= 0` 时，每轮任务结束在 `finally` 中立即删除该轮下载的附件（用完即删模式）。
  - `start_inbox_cleaner()`：后台守护线程每 30 分钟定期清扫一次。

#### 2. 桥接主流程集成 `feishu_codex_bridge/bridge.py`
- 调整校验顺序：先纯本地提取文字与附件元数据 → 空内容直接提示 → **先过 `is_allowed()` 白名单校验再下载附件**（防止未授权用户触发落盘）。
- 服务启动时自动执行一次 `cleanup_inbox()` 并启动 `start_inbox_cleaner()` 守护线程。
- 「新会话」命令（`handle_commands()`）与空闲超时轮换（`_shared_session_id(..., on_rotate=...)`）均自动触发 `clear_inbox()`。
- 任务完成后先 `send_card()` 再 `send_outgoing_media()`；若部分回传失败（如权限未开或超大小上限）给出明确错误提示。

#### 3. 修复飞书互动卡片含非 `image_key` 图片语法导致发送失败 `feishu_codex_bridge/feishu.py`
- 现象：当 AI 回复中包含本机路径的 Markdown 图片语法（如 `![图](/path/to/a.png)`，甚至写在行内反引号里）时，飞书卡片接口会报 `code=230099 / ErrCode: 11310 (the card contains images but no imagekey is passed in)` 并丢弃整张卡片。
- 修复：
  - 新增 `_sanitize_card_markdown()`，在 `_md_to_card_elements()` 与 `send_doc_card()` 渲染前把非 `img_` 开头的 Markdown 图片标记改写为安全文本/外链，合法 `img_*` 保持原样。
  - `send_card()` 调飞书接口返回失败时，自动降级调用 `send_text()` 兜底，避免丢回复。

#### 4. 配置、文档与测试
- 更新 `config.example.json`、`config.agy.example.json`、`FEISHU_SETUP.md`（补充 `im:resource` 权限）、`README.md`、`AGENTS.md`。
- 新增 `tests/test_media.py`（11 项用例）与 `tests/test_feishu_doc.py` 卡片图片净化/降级用例（2 项），全套 99 项单元测试全部通过。
- 实测 `config.agy.json` 与 `config.json` 两个机器人的图片上传/下载与 PDF 文件上传均成功，并已重启 `com.dsh.feishu-bridge` 与 `com.antigravity.feishu-bridge` 上线生效。
