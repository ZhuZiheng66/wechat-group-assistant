# 群知 · 微信群助手

Windows 本地运行的微信群助手：群历史答疑、AI 上下文规划、本地 Markdown 知识库、引用/近期图片识别、每日精华/周报预览、发群硬门限流防重与 Codex 重置实时监测。

## 核心能力

- **多群隔离与真实 `@` 触发**：支持多群独立配置，按不可伪造的 `sender_id` / `mentions` 识别真实 `@`，回复原群、历史检索绝不跨群。
- **发群硬门与账本去重（`send_guard.py`）**：
  - 真实发群出口前的代码级硬门，支持**全局 / 单群每小时滑动窗口限流**（默认全局 30 条/时、单群 12 条/时，可在 Web 设置调整）；
  - **短时间相同/高度相似内容去重防刷屏**（默认 300s 窗口、0.88 相似度阈值），拦截重复草稿且不阻塞队列；
  - SQLite `send_records` 发送账本记录时间、目标群、触发源、状态与拦截原因；
  - 管理员权限校验（`is_admin_sender`）严格只认不可伪造的 `sender_id`，绝不认群昵称。
- **`@` 触发短窗聚合防拆批**：
  - 支持按群配置 `aggregate_window_sec`（默认 `0` 立即回复；推荐 `15–20` 秒），同一成员在窗口内连发的多条补充消息/图片会合并为一次请求统一作答，避免连续刷屏。
- **独立定时调度器 + Codex 重置实时监测（`task_scheduler.py` / `codex_watch.py`）**：
  - 轻量独立调度器支持 `interval` 与标准 5 字段 `cron` 周期、随机抖动防风控、**连续失败 5 次自动熔断暂停**（Web 控制台可一键重置），完全不污染日常问答上下文；
  - **数据源 1（零门槛默认）**：轮询 OpenAI Status 官方 JSON（`https://status.openai.com/api/v2/summary.json`）及可配置的公告/RSS/Atom URL 列表，检测涉及 `Codex` 的额度重置、限流解除与重大异常恢复；
  - **数据源 2（可选本地只读探针）**：支持配置自定义只读探测命令（输出含 `remaining_pct` 与可选 `reset_at` 的 JSON），自动识别“非自然周期的额度突增重置”；
  - **防刷屏与安全默认**：事件按 `event_key` 持久化 **24 小时去重**；默认关闭自动发群（仅写本地通知并在 Web 控制台预览，支持人工确认入队），需显式开启 `codex_watch_auto_send` 才会自动发群。
- **发送通道与安全默认**：
  - 后台 DLL 发送仅适配微信 **4.1.10.27 x64**，不占用键鼠；前台 OCR 专机模式适配微信 4.1/4.2 并校验窗口标题与发送按钮；
  - 支持 Chat Completions 兼容接口；默认暂停、关闭发送，周报/日报/暖群/Codex 提醒默认仅预览不自动发群。

## 快速开始

安装 Python 3.12 x64 和 Git，运行：

```powershell
powershell -ExecutionPolicy Bypass -File setup.ps1
```

完整安装、微信接入、图片配置、使用与排错见 [使用说明](index.html)（下载后用浏览器打开）。

## 跟随微信常驻（Windows）

先完成安装、微信接入和群授权。在仓库根目录运行以下命令，保持 PowerShell 窗口打开。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\keepalive.ps1
```

- 默认每 15 秒检查当前登录会话的 Weixin / WeChat。助手退出时重新启动，连续 4 次健康检查失败时仅重启命令行匹配本目录绝对路径的助手。重启退避上限 5 分钟。日志在 `private/keepalive.log`，每 1 MiB 轮转并保留一份旧日志。
- 微信退出后暂停巡检，原助手保留。按 Ctrl+C 停止守护，再按需停止助手。脚本不会启动微信、更改暂停或群授权、切换发送方式或加载桥接。需使用后台桥接时仍须按使用说明提前配置并启动兼容客户端。
- 希望开机登录后自启，可在仓库根目录运行下方命令复制快捷方式目标，按 Win+R 打开 `shell:startup`，新建快捷方式并粘贴目标。移除该快捷方式即可取消。无需修改注册表或计划任务。

```powershell
('powershell.exe -NoProfile -WindowStyle Minimized -ExecutionPolicy Bypass -File "' + (Resolve-Path .\keepalive.ps1).Path + '"') | Set-Clipboard
```

在另一个终端运行 `Invoke-RestMethod http://127.0.0.1:8765/api/health | ConvertTo-Json -Depth 4`。该只读端点仅限本机，免令牌，返回进程、微信进程检测结果、看门狗及各线程心跳年龄、连续错误和重启次数。线程退出后按 2 至 60 秒退避重启，卡住时不再创建第二个投递线程。目录事件不可用时改用周期同步。遇到 `degraded=true` 请查看对应线程和控制台连接状态。进程健康不能证明微信已登录、模型可用或消息已送达。中途退出的发送会记为 `uncertain`，需要人工核对，不自动补发。

## 群记忆与知识库

把可跨群共享的 FAQ 放进 `knowledge/` 或已配置的知识库目录。支持 UTF-8、带 BOM 的 UTF-16 和 GB18030，跳过损坏或超过 512 KiB 的文件。日报按群分目录。非标准群 ID 的新目录使用哈希，旧版目录需核实归属后手动迁移。

新增同步消息按群与来源提供的稳定发送者 ID 计算匿名编号，只累计活跃条数、固定技术主题和反复出现的表达偏好。手工导入、本人及无 ID 的消息不参与统计，已有记录不回填。原始聊天记录仍由原有历史检索模块保存在本地数据库。

解除暂停后，每分钟在 `private/memory/<群标识哈希>/` 更新 `MEMORY.md`（最近七天话题）和 `MEMBERS.md`（匿名统计）。管理员在同目录 `RULES.md` 填写可公开的群定位和共识，自动更新会保留该文件。整理过程不调用模型或发群工具。普通答疑会把群索引、当前提问者的统计标签及命中的知识片段作为参考交给已配置的模型。连续群聊总结不注入这些资料。请先确认成员授权和模型端数据处理范围。

## 测试

运行单元测试：

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

## 目录与模块说明

- `core.py`：配置管理、SQLite 数据层、AI 上下文规划、答疑与日报/周报/暖群生成。
- `send_guard.py`：发群硬门（滑动窗口限流、相似度去重、`send_records` 账本与 `sender_id` 权限校验）。
- `task_scheduler.py`：独立定时调度器（interval / cron、随机抖动、5 次连续失败熔断）。
- `codex_watch.py`：Codex 重置与服务状态实时监测器（OpenAI Status + RSS/公告 + 本地探针 + 24h 去重）。
- `connectors.py` / `message_events.py` / `transport.py` / `background_transport.py`：消息同步、入站队列与聚合、安全发群通道。
- `knowledge_base.py` / `knowledge/`：本地或自定义目录 Markdown 知识库（热加载、按群隔离日报）。
- `app.py` / `static/` / `templates/`：仅监听 `127.0.0.1:8765` 的本地 Web 控制台。
- `native_bridge/`：后台桥接源码；`tests/`：单元测试；`private/`（本地密钥与消息）和 `vendor/`（第三方依赖）均已 `.gitignore`，不会提交。

## 边界

这是依赖客户端内部实现的实验性工具，并非微信官方接口；客户端更新可能失效，不能保证账号不受平台限制。请仅接入有权处理的群数据。相关消息片段和引用图片会发往你配置的模型服务。

不分发微信程序、聊天记录、凭据和第三方生成代码。第三方项目的许可与来源见使用说明。
