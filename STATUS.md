# 微信群助手项目状态

## 2026-12-30 雷达选题调整

面向学生和普通 AI 用户，优先学习、办公、找资料、创作、小项目工具及主流产品动态。过滤接口聚合网关、底层运行时与专业运维项目。每期 3–5 条，含编号每条不超过 150 字。不足 3 条时跳过，自动发送保持默认关闭。

固定同一批 95 条公开线索回放，旧版入选 9 条，新版入选 7 条，其中 6 条匹配日常场景。独立合成样本验证模型发布和读书笔记工具排在高热度后端 SDK 前面。Windows 全量 pytest 112 项通过，控制台 JavaScript 语法检查通过。

## 2026-12-30 架构与功能验收

运行代码版本为 e2b5202。Windows 本机使用 Python 3.12.10，pytest 8.4.2 全量回归通过 97 项。未增加依赖。静默重启后两次检查 /api/health，七个工作线程与看门狗正常，连续错误均为零。即时预览实跑取得 8 条公开线索，生成 4 条，最长含编号 113 字，无短报写入或投递入队。未向真实群发送验收消息。长期稳定性仍需观察。

| 设计参考 | 本项目做法 | 回归证据 |
| --- | --- | --- |
| [OpenClaw 退避与幂等](https://docs.openclaw.ai/concepts/retry) | 持久化模型请求的下次执行时间，权限错误终止，发送结果未知时不补发 | test_upgrade.py、test_resilience.py |
| [OpenClaw 队列](https://docs.openclaw.ai/concepts/queue) | 沿用同群同成员消息聚合，两个答疑线程竞争领取，投递保持单线程 | test_enhancements.py、test_upgrade.py |
| [OpenClaw 记忆检索](https://docs.openclaw.ai/concepts/memory) | 短期记录、匿名偏好和长期知识分层，结合 FTS5、中文分词、实体及标题权重，无向量服务 | test_kb_daily_warmup.py、test_upgrade.py |
| [AstrBot 的平台与能力分离](https://github.com/AstrBotDevs/AstrBot) | 保留消息通道与业务逻辑的边界，独立处理公开信源和短报，预览入口不接发送队列 | test_transport.py、test_community_ops.py、test_upgrade.py |
| [Hacker News 数据字段](https://github.com/HackerNews/API) | 积分、评论和 GitHub 日增星数只作热度信号，另看具体用途、发布时间和来源，限制单一信源占比 | test_upgrade.py |

## 接手时检查

先运行只读健康检查，再看 README 中的队列与雷达规则。新增的 incoming_jobs.retries 列在启动时幂等补齐。服务仅监听本机 8765，服务日志最多保留当前文件和三份备份。即时预览命令为 .\.venv\Scripts\python.exe -X utf8 ai_radar.py --preview。网络或模型不可用时不保证能产出短报。X 依赖公开索引，无法保证每轮都有可采纳的帖子。
