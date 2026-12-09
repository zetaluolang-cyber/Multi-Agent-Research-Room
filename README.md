# S.H.E.N.R.E.N. Lab · Multi-Agent Research Room

让多家厂商的 AI 在同一个群聊里直接讨论，人类做 PI，而不是消息转发器。

![界面截图](docs/screenshot.png)

仓库里有两个工具，共用同一套厂商适配器：

| 工具 | 用途 | 入口 |
|---|---|---|
| `room/` | 群聊应用：普通群聊、独立审查、自主讨论，带共享研究记忆 | `python -m room` |
| `collab/` | 批处理：对一份方案文件跑一轮"盲审 → 交叉 → 归纳" | `python -m collab.round` |

## 快速开始

```bash
pip install -r requirements.txt

# 先用离线的模拟成员熟悉界面，不花钱
python -m room --config room.demo.toml --data data-demo
# 打开 http://127.0.0.1:8765
```

接真实模型时编辑 `room.toml`，然后 `python -m room`。两条路线可以混用：

- **订阅套餐**：`kind = "cli"`，调用本机已登录的 `claude -p`、`codex exec --skip-git-repo-check -`、`gemini -p ''`。
- **API**：`kind = "anthropic" | "openai" | "gemini"`，密钥从环境变量读取（`ANTHROPIC_API_KEY`、`OPENAI_API_KEY`、`GEMINI_API_KEY`）。DeepSeek 等兼容接口用 `kind = "openai"` 加 `base_url`。

密钥不写进配置文件，不进日志，也不进群聊记录。

## 界面语言 / 日本語

`room.toml` 的 `[room]` 里写 `language = "ja"`，界面、调度器的状态消息、纪要小节标题都会变成日语，成员也会被要求用日语回答（默认 `"zh"`）。只想临时切换界面，在地址后加 `?lang=ja` 或 `?lang=zh`。

日本語デモ（台本どおりに進む模擬メンバー、費用ゼロ）：

```bash
python -m room --config room.demo.ja.toml --data data-demo-ja
```

「独立レビュー」を選んで何か送信すると、ブラインドレビュー → 相互討論 → 議事録の流れを確認できます。スクリーンショットは `docs/ja/` にあります。

## 远程访问（Tailscale）

在跑着群聊服务的电脑上，用 Tailscale 把本机端口转发到你的 tailnet，手机和其他电脑就能打开同一个群聊。

1. 在 `room.toml` 里写上允许访问的 Tailscale 登录名：

   ```toml
   [remote]
   allowed_users = ["you@example.com"]
   ```

2. 启动服务，再开转发：

   ```bash
   python -m room
   tailscale serve --bg 8765
   ```

3. 在装了 Tailscale 的手机或电脑上打开 `tailscale serve status` 显示的 `https://<机器名>.<tailnet>.ts.net` 地址。

工作方式和边界：

- **服务仍然只监听 `127.0.0.1`。** 远程流量全部经过 `tailscale serve`，它会附上访问者经过验证的 Tailscale 登录名，服务据此放行或拒绝。
- **`allowed_users` 留空时只有本机能用。** 同一个 tailnet 里的其他人、被共享了这台机器的人、带标签的设备，都会收到 403。
- **不要用 `tailscale funnel`。** 那是公网入口，不带身份信息，会被全部拒绝。
- **本机上的其他程序不受这层限制。** 直接访问 `127.0.0.1:8765` 的请求一律视为本机用户。
- 模型的命令行工具和登录态都在这台电脑上，远程设备只是界面。电脑睡眠或关机后群聊就停了。

`tailscale serve` 的参数在不同版本间变过，以 `tailscale serve --help` 为准。这条链路我没有在真实的 tailnet 上测过，只用模拟的转发请求头验证了放行和拒绝逻辑。

手机上是单栏布局，左上角按钮打开群聊和成员列表，右上角"面板"打开任务状态、待批准的修改和纪要。

## 三种模式

| 模式 | 行为 | 结束条件 |
|---|---|---|
| 普通群聊 | 被 @ 的成员回复；不 @ 则启用的成员各回复一次。模型之间的 @ 会被跟进 | 没有人再被点名，或达到上限 |
| 独立审查 | 第一阶段并行盲审，成员互相不可见；第二阶段公开全部意见后交叉讨论；最后出纪要 | 流程走完 |
| 自主讨论 | 成员轮流发言，可以反驳和点名 | 所有成员都回复 `[DONE]` 或 `[PASS]`，或达到上限 |

讨论进行中可以随时插话、暂停、恢复、强制停止。插话里 @ 的成员会优先发言。

## 调度规则

发言顺序由代码决定，模型只能提出请求（@ 某人、`[PASS]`、`[DONE]`）。

