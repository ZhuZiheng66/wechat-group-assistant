# 03 · Google AI Pro 与 Antigravity 完整上车攻略

> 整合群内 11–12 月大量成功/翻车实测 + 2026 年底 X 平台最新一手方案（实测时间截至 2026-12）。

---

## 一、Google 新号防封 4 条基线（注册完立刻做）

群里多位同学遇到“刚注册好的 Gmail 隔天直接停用”，90% 栽在没做基础信用加固：
1. **拒绝接码平台**：用自己的真实手机号（国内 `+86` 可用，关键在于节点不要太脏）或稳定实卡。
2. **注册完 10 分钟内补齐安全项**：立刻开启 **两步验证（2FA / 身份验证器）**、绑定**辅助恢复邮箱**，有条件加 **通行密钥（Passkey）**——这是告诉 Google 你是真人而非批量机刷号的最强信号。
3. **前 48 小时固定节点地区**：不要上午美国、下午新加坡、晚上日本到处跳。
4. **先稳住地区，再碰付款和学生认证**：切忌“日本 IP + 中国/台湾学校 + 美国账单地址”三地大乱炖。

---

## 二、Antigravity（反重力）提示地区不可用 / 403 改区全流程

### 为什么挂了美国/日本节点还是进不去？
因为 Antigravity 校验的是你 Google 账号底层固化的 **「服务条款归属国家/地区（Terms of Service Country Association）」**，以及 **Google Pay 付款资料地区**，而不是单纯看当前代理 IP。国区归属号通常只能用网页版。

### 群友实测“1 小时秒过”改区步骤
1. **自查当前归属地**：打开 `https://policies.google.com/terms`，看页面显示的国家/地区是不是受支持地区（如日本、美国）。
2. **清理冲突的付款资料**：打开 `https://pay.google.com`，如果里面留着中国大陆/香港等不适配的付款资料，在确认无未结订阅的前提下关闭或新建目标地区（如日本/美国）付款资料。
3. **提交官方改区表单**：
   - 目标地区建议选 **日本** 或 **美国**（与你常用干净节点一致）；
   - 原因勾选 **`Other reason`**；
   - 填写群内多名同学实测 1 小时内过审的话术：
     ```text
     i would like to buy Google ai pro and use antigravity for my study and work
     ```
4. **如果被“冷暴力”一周没回**：不要干等，换一套合理说辞（例如“过去一年长期在该地区学习工作”）重新提交一次。
5. **生效后动作**：收到同意邮件后，确认 `policies.google.com/terms` 已变为新地区，再完全退出并重启 Antigravity 登录。

---

## 三、怎么买最划算？（4 种渠道真实对比）

| 渠道 | 成本参考（2026-12） | 优点 | 坑点 / 注意事项 |
| :--- | :--- | :--- | :--- |
| **学生优惠（SheerID）** | 约 30 元/月（日/台区 Pro）或部分区 **1 年免费 AI Plus**（兑期至 **2026-12-31**） | 官方合规、稳、附带云盘与多端权益 | 必须用**个人 `@gmail.com`** 登录（别用 `.edu` 直接登 Google）；学校列表搜不到本校可尝试人工传**学信网在读证明**；港澳区 158 HKD/月不叠学生优惠 |
| **Google One 新号 25% 折扣** | 3 个月约 2–5 美元/月档（App 内随机弹） | 无需学生验证、群友体感额度较宽松 | 下载 Google One App 查看新号弹窗；需绑定可用支付方式 |
| **土耳其区 Ultra 续费** | 2000 里拉 ≈ **280 元人民币/月**（原价 100 刀） | 满血 Ultra 额度 + 2400 Colab 积分，X 实测 12 月仍可按原价续费 | 仅适合已有土区支付环境的老手，新开土区门槛较高 |
| **低价小米 3 个月车 / 成品号** | 约 10 元起 | 试水成本极低 | **随时可能掉订阅**；部分现成黑号**进不去 Antigravity**；只当“短期体验卡”，用满一周额度就算回本 |

### 必看防扣款技巧（领学生优惠必做！）
只要通过 SheerID 领到免费或首期优惠资格，**第一时间去 Google One 订阅管理里点「取消订阅」**！
- 官方规则保证：取消自动续费后，**你已经领到的 1 年/3 个月权益和云盘空间会完整保留到最后一天**，彻底防止到期忘记取消被直接扣走原价月费。

---

## 四、Google AI 会员隐藏福利别浪费（一套会员当两套用）

Google AI Pro 之所以被群友评为性价比 Top 1，是因为除了模型还送 **大容量 Google Drive 云盘、Colab 算力积分** 等。但 2026 年底谷歌把额度拆成了 **Gemini 网页 / Antigravity / AI Studio** 三份，很多人只用 Antigravity 等于白白浪费一半钱！

### 榨干第二份额度神器：`gemini-web-bot`（2026-12 X 高赞开源）
- **原理**：纯本地极简 MCP Server + CLI（GitHub：`M0tasy/gemini-web-bot`，MIT 协议），**只要 Node.js 22+，零 `npm install` 依赖**，不窃取 Cookie/OAuth Token，通过本地回环 CDP（`127.0.0.1:9222`）驱动隔离 Chrome 窗口。
- **能干嘛**：把你已登录的 **Gemini 网页版额度** 变成 Antigravity / Claude Code / Cursor 的**“外置大脑”**！支持自动打包 `git_diff`、超 30KiB 自动打成临时 `.md` 附件上传、支持图片/PDF 和 2–3 个标签页并行思考，**0 主 Agent Token 消耗**。
- **三步上手**：
  1. `git clone` 仓库；
  2. 运行 `node cli.mjs start-chrome`，在弹出的隔离浏览器里登录一次自己的 Google 账号；
  3. 把 `mcp-server.mjs` 配进你的 `mcp.json` 即可调用。

### 额外附赠：Gemini 团队官方 3 个王炸 Skill（`google-gemini/demolab`）
Antigravity / Claude Code / Cursor / Codex 均可安装：
- `gemini-frontend-design`：彻底去掉 AI 页面模板感；
- `deep-research`：多子 Agent 并行核验一手资料出带引用报告；
- `nano-banana-parallax`：做 4K 2.5D 视差故事页。
- 一行安装示例：`npx skills add google-gemini/demolab --skill gemini-frontend-design`

---

## 五、Antigravity 日常防坑清单

1. **别手痒第一时间点更新**：2.40 版本曾导致 `fork` 分支功能挂掉；当前版本干活稳的话先观望两天，等社区确认无回归再升。
2. **装效率增强插件**：群友自研 `antigravity-efficiency`（`https://github.com/Starverse032/antigravity-efficiency`）可减少频繁审批卡死，并方便联动调用 Codex。
3. **防自动压缩失忆**：复杂任务快到上下文上限前，主动让它写一份交接摘要再开新会话，别等它自己糊涂地压缩掉核心目标。
