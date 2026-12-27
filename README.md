# 双 AI 辩论室 · Dual AI Debate Lab

一个 Windows 桌面小工具（Python + PySide6）：让 **ChatGPT** 和 **DeepSeek** 同屏对谈，你当主持人。

- 左侧 **ChatGPT · 正方**：走本机 Codex CLI 的 ChatGPT 登录态（不需要 OpenAI API Key）
- 右侧 **DeepSeek · 反方**：走 DeepSeek 官方 API
- 底部控制台：辩题、双方立场、轮数、字数、模型、开始 / 暂停 / 继续 / 终止、主持人插话、话题聊天
- 两个模式一键切换：**辩论模式**（正反方轮流立论、反驳）⇄ **聊天模式**（和两个 AI 像群聊一样随便聊）

打开后默认待机，只在你点「开始」时才发起请求。你是主持人，不用在两份网页之间来回复制粘贴。

## 功能

| 功能 | 说明 |
| --- | --- |
| 自动辩论 | 双方轮流发言、互相反驳，共享完整上下文（包括主持人插话） |
| 聊天模式 | 三个人一个聊天室，GPT 先开口，DeepSeek 接话，双方能看到对方说的每一句 |
| 实时显示 | 每句发言立刻出现在对应栏，带时间、用时、字数；不等辩论结束 |
| 主持人插话 | 随时加入讨论，写进共享上下文；正在思考的一方忽略本次插话，下一位发言者会看到 |
| 暂停 / 继续 | 暂停后不再发起新请求（在途的那次会显示完），继续才接着走 |
| 终止 | 丢弃在途结果，不进入下一轮，回到待机 |
| 自动存档 | 每场辩论 / 聊天一个独立 TXT，每次发言后立即落盘（`debate_records/`） |
| 独立评审 | 辩论结束后，可分别请 ChatGPT、DeepSeek 当评审审阅整场；双方只看到同一份原始记录，彼此看不到对方的评审 |
| 完整报告 | 把「原始记录 + ChatGPT 评审 + DeepSeek 评审」整合导出为 Markdown 或 TXT |
| 轮数限制 | 最大轮数、每次发言字数都可自己设 |

## 环境要求