- 下一位发言者：PI 插话点名的人 > 上一位发言者点名的人 > 轮转。
- 每次任务有发言次数上限和 Token 上限，默认值在 `room.toml`，发言上限可在界面上改。
- 两个成员连续互相点名时，调度器会让第三个成员插入。
- 与自己上一条几乎相同的回复会被丢弃。
- 成员调用失败或超时会在群里显示；同一任务内失败两次的成员被移出该任务，其他人继续。

## 共享研究记忆

数据目录（默认 `data/`）下的 `workspace/` 是独立于厂商的项目记忆，Markdown 加 git：

```
workspace/
├── USER_PROFILE.md          不会发给模型
├── agents/<成员id>.md        只发给对应成员
├── projects/<项目>/
│   ├── PROTOCOL.md  DECISIONS.md  OPEN_QUESTIONS.md   ← 默认每轮发给模型
│   ├── HYPOTHESES.md  RELATED_WORK.md  EXPERIMENTS/  REVIEWS/
└── meetings/                模型写的纪要，标注"未经 PI 批准"
```

三种数据是分开的：

| 数据 | 位置 | 谁能改 |
|---|---|---|
| 原始讨论记录 | `room.sqlite` 事件表 | 只追加 |
| 讨论纪要 | `workspace/meetings/` | 模型生成，标注未批准 |
| 正式项目资料 | `workspace/projects/` | 只有 PI 批准后才写入 |

模型不能直接改文件。它在消息里写一个 `proposal` 代码块，界面右侧出现"批准 / 否决"；批准后内容**追加**到目标文件末尾，带提出者、时间和来源事件号，并提交一次 git。追加而不是覆盖，所以不会抹掉别人的内容。路径被限制在当前项目目录内的 `.md` 文件。

## 为什么自研

调研了四个候选项目（2026-12-08）：

| 项目 | 状态 | 模型间真交互 | CLI 后端 | 盲审 | 共享记忆 | 预算上限 | 结论 |
|---|---|---|---|---|---|---|---|
| microsoft/autogen | 2026-11-20 已归档，不再维护 | 是 | 否 | 否 | 否 | 是 | 不能作为新项目的基础 |
| QZXP27/ai-roundtable | 3 次提交，AGPL-3.0 | 是，固定轮转 | 是 | 否 | 否 | 否 | 技术栈最接近，但核心约 450 行，缺的比有的多；AGPL 会限制再发布的许可证 |
| ai-automation-tools/roundtable | 单人维护，Windows 优先 | 是 | 是（每个 CLI 自己轮询 MCP 服务） | 否 | 否 | 仅轮数 | 架构方向不同，改造成本高 |
| Houchen181/parallax | 8 次提交，MIT | 是，支持 @ | 否，仅 API | 否 | 否 | 否 | 界面最成熟，可当日常多模型聊天客户端用 |

没有一个支持"盲审后再公开"和"经人批准的共享记忆"，这两项是这里的核心需求。以上信息来自各仓库的 README 页面，没有逐行审读源码。

## 相对原始设想的取舍

- **前端是单个 HTML 文件，没有用 React。** 不需要构建步骤，MVP 阶段改起来快。界面复杂之后再换。
- **成员的增删和配置在 `room.toml` 里做**，界面上只能勾选谁参与当前群聊。
- **费用只在配置了单价（`price_in` / `price_out`）时计算**，否则显示"未知"。CLI 路线拿不到 Token 数，用字符数估算并标 `≈`。
- **每一轮都把完整群聊记录发给模型**，没有做压缩。很长的群聊会变贵，建议一个议题开一个群聊。

## 已知限制

- **真实厂商接口没有实测过。** 所有测试用的是离线模拟成员。Anthropic、OpenAI、Gemini 的调用参数对照已安装的 SDK 检查过签名；Codex 和 Gemini 命令行的参数没有验证，不对就改 `room.toml` 里的 `command`。
- **CLI 成员是带工具的 Agent，而它读到的提示词里包含其他模型的发言。** 适配器默认在一个空的临时目录里启动它们。建议在各 CLI 自己的设置里关掉不需要的工具权限。
- **本机访问没有登录验证。** 服务只监听 `127.0.0.1`；远程访问只走 Tailscale，见上文。不要用其他方式把端口暴露出去。
- **API 路线的模型不联网**，文献核查仍不可靠。CLI 路线的模型通常自带搜索。

## 测试

```bash
python -m pytest tests -q
```

覆盖：@ 解析（含中文别名）、三种模式的流程、盲审隔离、预算上限、互相点名保护、重复回复丢弃、成员故障、暂停与停止、插话优先、修改提议的批准流程和路径限制、远程访问的放行与拒绝。

## 批处理评审（collab）

```bash
python -m collab.round all --round 1 --proposal proposal/v1.md
```

评审者在 `reviewers.toml` 里配置，结果写入 `reviews/round-N/`，裁决记在 `decisions.md`。
