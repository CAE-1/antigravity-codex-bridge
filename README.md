# Antigravity Codex Bridge (`codex-bridge`)

[中文文档](./README.zh-CN.md)

An [Antigravity](https://antigravity.google) plugin that pairs **Gemini (Architect & Planner in Antigravity)** with local **OpenAI Codex (`codex app-server`)** as the coding, testing, and debugging executor — while keeping every delegated conversation **natively visible, organized by project, and immediately resumable inside Codex App**.

---

## Why This Exists

Many multi-agent wrappers invoke `codex exec` (headless CLI) or spawn isolated temporary `git worktree` directories. That creates two major pain points if you use **Codex App**:

1. **Missing threads in Codex App**: Headless `codex_exec` sessions write JSONL logs to disk but often do not surface cleanly under your projects in the Codex App sidebar due to `originator` / `cwd` mismatches.
2. **Writer-lock collisions**: Newer Codex versions enforce a single-writer lock on active threads — if a bridge stays subscribed to a thread, opening it in Codex App fails or blocks.

`codex-bridge` solves both natively:

```text
You <──> Antigravity (Gemini: Architecture, Planning, Review)
                │
                │  MCP over stdio (zero-dependency Python 3.9+)
                ▼
     scripts/codex_mcp_server.py
                │
                │  JSON-RPC (`codex app-server --stdio`)
                │  clientInfo.name = "Codex Desktop", ephemeral = false
                │  auto `thread/unsubscribe` after each turn
                ▼
      Local ~/.codex (state_5.sqlite + sessions/*.jsonl)
                ▲
                │  Native sidebar sync & seamless handoff
                ▼
            Codex App (Full code diff, terminal trace & manual takeover)
```

---

## Key Features

- **Zero External Dependencies**: Pure Python 3.9+ standard library (`subprocess`, `threading`, `sqlite3`, `json`). No `npm install`, no `pip install`, no Node/NVM `PATH` headaches.
- **Native Codex App Visibility**: Connects directly to OpenAI's official `codex app-server --stdio` JSON-RPC protocol with `ephemeral: false` and desktop-compatible originator metadata.
- **Automatic Lock Release (`thread/unsubscribe`)**: Immediately unlocks each thread when a turn finishes so you can open it in Codex App right away to inspect tool logs or take over manually.
- **Bidirectional Sync**: Use `codex_list_projects`, `codex_list_threads`, and `codex_read_thread` to discover projects from Codex App's sidebar and pull updates back into Antigravity after chatting directly in Codex App.
- **Guided Interactive Onboarding**: Just say **`Start codex-bridge mode`** (or **`启动 codex-bridge 模式`**) in any Antigravity chat — Gemini automatically lists your Codex App projects and prompts you to choose the workspace, new vs. existing thread, and sandbox/approval policy.
- **Interactive Server-Request Relay & MCP Call Tracking**: Surfaces command/file/permissions approvals, MCP server elicitations (`mcpServer/elicitation/request`, including `openai/form` prompts such as Codex Computer Use app authorization), and `item/tool/requestUserInput` questions in `pending_approvals`, and summarizes `mcpToolCall` executions (stripping large base64 images/audio) in both turn outputs and `codex_read_thread`.
- **Plan-First Workflow**: Includes a bundled skill ([`skills/codex-delegate/SKILL.md`](./skills/codex-delegate/SKILL.md)) and rule ([`rules/AGENTS.md`](./rules/AGENTS.md)) keeping Gemini focused on planning and review while delegating code edits, tests, and debugging to Codex.

---

## Prerequisites

- **Google Antigravity** (with plugin & MCP support)
- **Python 3.9+** (`python3`)
- **OpenAI Codex** installed locally via any of:
  - Codex CLI on `PATH` (`codex`)
  - ChatGPT / Codex Desktop App (macOS `/Applications/ChatGPT.app` or `/Applications/Codex.app`)
  - VS Code OpenAI Codex extension (`~/.vscode/extensions/openai.chatgpt-*`)
  - Or a custom binary path via `CODEX_BIN`

---

## Installation

### Option 1: One-Line Installer (Recommended)

```bash
git clone https://github.com/CAE-1/antigravity-codex-bridge.git
cd antigravity-codex-bridge
chmod +x install.sh
./install.sh
```

The installer copies the plugin into `~/.gemini/config/plugins/codex-bridge` and resolves the exact `python3` and script paths in `mcp_config.json` (which avoids minimal-`PATH` issues in macOS GUI apps).

### Option 2: Manual Installation

Copy this repository into `~/.gemini/config/plugins/codex-bridge`, make `scripts/codex_mcp_server.py` executable, and update `mcp_config.json` with absolute paths if `python3` is not on your GUI `PATH`.

After installation, open **Antigravity → Customizations → Plugins** and ensure **`codex-bridge`** is enabled.

---

## Quick Start

In any Antigravity conversation, simply say:

> **Start codex-bridge mode** *(or **启动 codex-bridge 模式**)*

Gemini will automatically:
1. Read your registered Codex App project folders via `codex_list_projects`.
2. Ask you to pick:
   - Target project / directory (`cwd`)
   - Start a **new** Codex thread vs. **resume** an existing thread from Codex App
   - Execution permissions (`workspace-write / never`, `workspace-write / on-request`, or `read-only`)
3. Align on an implementation plan with you first, then dispatch coding, testing, and debugging to Codex.
4. Unlock the thread upon completion so you can view or continue it directly in **Codex App**.

---

## MCP Tools Reference (`codex-bridge-server`)

| Tool | Purpose |
| :--- | :--- |
| `codex_list_projects` | Read registered Codex App sidebar projects (`name` → `root_paths`) from `~/.codex/.codex-global-state.sqlite` (read-only). |
| `codex_list_threads` | List recent non-archived Codex threads (optionally filtered by `cwd` including subdirectories, or `search_term`). |
| `codex_read_thread` | Read recent turns (prompts, replies, commands, file changes, MCP/Computer Use tool calls) from any local Codex thread for bidirectional context sync. |
| `codex_start_task` | Create a new persistent Codex thread, set its sidebar `title`, run a turn (sync or async), and release the writer lock on completion. |
| `codex_continue_task` | Resume an existing `thread_id` for iterative fixes, tests, or debugging, then release the writer lock. |
| `codex_get_task_status` | Poll or wait for an async / timed-out Codex turn and inspect any pending approval requests. |
| `codex_steer_task` | Send mid-turn course corrections to a running Codex turn (`turn/steer`). |
| `codex_interrupt_task` | Interrupt a running Codex turn (`turn/interrupt`) and release the thread lock. |
| `codex_respond_approval` | Respond to pending approvals (`commandExecution` / `fileChange` / `permissions`), MCP server elicitations (`mcpServer/elicitation/request`), or tool user-input prompts (`item/tool/requestUserInput`), with optional `wait_seconds`. |

---

## Configuration (Environment Variables)

Configure optional environment variables under `mcpServers.codex-bridge-server.env` in `~/.gemini/config/plugins/codex-bridge/mcp_config.json`:

| Variable | Default | Description |
| :--- | :--- | :--- |
| `CODEX_BIN` | *(auto-detected)* | Explicit path to the `codex` binary. |
| `CODEX_HOME` | `~/.codex` | Override Codex home directory if customized. |
| `CODEX_CLIENT_NAME` | `Codex Desktop` | `clientInfo.name` sent during `codex app-server` `initialize` handshake. |
| `CODEX_DEFAULT_SANDBOX` | `workspace-write` | Default sandbox mode (`workspace-write`, `read-only`, or `danger-full-access`). Applied consistently to both new (`codex_start_task`) and resumed (`codex_continue_task`) threads and turns (`sandboxPolicy`). |
| `CODEX_DEFAULT_APPROVAL` | `never` | Default approval policy (`never`, `on-request`, `untrusted`). |
| `CODEX_DEFAULT_MODEL` | *(Codex config default)* | Optional default Codex model override. |
| `CODEX_DEFAULT_EFFORT` | *(Codex config default)* | Optional reasoning effort override (e.g. `low`, `medium`, `high`, `xhigh`, `max`). |
| `CODEX_DEFAULT_SERVICE_TIER` | *(Codex config default)* | Optional service tier override (e.g. `default`, `priority`). |

> **Tip (Outbound Network / GitHub API / SSH Access)**: `workspace-write` restricts outbound network access inside Codex's sandbox. If you need Codex to call external APIs (such as GitHub API / `gh` / `git push`), run SSH commands, or install packages, set `"CODEX_DEFAULT_SANDBOX": "danger-full-access"` in `mcp_config.json` (changes are picked up automatically on subsequent calls without editing code).

---

## Project Structure

```text
antigravity-codex-bridge/
├── plugin.json                        # Antigravity plugin manifest
├── mcp_config.json                    # Portable MCP server config template
├── install.sh                         # Local installer for ~/.gemini/config/plugins/codex-bridge
├── scripts/
│   └── codex_mcp_server.py            # Zero-dependency stdio MCP <-> codex app-server bridge
├── rules/
│   └── AGENTS.md                      # Always-on planner/executor workflow rule (when plugin is enabled)
├── skills/
│   └── codex-delegate/
│       └── SKILL.md                   # Guided onboarding & Codex delegation runbook
├── README.md                          # English documentation
├── README.zh-CN.md                    # Chinese documentation
└── LICENSE                            # MIT License
```

---

## License

[MIT](./LICENSE)
