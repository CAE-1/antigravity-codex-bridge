# Antigravity Codex Bridge (`codex-bridge`)

[English README](./README.md)

一个为 **Google Antigravity** 打造的开源插件，实现 **「Antigravity（Gemini 负责需求沟通、架构设计与任务规划） + 本地 OpenAI Codex（`codex app-server` 负责写代码、跑测试与 Debug）」** 协同工作流，并且**每一条执行会话都原生可见、按项目归档、可随时在 Codex App 中直接接管**。

---

## 为什么做这个插件？

很多开源多 Agent 编排工具直接调用无头 `codex exec` 或临时 `git worktree`，会导致两个痛点：

1. **Codex App 侧边栏看不到记录**：`codex exec` 虽然会落盘 JSONL 日志，但因为 `originator` / `cwd` 与 Codex Desktop 侧边栏过滤规则不一致，往往不会出现在对应项目下。
2. **单写锁冲突**：新版 Codex 对活跃线程启用了 single-writer lock，如果桥接进程一直占用线程，在 Codex App 里点开续聊会冲突或阻塞。

`codex-bridge` 的解决方式：

```text
你 <──> Antigravity（Gemini：需求对齐、方案设计、代码审查）
                │
                │  标准 MCP over stdio（零第三方依赖 Python 3.9+）
                ▼
     scripts/codex_mcp_server.py
                │
                │  官方 JSON-RPC 协议（`codex app-server --stdio`）
                │  clientInfo.name = "Codex Desktop", ephemeral = false
                │  每轮结束后自动 `thread/unsubscribe` 释放单写锁
                ▼
      本地 ~/.codex（state_5.sqlite + sessions/*.jsonl）
                ▲
                │  原生侧边栏同步 & 随时接管
                ▼
            Codex App（完整代码 Diff、终端输出与人工接管）
```

---

## 核心特性

- **零外部依赖**：纯 Python 3.9+ 标准库实现，无需 `npm install` 或 `pip install`，彻底避免 GUI 启动时 Node/NVM `PATH` 丢失问题。
- **Codex App 原生可见**：直连本地 `codex app-server --stdio`，共享 `~/.codex`，并按真实项目 `cwd` 自动归入 Codex App 侧边栏。
- **自动解锁，随时接管**：每轮 `turn/completed` 后自动调用 `thread/unsubscribe` 释放单写锁，你在 Codex App 里点开即可继续聊。
- **双向同步**：支持 `codex_list_projects`、`codex_list_threads`（含子目录聚合）、`codex_read_thread`，你在 Codex App 里聊完一轮后回到 Antigravity，Gemini 可以直接读取进展并继续规划。
- **交互式请求转发与 MCP 调用摘要**：支持接管并转发命令/文件/权限审批、MCP Server 表单/权限确认（`mcpServer/elicitation/request`，含 `openai/form` 如 Codex Computer Use 应用授权弹窗）以及 `item/tool/requestUserInput` 工具提问；同时在任务结果与 `codex_read_thread` 中自动汇总 `mcpToolCall` 记录（自动省略 base64 图像/音频避免撑爆上下文）。
- **一句口令自动引导**：在任意新对话说 **「启动 codex-bridge 模式」**，Gemini 会自动拉取你 Codex App 里的项目列表并弹窗引导补全：目标项目、新建还是衔接已有聊天、执行权限与任务目标。

---

## 环境要求

- **Google Antigravity**
- **Python 3.9+**（`python3`）
- 本机已安装 **OpenAI Codex**（任意一种方式，脚本会自动探测）：
  - `PATH` 中的 `codex` CLI
  - macOS `/Applications/ChatGPT.app` 或 `/Applications/Codex.app` 内置 CLI
  - VS Code 的 OpenAI Codex 扩展内置二进制
  - 或通过环境变量 `CODEX_BIN` 手动指定

---

## 安装方式

```bash
git clone https://github.com/CAE-1/antigravity-codex-bridge.git
cd antigravity-codex-bridge
chmod +x install.sh
./install.sh
```

`install.sh` 会将插件安装到 `~/.gemini/config/plugins/codex-bridge`，并自动写入当前机器的 `python3` 与脚本绝对路径到 `mcp_config.json`。