- Windows 10 / 11（其他平台未测试）
- Python 3.10+（开发用 3.12）
- [Codex CLI](https://github.com/openai/codex)：安装并用 ChatGPT 账号登录，保证 `codex exec` 能在终端运行
- DeepSeek API Key

## 安装与运行

```bash
pip install -r requirements.txt
python debate_room.py
```

想不弹黑框，用 `pythonw debate_room.py`（Windows）。

## 配置

密钥只从本地配置 / 环境变量读取，不会出现在源码、界面、日志或存档里。

**DeepSeek API Key**（按以下顺序查找）：

1. 环境变量 `DEEPSEEK_API_KEY`
2. `~/.dsh/.credentials.yaml`（或环境变量 `DSH_CREDENTIALS` 指向的文件）里的 `DEEPSEEK_API_KEY: sk-...`

**ChatGPT 侧**：走 Codex CLI 已登录的 ChatGPT 账号，无需额外 Key。codex 可执行文件的查找顺序：

1. 环境变量 `CODEX_BIN`（完整路径）
2. `PATH` 里的 `codex`
3. `%LOCALAPPDATA%\OpenAI\Codex\bin\*\codex.exe`（取最新）

**模型**：

- ChatGPT：界面里的 GPT 模型下拉框可以手动输入，默认 `gpt-6-luna`；改成你的 codex 账号能用的模型，清空则该次不传模型参数（用 codex 默认模型）。
- DeepSeek：默认 `deepseek-flash`，也可选 `deepseek-v4-pro`。

**代理**（可选）：如果 codex 需要走本地代理，设置环境变量 `DEBATE_PROXY=http://127.0.0.1:7897`，它只对 codex 子进程生效。DeepSeek 官方 API 为直连，不走该代理。

## 使用

1. 启动后处于待机状态（不会调用任何接口、不产生 Token 消耗）。
2. 在底部填**辩题**，以及正方（ChatGPT）/ 反方（DeepSeek）各自的立场。改动辩题会自动清空默认立场，避免答非所问。
3. 设置最大轮数、每次字数、模型，点 **开始辩论**。
4. 辩论中可随时在「主持人插话」里输入并回车，或点 **暂停 / 继续 / 终止**。
5. 一轮结束（或点终止）后回到待机。此时可以：
   - **ChatGPT 评审** / **DeepSeek 评审**：两边互不影响、可以只评一个、也可以都评；单独点不会重复调用，失败的可以单独重试。
   - **查看评审**：阅读两份评审；**导出完整报告**：保存 `.md` 或 `.txt`。
6. 点 **新建辩论** 开始新的一场；每一场有自己独立的时间戳文件名，互不覆盖。
7. 顶栏的 **辩论模式 / 聊天模式** 按钮随时切换（辩论进行中或暂停时不能切）。聊天模式里没有轮数和立场，清空输入框后两位会依次回应。

## 存档位置

`debate_records/`（相对于程序目录）：

| 文件 | 内容 |
| --- | --- |
| `debate-YYYYMMDD-HHMMSS.txt` | 一场辩论的原始记录（辩题、立场、每轮发言、主持人插话、结果） |
| `debate-YYYYMMDD-HHMMSS.review-gpt.md` | 该场 ChatGPT 的独立评审 |
| `debate-YYYYMMDD-HHMMSS.review-ds.md` | 该场 DeepSeek 的独立评审 |
| `chat-YYYYMMDD-HHMMSS.txt` | 聊天模式的完整记录 |
| 导出的 `*.md` / `*.txt` | 由用户选择位置；报告内依次为 原始记录 → ChatGPT 评审 → DeepSeek 评审 |

评审不会改写原始记录；原始记录、两份评审、导出报告是各自独立的文件。

## 测试

```bash
python -m unittest tests.test_debate_room -v
```

全部使用离屏 Qt 和假的模型后端（不联网、不消耗 Token），共 38 个测试，覆盖：默认待机零调用、开始/轮数/实时显示、共享上下文、主持人与暂停/继续/终止、每句落盘与多场独立存档、模型与字数配置、异常与重试、窗口关闭、聊天模式与模式切换、独立评审与报告导出。

## 目录结构

```
debate_room.py            PySide6 窗口、后台线程、样式、评审与报告 UI
debate_ai.py              ChatGPT(codex exec) / DeepSeek 调用、提示词、评审、密钥与余额读取
tests/test_debate_room.py 离屏自动化测试
requirements.txt          运行依赖
LICENSE                   MIT
```

## 一些说明与限制

- ChatGPT 的 Token 数是 codex 自报的估算值；ChatGPT 侧走订阅额度，程序不显示单次费用。
- DeepSeek 的费用行显示账户余额与本场余额差额（仅供参考——官方余额更新有延迟时差额可能显示为 0）。
- 评审是纯文本/Markdown 意见，不代表任何一方真正「赢了」；建议把评审当参考而不是判分。
- 需要本机 Codex CLI 能非交互运行；程序调用时带 `-s read-only`，不会让辩论内容改动你的工作目录文件。
- 暂停/终止的响应速度取决于在途请求：暂停要等在途请求返回后才完全停住（不再发新请求）；终止会立刻停止等待、丢弃在途结果。

## 隐私

- 所有记录只保存在本机 `debate_records/`（已被 `.gitignore` 忽略），程序不向任何第三方上传。
- 两个模型服务各自会收到它这一轮要看的对话内容（辩论/聊天记录文本）。
- 仓库中不包含任何密钥、个人路径或历史存档。

## License

[MIT](LICENSE)
