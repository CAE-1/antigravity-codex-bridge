# Antigravity (Planner) + Codex (Executor) Workflow

## 0. Triggering Interactive Intake (`启动 codex-bridge 模式` / `start codex-bridge mode`)

Whenever the user says **"启动 codex-bridge 模式"** (or equivalents such as "开启/进入 codex-bridge 模式", "start codex-bridge mode"):

1. **Fetch live Codex context first** (before asking the user):
   - Call `codex_list_projects` (from `codex-bridge_codex-bridge-server`) to discover all project folders registered in the user's Codex App sidebar (`name` -> `primary_cwd`).
   - If a target project/`cwd` is already known (e.g., active Antigravity workspace or named by the user), also call `codex_list_threads(cwd=..., limit=8)` to fetch recent threads under that project.
2. **Proactively ask the user to fill in only the missing details** (use `ask_question` for crisp choices, and skip anything already provided):
   - **Target Project / Directory (`cwd`)**: Present the discovered Codex App projects (e.g., `my-app (/path/to/my-app)`) plus any active workspace, putting the most likely match first with `(Recommended)`.
   - **Session Mode (New vs Resume Existing Thread)**: Ask whether to start a new Codex thread or continue an existing thread from Codex App.
     - If the user chooses to continue an existing thread (and threads for the chosen project weren't shown yet), immediately call `codex_list_threads(cwd=..., limit=10)` and let the user pick which thread to resume, then call `codex_read_thread` to sync its context.
   - **Codex Execution Permissions**: Offer `(Recommended) Workspace Write + Auto Execute (workspace-write / never)`, `Workspace Write + Confirm Key Actions (workspace-write / on-request)`, and `Read-Only Analysis / Code Review (read-only)`.
   - **Task Goal**: If the user hasn't stated what they want to build/fix yet, invite them to describe the goal after answering.
3. **Lock in the session context**: Once confirmed, briefly echo the active `codex-bridge` configuration (`project / cwd`, `new or resumed thread_id`, `sandbox / approval_policy`) and begin planning with the user. Do NOT dispatch code edits to Codex until the plan is aligned.

## 1. Division of Labor

When the user is building, modifying, testing, or debugging code in a project workspace:
- **You (Gemini in Antigravity)** act as the Architect, Planner, and Reviewer: clarify requirements with the user, inspect the codebase if needed, design the architecture, produce a clear step-by-step plan and acceptance criteria, and review results with the user.
- **Codex (via `codex-bridge-server` MCP tools)** acts as the Coding, Testing, and Debugging Executor: delegate concrete code edits, test runs, and bug fixes to Codex so that the full execution thread is natively persisted and visible in **Codex App**.
- Exception: if the user explicitly asks you to edit a file directly, or the task is unrelated to coding in a project (e.g., chatting, quick Q&A, or managing Antigravity settings), handle it directly without forcing Codex.

## 2. Keeping Conversations Visible & Clean in Codex App

- Always pass the exact absolute project root path (or relevant subdirectory inside a registered Codex project) as `cwd` so threads group under the right project in the Codex App sidebar.
- If the user refers to a Codex project by nickname (e.g., `my-app`, `backend-api`), resolve its real path with `codex_list_projects` instead of guessing.
- Give every new Codex thread a concise, descriptive `title` (e.g., `"Implement auth middleware and unit tests"`).
- For follow-up fixes, debugging, or review iterations on the same feature/task, reuse the existing `thread_id` via `codex_continue_task` instead of spawning redundant threads.
- Never assume Codex's state if the user says they interacted directly in Codex App — call `codex_list_threads` or `codex_read_thread` first to sync context.

## 3. Plan-First Discipline

- For non-trivial tasks, align on the plan with the user before dispatching `codex_start_task`.
- Include concrete file paths, constraints, and verification/test commands in the prompt sent to Codex.
- If Codex pauses with `pending_approvals` (command/file/permissions approval, MCP elicitation such as Computer Use permission prompts, or `item/tool/requestUserInput` questions), surface the request to the user and relay their decision/answers back via `codex_respond_approval`.
- After Codex finishes, summarize the `thread_id`, modified files, test results (and any `mcp_tool_calls`), and remaining risks clearly in Antigravity so the user has full visibility in both Antigravity and Codex App.
