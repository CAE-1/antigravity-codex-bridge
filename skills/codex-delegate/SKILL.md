---
name: codex-delegate
description: >-
  Workflow for onboarding into codex-bridge mode (auto-prompting for Codex project,
  new vs existing thread, execution permissions, and task goal) and delegating code
  implementation, testing, and debugging to local OpenAI Codex via codex-bridge-server
  so threads stay visible and resumable in both Antigravity and Codex App.
---

# Delegating Execution to Codex (Dual-App Visible Workflow)

Use this workflow whenever the user activates `codex-bridge` mode or hands off an implementation, test, or debugging task from Antigravity to Codex.

## Available MCP Tools (`codex-bridge_codex-bridge-server`)

- `codex_list_projects`: List project folders registered in the Codex App sidebar (`name` -> `root_paths` / `primary_cwd`), so users can pick or reference projects by name (e.g., `my-app`, `backend-api`).
- `codex_list_threads`: List recent Codex threads (filterable by `cwd` including subdirectories, or `search_term`), including threads created directly in Codex App.
- `codex_read_thread`: Read recent turns and outputs of any Codex thread to sync context after the user chats directly in Codex App.
- `codex_start_task`: Start a new persistent Codex thread in `cwd`, optionally set its sidebar `title`, and execute the first turn. Automatically releases the thread writer lock (`thread/unsubscribe`) upon completion so the user can open and continue it directly in Codex App.
- `codex_continue_task`: Resume an existing `thread_id` and send follow-up instructions (e.g., fix failing tests, apply review feedback). Also releases the lock when done.
- `codex_get_task_status`: Check or wait on a long-running async/timed-out Codex turn, including any pending approval requests.
- `codex_steer_task`: Send mid-turn course corrections to an actively running Codex turn.
- `codex_interrupt_task`: Stop an active Codex turn and release the thread lock.
- `codex_respond_approval`: Respond to pending Codex server requests surfaced in `pending_approvals` — command/file/permissions approvals (`decision`), MCP server elicitations such as Computer Use permission prompts (`mcpServer/elicitation/request`: `decision` + optional `content`), or tool user-input questions (`item/tool/requestUserInput`: `answers`). Supports optional `wait_seconds` to resume waiting immediately.

## Phase 0: Interactive Intake (`启动 codex-bridge 模式` / `start codex-bridge mode`)

When the user says **"启动 codex-bridge 模式"** or **"start codex-bridge mode"** (or asks to work with Codex without specifying all parameters):

1. **Discover real local Codex projects first**:
   - Call `codex_list_projects()`.
   - If the user already has an active Antigravity workspace or mentioned a project name, also call `codex_list_threads(cwd=<resolved_cwd>, limit=8)`.
2. **Use `ask_question` to collect missing setup info in one clean round** (match the user's language):
   - **Q1 — Target Project / Directory (`cwd`)** *(omit if user already explicitly named it)*:
     - List each Codex App project as `<name> (<primary_cwd>)`, plus the active workspace if not already listed. Mark the active workspace or most recently updated project `(Recommended)`.
   - **Q2 — Session Mode**:
     - `(Recommended) Start a new Codex thread (automatically grouped under the chosen project in Codex App)`
     - `Resume an existing thread from Codex App`
   - **Q3 — Codex Execution Permissions**:
     - `(Recommended) Workspace Write + Auto Execute (workspace-write / never)`
     - `Workspace Write + Confirm Key Actions (workspace-write / on-request)`
     - `Read-Only Analysis / Code Review (read-only)`
3. **If the user selects "Resume an existing thread"**:
   - Call `codex_list_threads(cwd=<chosen_cwd>, limit=10)`.
   - Ask the user (via `ask_question`) which recent thread to resume, showing `<name or preview> (<thread_id[:8]>)`.
   - Once chosen, immediately call `codex_read_thread(thread_id=<chosen_id>, max_turns=6)` and summarize the current progress in 3–5 bullet points.
4. **Confirm & Ask for Goal**:
   - Confirm the active bridge settings (`cwd`, `new` or `thread_id`, `sandbox`, `approval_policy`) in 2–3 lines, and if the user hasn't stated the task yet, ask what they want to plan and build.

## Phase 1–4: Standard Execution Loop

1. **Plan & Align in Antigravity**
   - Discuss requirements and architecture with the user.
   - Formulate a clear, actionable task specification:
     - Goal & scope
     - Relevant files / modules
     - Constraints & edge cases
     - Verification steps (exact test/build/lint commands Codex should run)

2. **Dispatch to Codex**
   - New task -> call `codex_start_task` with:
     - `cwd`: exact absolute workspace path (matching Codex App's project directory or subdirectory)
     - `title`: short, clear task title for the Codex App sidebar
     - `prompt`: the structured plan and verification requirements
     - `sandbox` & `approval_policy`: matching the user's chosen execution mode
   - Iterative follow-up or resumed thread -> call `codex_continue_task` with the same `thread_id`.
   - For very long builds/tests, pass `wait: false` (or handle a timeout gracefully) and poll with `codex_get_task_status`.

3. **Handle Pending Approvals / MCP Elicitations / User Input**
   - If `codex_start_task`, `codex_continue_task`, or `codex_get_task_status` returns `status: "awaiting_approval"` with `pending_approvals`, inspect each item's `kind` (`approval`, `mcp_elicitation`, or `user_input`), `params`, and `response_hint`:
     - Surface the requested permission, MCP form, or question to the user clearly (using `ask_question` when options are provided).
     - Call `codex_respond_approval` with the matching `request_id` (`decision` + optional `content` for `mcp_elicitation`; `answers` for `user_input`; `wait_seconds: 60` to keep waiting), then poll with `codex_get_task_status` until `completed: true`.

4. **Review & Report Back in Antigravity**
   - Inspect the returned summary (`final_message`, `file_changes`, `commands`, `mcp_tool_calls`, `status`).
   - If tests failed or changes are incomplete, analyze the error and either discuss with the user or call `codex_continue_task` on the same `thread_id` to debug and fix.
   - Report a concise summary in Antigravity, including the `thread_id` and `title`, so the user knows which thread to inspect in Codex App.

5. **Bidirectional Handoff with Codex App**
   - Because the bridge calls `thread/unsubscribe` when each turn completes, the user can click straight into the thread in **Codex App** at any time to inspect tool outputs or chat directly with Codex.
   - When the user returns to Antigravity after working in Codex App, call `codex_read_thread(thread_id=...)` to sync what happened before planning the next step.
