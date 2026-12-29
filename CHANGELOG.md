# 更新记录（Changelog）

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