安装完成后，在 Antigravity 的 **Customizations → Plugins** 中确认 `codex-bridge` 已启用即可。

---

## 快速上手

在 Antigravity 任意对话中直接发送：

> **启动 codex-bridge 模式**

Gemini 会自动：
1. 调用 `codex_list_projects` 读取你 Codex App 侧边栏已注册的项目文件夹；
2. 引导你选择：
   - 目标项目与目录（`cwd`）
   - **新建一条 Codex 会话** 还是 **衔接 Codex App 里已有的一条会话**
   - 执行权限（默认 `workspace-write / never`，可选 `on-request` 或 `read-only`）
3. 先和你对齐开发计划，再通过 MCP 派发给 Codex 写代码、跑测试、Debug；
4. 每轮执行完成后自动解锁线程，两边 App 都能看到完整记录。

---

## 内置 MCP 工具（`codex-bridge-server`）

| 工具名 | 作用 |
| :--- | :--- |
| `codex_list_projects` | 只读读取 `~/.codex/.codex-global-state.sqlite`，列出 Codex App 侧边栏已注册的项目名与本地根目录。 |
| `codex_list_threads` | 列出最近的 Codex 会话（支持按 `cwd` 含子目录过滤或关键词搜索）。 |
| `codex_read_thread` | 读取任意 Codex 会话的近期轮次（提问、回复、命令输出、文件改动、MCP/Computer Use 调用记录），实现双向同步。 |
| `codex_start_task` | 创建持久化 Codex Thread、设置侧边栏标题、执行任务并在完成后释放写锁。 |
| `codex_continue_task` | 基于已有 `thread_id` 继续追问、修 Bug、跑测试，并在完成后释放写锁。 |
| `codex_get_task_status` | 查询/等待异步或超时的 Codex 任务状态及待审批请求。 |
| `codex_steer_task` | 在 Codex 运行中途发送纠偏指令（`turn/steer`）。 |
| `codex_interrupt_task` | 中断正在运行的 Codex 任务（`turn/interrupt`）并释放写锁。 |
| `codex_respond_approval` | 响应待处理的命令/文件/权限审批、MCP 表单确认（`mcpServer/elicitation/request`）或工具提问（`item/tool/requestUserInput`），支持 `wait_seconds` 批准后继续等待结果。 |

---

## 可选环境变量（`mcp_config.json`）

在 `~/.gemini/config/plugins/codex-bridge/mcp_config.json` 的 `env` 中可按需配置：

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `CODEX_BIN` | *（自动探测）* | 手动指定 `codex` 二进制路径。 |
| `CODEX_HOME` | `~/.codex` | 自定义 Codex 数据目录。 |
| `CODEX_CLIENT_NAME` | `Codex Desktop` | `codex app-server` 握手时的 `clientInfo.name`。 |
| `CODEX_DEFAULT_SANDBOX` | `workspace-write` | 默认沙箱模式（`workspace-write`、`read-only`、`danger-full-access`），同时作用于新建（`codex_start_task`）与续聊（`codex_continue_task`）线程及其 `turn/start` `sandboxPolicy`。 |
| `CODEX_DEFAULT_APPROVAL` | `never` | 默认审批策略（`never`、`on-request`、`untrusted`）。 |
| `CODEX_DEFAULT_MODEL` | *（继承 Codex 配置）* | 可选：覆盖默认 Codex 模型。 |
| `CODEX_DEFAULT_EFFORT` | *（继承 Codex 配置）* | 可选：覆盖默认推理强度（如 `low` / `medium` / `high` / `xhigh` / `max`）。 |
| `CODEX_DEFAULT_SERVICE_TIER` | *（继承 Codex 配置）* | 可选：覆盖默认服务等级（如 `default` / `priority`）。 |

> **提示（外网 / GitHub API / SSH 访问）**：默认的 `workspace-write` 沙盒会限制 Codex 的网络访问。如果你需要 Codex 调用 GitHub API / `gh` / `git push`、连接 SSH 或拉取依赖，可将 `mcp_config.json` 中的 `CODEX_DEFAULT_SANDBOX` 设为 `"danger-full-access"`（服务端会动态读取配置并自动应用到新旧会话）。

---

## 开源协议

[MIT](./LICENSE)
