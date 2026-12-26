#!/usr/bin/env python3
"""
Zero-dependency Python 3.9+ MCP Server bridging Antigravity (stdio MCP)
to OpenAI's local `codex app-server --stdio` JSON-RPC protocol.

Key design goals:
- Shares ~/.codex with Codex App using clientInfo.name="Codex Desktop" (configurable)
  and ephemeral=False so every thread appears natively in the Codex App sidebar.
- Automatically calls `thread/unsubscribe` when a turn finishes to release Codex's
  single-writer lock, enabling immediate viewing/continuation in Codex App.
- Supports bidirectional sync via `codex_list_threads` and `codex_read_thread`.
"""

import glob
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple


SERVER_NAME = "codex-bridge-server"
SERVER_VERSION = "0.2.2"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"

FALLBACK_DEFAULT_SANDBOX = "workspace-write"
FALLBACK_DEFAULT_APPROVAL = "never"


def sandbox_mode_to_turn_policy(mode: Optional[str]) -> Optional[Dict[str, Any]]:
    if mode == "danger-full-access":
        return {"type": "dangerFullAccess"}
    if mode == "workspace-write":
        return {"type": "workspaceWrite"}
    if mode == "read-only":
        return {"type": "readOnly"}
    return None


def load_plugin_env_defaults() -> Dict[str, str]:
    """Read env defaults dynamically from sibling ../mcp_config.json so live edits take effect."""
    cfg_path = os.path.abspath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "mcp_config.json")
    )
    try:
        with open(cfg_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        env_map = (
            data.get("mcpServers", {})
            .get(SERVER_NAME, {})
            .get("env", {})
        )
        if isinstance(env_map, dict):
            return {str(k): str(v) for k, v in env_map.items() if v is not None}
    except Exception:
        pass
    return {}


def get_default_setting(env_key: str, fallback: Optional[str] = None) -> Optional[str]:
    plugin_env = load_plugin_env_defaults()
    val = plugin_env.get(env_key, "").strip()
    if val:
        return val
    val = os.environ.get(env_key, "").strip()
    if val:
        return val
    return fallback


def log_err(msg: str) -> None:
    sys.stderr.write(f"[{SERVER_NAME}] {msg}\n")
    sys.stderr.flush()


def truncate(text: Any, limit: int = 2000) -> str:
    if text is None:
        return ""
    s = str(text)
    if len(s) <= limit:
        return s
    return s[:limit] + f"\n... [truncated {len(s) - limit} chars]"


def classify_server_request(method: str) -> Optional[str]:
    if method in {
        "item/commandExecution/requestApproval",
        "item/fileChange/requestApproval",
        "item/permissions/requestApproval",
        "applyPatchApproval",
        "execCommandApproval",
    }:
        return "approval"
    if method == "mcpServer/elicitation/request":
        return "mcp_elicitation"
    if method == "item/tool/requestUserInput":
        return "user_input"
    return None


def _normalize_user_input_answers(answers: Dict[str, Any]) -> Dict[str, Dict[str, List[str]]]:
    if not isinstance(answers, dict):
        raise ValueError("`answers` must be an object mapping question_id to answer(s).")
    normalized: Dict[str, Dict[str, List[str]]] = {}
    for qid, raw_val in answers.items():
        key = str(qid)
        if isinstance(raw_val, dict) and isinstance(raw_val.get("answers"), list):
            vals = [str(v) for v in raw_val["answers"]]
        elif isinstance(raw_val, list):
            vals = [str(v) for v in raw_val]
        elif raw_val is None:
            vals = []
        else:
            vals = [str(raw_val)]
        normalized[key] = {"answers": vals}
    return normalized


def build_server_request_response(
    method: str,
    params: Dict[str, Any],
    decision: Optional[str] = None,
    content: Any = None,
    answers: Optional[Dict[str, Any]] = None,
    meta: Any = None,
    permissions: Optional[Dict[str, Any]] = None,
    scope: Optional[str] = None,
) -> Dict[str, Any]:
    if method in {
        "item/commandExecution/requestApproval",
        "item/fileChange/requestApproval",
    }:
        if decision not in {"accept", "acceptForSession", "decline", "cancel"}:
            raise ValueError(
                f"`decision` for `{method}` must be one of accept, acceptForSession, decline, cancel."
            )
        return {"decision": decision}

    if method in {"execCommandApproval", "applyPatchApproval"}:
        v1_map: Dict[str, Any] = {
            "accept": "approved",
            "acceptForSession": "approved_for_session",
            "decline": {"denied": {"rejection": "Declined via Antigravity bridge"}},
            "cancel": "abort",
            "approved": "approved",
            "approved_for_session": "approved_for_session",
            "approved_mcp_policy_amendment": "approved_mcp_policy_amendment",
            "abort": "abort",
        }
        if decision not in v1_map:
            raise ValueError(
                f"`decision` for `{method}` must be one of accept, acceptForSession, decline, cancel."
            )
        return {"decision": v1_map[decision]}

    if method == "item/permissions/requestApproval":
        if permissions is not None:
            eff_perms = permissions
        elif decision in {"accept", "acceptForSession"}:
            eff_perms = params.get("permissions") or {}
        elif decision in {"decline", "cancel"}:
            eff_perms = {}
        else:
            raise ValueError(
                "For `item/permissions/requestApproval`, provide `decision` (accept/acceptForSession/decline/cancel) or explicit `permissions`."
            )
        eff_scope = scope or ("session" if decision == "acceptForSession" else "turn")
        if eff_scope not in {"turn", "session"}:
            raise ValueError("`scope` must be 'turn' or 'session'.")
        return {"permissions": eff_perms, "scope": eff_scope}

    if method == "mcpServer/elicitation/request":
        action_map = {
            "accept": "accept",
            "acceptForSession": "accept",
            "decline": "decline",
            "cancel": "cancel",
        }
        if decision not in action_map:
            raise ValueError(
                "`decision` for `mcpServer/elicitation/request` must be one of accept, acceptForSession, decline, cancel."
            )
        action = action_map[decision]
        mode = params.get("mode")
        if action == "accept":
            if content is not None:
                eff_content = content
            elif mode == "url":
                eff_content = None
            else:
                eff_content = {}
        else:
            eff_content = None
        out: Dict[str, Any] = {"action": action, "content": eff_content}
        if meta is not None:
            out["_meta"] = meta
        return out

    if method == "item/tool/requestUserInput":
        if answers is not None:
            return {"answers": _normalize_user_input_answers(answers)}
        if decision in {"decline", "cancel"}:
            return {"answers": {}}
        raise ValueError(
            "For `item/tool/requestUserInput`, provide `answers` mapping each question `id` to string/list answers (or `decision='cancel'`/`'decline'`)."
        )

    raise ValueError(f"Unsupported server request method: {method}")


def summarize_mcp_tool_call(item: Dict[str, Any], output_limit: int = 800) -> Dict[str, Any]:
    raw_args = item.get("arguments")
    if isinstance(raw_args, (dict, list)):
        args_str = truncate(json.dumps(raw_args, ensure_ascii=False), 400)
    else:
        args_str = truncate(raw_args, 400)

    out_parts: List[str] = []
    result = item.get("result")
    if isinstance(result, dict):
        content_list = result.get("content")
        if isinstance(content_list, list):
            for block in content_list:
                if not isinstance(block, dict):
                    out_parts.append(str(block))
                    continue
                btype = block.get("type")
                if btype in {"text", "input_text", "output_text"} and block.get("text"):
                    out_parts.append(str(block["text"]))
                elif btype in {"image", "input_image"}:
                    mime = block.get("mimeType") or "image"
                    out_parts.append(f"[{mime} omitted]")
                elif btype in {"audio", "input_audio"}:
                    mime = block.get("mimeType") or "audio"
                    out_parts.append(f"[{mime} omitted]")
                elif btype == "resource":
                    res = block.get("resource") or {}
                    uri = res.get("uri") if isinstance(res, dict) else None
                    out_parts.append(f"[resource: {uri or 'embedded'}]")
                elif btype:
                    out_parts.append(f"[{btype}]")
        if not out_parts and result.get("structuredContent") is not None:
            out_parts.append(
                json.dumps(result["structuredContent"], ensure_ascii=False)
            )

    err = item.get("error")
    err_msg: Optional[str] = None
    if isinstance(err, dict):
        err_msg = err.get("message") or json.dumps(err, ensure_ascii=False)
    elif err is not None:
        err_msg = str(err)

    summary: Dict[str, Any] = {
        "server": item.get("server"),
        "tool": item.get("tool"),
        "status": item.get("status"),
        "arguments": args_str,
    }
    if item.get("durationMs") is not None:
        summary["duration_ms"] = item.get("durationMs")
    if out_parts:
        summary["output"] = truncate("\n".join(out_parts), output_limit)
    if err_msg:
        summary["error"] = truncate(err_msg, 500)
    return summary


def normalize_cwd(cwd: str) -> str:
    return os.path.abspath(os.path.expanduser(cwd))


def discover_codex_binary() -> str:
    env_bin = os.environ.get("CODEX_BIN", "").strip()
    if env_bin and os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
        return env_bin

    which_bin = shutil.which("codex")
    if which_bin:
        return which_bin

    candidates = [
        "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
        "/Applications/Codex.app/Contents/Resources/codex",
        "/Applications/Codex.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
        "/opt/homebrew/bin/codex",
        "/usr/local/bin/codex",
    ]
    for path in candidates:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path

    vscode_globs = [
        os.path.expanduser("~/.vscode/extensions/openai.chatgpt-*/bin/macos-*/codex"),
        os.path.expanduser("~/.vscode/extensions/openai.chatgpt-*/bin/*/codex"),
        os.path.expanduser("~/.vscode/extensions/openai.chatgpt-*/bin/*/codex.exe"),
    ]
    for pattern in vscode_globs:
        vscode_bins = sorted(glob.glob(pattern), reverse=True)
        for path in vscode_bins:
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return path

    raise FileNotFoundError(
        "Could not locate the `codex` binary. Set CODEX_BIN in mcp_config.json "
        "or install Codex CLI / ChatGPT desktop app."
    )


class RpcFuture:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Any = None
        self.error: Any = None

    def set_result(self, value: Any) -> None:
        self.result = value
        self.event.set()

    def set_error(self, err: Any) -> None:
        self.error = err
        self.event.set()


class TurnTracker:
    def __init__(self, thread_id: str, turn_id: Optional[str] = None) -> None:
        self.thread_id = thread_id
        self.turn_id = turn_id
        self.status = "inProgress"
        self.completed = False
        self.unsubscribed = False
        self.agent_deltas: List[str] = []
        self.agent_messages: List[str] = []
        self.commands: List[Dict[str, Any]] = []
        self.file_changes: List[Dict[str, Any]] = []
        self.mcp_tool_calls: List[Dict[str, Any]] = []
        self.errors: List[Any] = []
        self.turn_error: Any = None
        self.duration_ms: Optional[int] = None
        self.started_at = time.time()
        self.seen_item_ids: set = set()

    def add_item(self, item: Dict[str, Any]) -> None:
        if not isinstance(item, dict):
            return
        item_id = item.get("id")
        if item_id and item_id in self.seen_item_ids:
            return
        if item_id:
            self.seen_item_ids.add(item_id)

        itype = item.get("type")
        if itype == "agentMessage":
            text = item.get("text")
            if text:
                self.agent_messages.append(text)
        elif itype == "commandExecution":
            self.commands.append(
                {
                    "command": item.get("command"),
                    "cwd": item.get("cwd"),
                    "exit_code": item.get("exitCode"),
                    "status": item.get("status"),
                    "output": truncate(item.get("aggregatedOutput"), 1500),
                }
            )
        elif itype == "fileChange":
            raw_changes = item.get("changes") or []
            summarized: List[Any] = []
            if isinstance(raw_changes, list):
                for ch in raw_changes:
                    if isinstance(ch, dict):
                        summarized.append(
                            {
                                "path": ch.get("path") or ch.get("filePath"),
                                "kind": ch.get("kind") or ch.get("type"),
                            }
                        )
                    else:
                        summarized.append(str(ch))
            self.file_changes.append(
                {
                    "status": item.get("status"),
                    "changes": summarized,
                }
            )
        elif itype == "mcpToolCall":
            self.mcp_tool_calls.append(summarize_mcp_tool_call(item, output_limit=800))

    def final_message(self) -> str:
        if self.agent_messages:
            return "\n\n".join(self.agent_messages)
        if self.agent_deltas:
            return "".join(self.agent_deltas)
        return ""

    def to_summary(self, pending_approvals: List[Dict[str, Any]]) -> Dict[str, Any]:
        status = self.status
        if not self.completed and pending_approvals:
            status = "awaiting_approval"
        out: Dict[str, Any] = {
            "thread_id": self.thread_id,
            "turn_id": self.turn_id,
            "status": status,
            "completed": self.completed,
            "codex_app_unlocked": self.unsubscribed,
            "final_message": truncate(self.final_message(), 12000),
            "file_changes": self.file_changes,
            "commands": self.commands[-20:],
            "mcp_tool_calls": self.mcp_tool_calls[-20:],
        }
        if self.duration_ms is not None:
            out["duration_ms"] = self.duration_ms
        if self.turn_error:
            out["error"] = self.turn_error
        elif self.errors:
            out["errors"] = self.errors[-5:]
        if pending_approvals:
            out["pending_approvals"] = pending_approvals
        return out


class CodexAppServerClient:
    def __init__(self) -> None:
        self._proc: Optional[subprocess.Popen] = None
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._cond = threading.Condition(self._state_lock)
        self._next_id = 1
        self._pending_rpc: Dict[int, RpcFuture] = {}
        self._turns: Dict[str, TurnTracker] = {}
        self._pending_approvals: Dict[str, Dict[str, Any]] = {}
        self._stderr_tail: List[str] = []
        self._initialized = False
        self._codex_bin: Optional[str] = None
        self._codex_home: Optional[str] = None

    def ensure_started(self) -> None:
        with self._state_lock:
            if (
                self._proc is not None
                and self._proc.poll() is None
                and self._initialized
            ):
                return
            self._start_locked()

    def _start_locked(self) -> None:
        self._stop_locked()
        codex_bin = discover_codex_binary()
        self._codex_bin = codex_bin
        log_err(f"Starting codex app-server: {codex_bin}")

        proc = subprocess.Popen(
            [codex_bin, "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        self._proc = proc
        self._initialized = False
        self._stderr_tail = []

        t_out = threading.Thread(
            target=self._stdout_reader, args=(proc,), daemon=True
        )
        t_err = threading.Thread(
            target=self._stderr_reader, args=(proc,), daemon=True
        )
        t_out.start()
        t_err.start()

        # Perform JSON-RPC handshake outside lock
        client_name = os.environ.get("CODEX_CLIENT_NAME", "Codex Desktop")
        self._state_lock.release()
        try:
            init_res = self._call_raw(
                "initialize",
                {
                    "clientInfo": {
                        "name": client_name,
                        "title": "Antigravity Codex Bridge",
                        "version": SERVER_VERSION,
                    },
                    "capabilities": {
                        "experimentalApi": True,
                        "extensions": {
                            "openai/form": {},
                        },
                        "mcpServerOpenaiFormElicitation": True,
                    },
                },
                timeout=30.0,
            )
            self._send_raw({"jsonrpc": "2.0", "method": "initialized"})
        finally:
            self._state_lock.acquire()

        self._codex_home = (
            init_res.get("codexHome") if isinstance(init_res, dict) else None
        )
        self._initialized = True
        log_err(
            f"Connected to codex app-server (client={client_name}, codexHome={self._codex_home})"
        )

    def _stop_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._initialized = False
        self._pending_approvals.clear()
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def shutdown(self) -> None:
        with self._state_lock:
            self._stop_locked()

    def _send_raw(self, payload: Dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise RuntimeError("codex app-server is not running")
        line = json.dumps(payload, ensure_ascii=False)
        with self._write_lock:
            proc.stdin.write(line + "\n")
            proc.stdin.flush()

    def _call_raw(
        self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 60.0
    ) -> Any:
        fut = RpcFuture()
        with self._state_lock:
            req_id = self._next_id
            self._next_id += 1
            self._pending_rpc[req_id] = fut

        req: Dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            req["params"] = params

        try:
            self._send_raw(req)
        except Exception:
            with self._state_lock:
                self._pending_rpc.pop(req_id, None)
            raise

        if not fut.event.wait(timeout=timeout):
            with self._state_lock:
                self._pending_rpc.pop(req_id, None)
            raise TimeoutError(f"codex app-server RPC `{method}` timed out after {timeout}s")

        if fut.error is not None:
            raise RuntimeError(f"codex app-server `{method}` error: {fut.error}")
        return fut.result

    def call(
        self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 60.0
    ) -> Any:
        self.ensure_started()
        return self._call_raw(method, params, timeout=timeout)

    def _stderr_reader(self, proc: subprocess.Popen) -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            text = line.rstrip("\n")
            if not text:
                continue
            with self._state_lock:
                self._stderr_tail.append(text)
                if len(self._stderr_tail) > 50:
                    self._stderr_tail.pop(0)
            log_err(f"[app-server] {text}")

    def _stdout_reader(self, proc: subprocess.Popen) -> None:
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    log_err(f"Non-JSON line from app-server: {truncate(line, 200)}")
                    continue
                self._handle_message(msg)
        finally:
            with self._state_lock:
                if self._proc is proc:
                    self._initialized = False
                tail = "\n".join(self._stderr_tail[-10:])
                err_msg = f"codex app-server exited (code={proc.poll()}). {tail}"
                for fut in list(self._pending_rpc.values()):
                    fut.set_error(err_msg)
                self._pending_rpc.clear()
                self._pending_approvals.clear()
                for tracker in self._turns.values():
                    if not tracker.completed:
                        tracker.status = "failed"
                        tracker.turn_error = err_msg
                        tracker.completed = True
                self._cond.notify_all()

    def _handle_message(self, msg: Dict[str, Any]) -> None:
        has_id = "id" in msg and msg["id"] is not None
        has_method = "method" in msg and isinstance(msg["method"], str)

        # 1. Response to our RPC request
        if has_id and not has_method:
            req_id = msg["id"]
            with self._state_lock:
                fut = self._pending_rpc.pop(req_id, None)
            if fut is not None:
                if "error" in msg and msg["error"] is not None:
                    fut.set_error(msg["error"])
                else:
                    fut.set_result(msg.get("result"))
            return

        # 2. ServerRequest (e.g. approval prompt)
        if has_id and has_method:
            self._handle_server_request(msg["id"], msg["method"], msg.get("params") or {})
            return

        # 3. ServerNotification
        if has_method:
            self._handle_notification(msg["method"], msg.get("params") or {})

    def _handle_server_request(
        self, req_id: Any, method: str, params: Dict[str, Any]
    ) -> None:
        kind = classify_server_request(method)
        if kind is not None:
            thread_id = params.get("threadId") or params.get("conversationId") or ""
            key = str(req_id)
            with self._state_lock:
                self._pending_approvals[key] = {
                    "request_id": key,
                    "raw_id": req_id,
                    "kind": kind,
                    "method": method,
                    "thread_id": thread_id,
                    "params": params,
                    "created_at": time.time(),
                }
                self._cond.notify_all()
            return

        # Unsupported server request -> reply method not found so server never blocks
        try:
            self._send_raw(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32601,
                        "message": f"Server request `{method}` is not supported by {SERVER_NAME}",
                    },
                }
            )
        except Exception as exc:
            log_err(f"Failed replying to unsupported server request {method}: {exc}")

    def _handle_notification(self, method: str, params: Dict[str, Any]) -> None:
        if method == "serverRequest/resolved":
            req_id = params.get("requestId")
            if req_id is not None:
                with self._state_lock:
                    self._pending_approvals.pop(str(req_id), None)
                    self._cond.notify_all()
            return

        thread_id = params.get("threadId")
        if not thread_id:
            return

        with self._state_lock:
            tracker = self._turns.get(thread_id)
            if tracker is None:
                return

            if method == "turn/started":
                turn = params.get("turn") or {}
                if isinstance(turn, dict) and turn.get("id"):
                    tracker.turn_id = turn["id"]
                tracker.status = "inProgress"

            elif method == "item/agentMessage/delta":
                delta = params.get("delta")
                if isinstance(delta, str):
                    tracker.agent_deltas.append(delta)

            elif method == "item/completed":
                item = params.get("item")
                if isinstance(item, dict):
                    tracker.add_item(item)

            elif method == "error":
                tracker.errors.append(params)

            elif method == "turn/completed":
                turn = params.get("turn") or {}
                if isinstance(turn, dict):
                    if turn.get("id"):
                        tracker.turn_id = turn["id"]
                    tracker.status = turn.get("status") or "completed"
                    tracker.turn_error = turn.get("error")
                    tracker.duration_ms = turn.get("durationMs")
                    for item in turn.get("items") or []:
                        if isinstance(item, dict):
                            tracker.add_item(item)
                else:
                    tracker.status = "completed"
                tracker.completed = True
                self._cond.notify_all()

            elif method == "thread/closed":
                tracker.unsubscribed = True
                if not tracker.completed:
                    tracker.status = "interrupted"
                    tracker.completed = True
                self._cond.notify_all()

    def _pending_approvals_for_thread_locked(self, thread_id: str) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for entry in self._pending_approvals.values():
            if not thread_id or not entry["thread_id"] or entry["thread_id"] == thread_id:
                kind = entry.get("kind") or "approval"
                if kind == "mcp_elicitation":
                    hint = (
                        "Call codex_respond_approval with request_id, decision "
                        "(accept/decline/cancel), and optional content matching params.requestedSchema."
                    )
                elif kind == "user_input":
                    hint = (
                        "Call codex_respond_approval with request_id and answers "
                        "(mapping each params.questions[].id to a string or list of strings)."
                    )
                else:
                    hint = (
                        "Call codex_respond_approval with request_id and decision "
                        "(accept/acceptForSession/decline/cancel)."
                    )
                out.append(
                    {
                        "request_id": entry["request_id"],
                        "kind": kind,
                        "method": entry["method"],
                        "thread_id": entry["thread_id"],
                        "params": entry["params"],
                        "response_hint": hint,
                    }
                )
        return out

    def try_unsubscribe(self, thread_id: str) -> bool:
        try:
            self.call("thread/unsubscribe", {"threadId": thread_id}, timeout=15.0)
            with self._state_lock:
                tracker = self._turns.get(thread_id)
                if tracker is not None:
                    tracker.unsubscribed = True
            return True
        except Exception as exc:
            log_err(f"thread/unsubscribe failed for {thread_id}: {exc}")
            return False

    def wait_for_turn(self, thread_id: str, timeout_seconds: float) -> Dict[str, Any]:
        deadline = time.time() + max(0.0, timeout_seconds)
        with self._state_lock:
            tracker = self._turns.get(thread_id)
            if tracker is None:
                raise ValueError(f"No tracked turn for thread_id={thread_id}")

            while not tracker.completed:
                approvals = self._pending_approvals_for_thread_locked(thread_id)
                if approvals:
                    break
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=min(remaining, 1.0))

            completed = tracker.completed
            already_unsub = tracker.unsubscribed

        if completed and not already_unsub:
            self.try_unsubscribe(thread_id)

        with self._state_lock:
            tracker = self._turns[thread_id]
            approvals = self._pending_approvals_for_thread_locked(thread_id)
            return tracker.to_summary(approvals)

    # ---------- High-level tool operations ----------

    def start_task(
        self,
        prompt: str,
        cwd: str,
        title: Optional[str] = None,
        sandbox: Optional[str] = None,
        approval_policy: Optional[str] = None,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        service_tier: Optional[str] = None,
        wait: bool = True,
        timeout_seconds: int = 600,
    ) -> Dict[str, Any]:
        abs_cwd = normalize_cwd(cwd)
        if not os.path.isdir(abs_cwd):
            raise ValueError(f"cwd does not exist or is not a directory: {abs_cwd}")

        eff_sandbox = sandbox or get_default_setting(
            "CODEX_DEFAULT_SANDBOX", FALLBACK_DEFAULT_SANDBOX
        )
        eff_approval = approval_policy or get_default_setting(
            "CODEX_DEFAULT_APPROVAL", FALLBACK_DEFAULT_APPROVAL
        )
        eff_model = model or get_default_setting("CODEX_DEFAULT_MODEL")
        eff_effort = effort or get_default_setting("CODEX_DEFAULT_EFFORT")
        eff_service_tier = service_tier or get_default_setting(
            "CODEX_DEFAULT_SERVICE_TIER"
        )

        start_params: Dict[str, Any] = {
            "cwd": abs_cwd,
            "sandbox": eff_sandbox,
            "approvalPolicy": eff_approval,
            "ephemeral": False,
            "threadSource": "user",
        }
        thread_cfg: Dict[str, Any] = {}
        if eff_sandbox:
            thread_cfg["sandbox_mode"] = eff_sandbox
        if eff_model:
            start_params["model"] = eff_model
        if eff_service_tier:
            start_params["serviceTier"] = eff_service_tier
            thread_cfg["service_tier"] = eff_service_tier
        if eff_effort:
            thread_cfg["model_reasoning_effort"] = eff_effort
        if thread_cfg:
            start_params["config"] = thread_cfg

        res = self.call("thread/start", start_params, timeout=30.0)
        thread = res.get("thread") or {}
        thread_id = thread.get("id")
        if not thread_id:
            raise RuntimeError(f"thread/start returned no thread.id: {res}")

        if title:
            try:
                self.call(
                    "thread/name/set",
                    {"threadId": thread_id, "name": title.strip()[:120]},
                    timeout=15.0,
                )
            except Exception as exc:
                log_err(f"thread/name/set failed for {thread_id}: {exc}")

        tracker = TurnTracker(thread_id=thread_id)
        with self._state_lock:
            self._turns[thread_id] = tracker

        turn_params: Dict[str, Any] = {
            "threadId": thread_id,
            "cwd": abs_cwd,
            "input": [{"type": "text", "text": prompt}],
            "approvalPolicy": eff_approval,
        }
        turn_sandbox_policy = sandbox_mode_to_turn_policy(eff_sandbox)
        if turn_sandbox_policy:
            turn_params["sandboxPolicy"] = turn_sandbox_policy
        if eff_model:
            turn_params["model"] = eff_model
        if eff_effort:
            turn_params["effort"] = eff_effort
        if eff_service_tier:
            turn_params["serviceTier"] = eff_service_tier

        turn_res = self.call("turn/start", turn_params, timeout=30.0)
        turn_obj = turn_res.get("turn") or {}
        with self._state_lock:
            if turn_obj.get("id"):
                tracker.turn_id = turn_obj["id"]

        if not wait:
            out: Dict[str, Any] = {
                "thread_id": thread_id,
                "turn_id": tracker.turn_id,
                "cwd": abs_cwd,
                "title": title,
                "sandbox": eff_sandbox,
                "approval_policy": eff_approval,
                "status": "inProgress",
                "completed": False,
                "codex_app_unlocked": False,
                "note": "Turn started asynchronously. Call codex_get_task_status to monitor completion.",
            }
            if eff_model:
                out["model"] = eff_model
            if eff_effort:
                out["effort"] = eff_effort
            if eff_service_tier:
                out["service_tier"] = eff_service_tier
            return out

        summary = self.wait_for_turn(thread_id, float(timeout_seconds))
        summary["cwd"] = abs_cwd
        summary["sandbox"] = eff_sandbox
        summary["approval_policy"] = eff_approval
        if eff_model:
            summary["model"] = eff_model
        if eff_effort:
            summary["effort"] = eff_effort
        if eff_service_tier:
            summary["service_tier"] = eff_service_tier
        if title:
            summary["title"] = title
        return summary

    def continue_task(
        self,
        thread_id: str,
        prompt: str,
        cwd: Optional[str] = None,
        sandbox: Optional[str] = None,
        approval_policy: Optional[str] = None,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        service_tier: Optional[str] = None,
        wait: bool = True,
        timeout_seconds: int = 600,
    ) -> Dict[str, Any]:
        eff_sandbox = sandbox or get_default_setting(
            "CODEX_DEFAULT_SANDBOX", FALLBACK_DEFAULT_SANDBOX
        )
        eff_approval = approval_policy or get_default_setting(
            "CODEX_DEFAULT_APPROVAL", FALLBACK_DEFAULT_APPROVAL
        )
        eff_model = model or get_default_setting("CODEX_DEFAULT_MODEL")
        eff_effort = effort or get_default_setting("CODEX_DEFAULT_EFFORT")
        eff_service_tier = service_tier or get_default_setting(
            "CODEX_DEFAULT_SERVICE_TIER"
        )

        resume_params: Dict[str, Any] = {"threadId": thread_id}
        abs_cwd: Optional[str] = None
        if cwd:
            abs_cwd = normalize_cwd(cwd)
            resume_params["cwd"] = abs_cwd
        if eff_sandbox:
            resume_params["sandbox"] = eff_sandbox
        if eff_approval:
            resume_params["approvalPolicy"] = eff_approval
        resume_cfg: Dict[str, Any] = {}
        if eff_sandbox:
            resume_cfg["sandbox_mode"] = eff_sandbox
        if eff_model:
            resume_params["model"] = eff_model
        if eff_service_tier:
            resume_params["serviceTier"] = eff_service_tier
            resume_cfg["service_tier"] = eff_service_tier
        if eff_effort:
            resume_cfg["model_reasoning_effort"] = eff_effort
        if resume_cfg:
            resume_params["config"] = resume_cfg

        self.call("thread/resume", resume_params, timeout=30.0)

        tracker = TurnTracker(thread_id=thread_id)
        with self._state_lock:
            self._turns[thread_id] = tracker

        turn_params: Dict[str, Any] = {
            "threadId": thread_id,
            "input": [{"type": "text", "text": prompt}],
        }
        if abs_cwd:
            turn_params["cwd"] = abs_cwd
        if eff_approval:
            turn_params["approvalPolicy"] = eff_approval
        turn_sandbox_policy = sandbox_mode_to_turn_policy(eff_sandbox)
        if turn_sandbox_policy:
            turn_params["sandboxPolicy"] = turn_sandbox_policy
        if eff_model:
            turn_params["model"] = eff_model
        if eff_effort:
            turn_params["effort"] = eff_effort
        if eff_service_tier:
            turn_params["serviceTier"] = eff_service_tier

        turn_res = self.call("turn/start", turn_params, timeout=30.0)
        turn_obj = turn_res.get("turn") or {}
        with self._state_lock:
            if turn_obj.get("id"):
                tracker.turn_id = turn_obj["id"]

        if not wait:
            out: Dict[str, Any] = {
                "thread_id": thread_id,
                "turn_id": tracker.turn_id,
                "sandbox": eff_sandbox,
                "approval_policy": eff_approval,
                "status": "inProgress",
                "completed": False,
                "codex_app_unlocked": False,
            }
            if eff_model:
                out["model"] = eff_model
            if eff_effort:
                out["effort"] = eff_effort
            if eff_service_tier:
                out["service_tier"] = eff_service_tier
            return out

        summary = self.wait_for_turn(thread_id, float(timeout_seconds))
        summary["sandbox"] = eff_sandbox
        summary["approval_policy"] = eff_approval
        if eff_model:
            summary["model"] = eff_model
        if eff_effort:
            summary["effort"] = eff_effort
        if eff_service_tier:
            summary["service_tier"] = eff_service_tier
        return summary

    def get_task_status(self, thread_id: str, wait_seconds: int = 0) -> Dict[str, Any]:
        clamped_wait = max(0, min(int(wait_seconds), 300))
        with self._state_lock:
            exists = thread_id in self._turns
        if not exists:
            return self.read_thread(thread_id=thread_id, max_turns=3)
        return self.wait_for_turn(thread_id, float(clamped_wait))

    def steer_task(
        self, thread_id: str, prompt: str, turn_id: Optional[str] = None
    ) -> Dict[str, Any]:
        with self._state_lock:
            tracker = self._turns.get(thread_id)
            eff_turn_id = turn_id or (tracker.turn_id if tracker else None)
        if not eff_turn_id:
            raise ValueError(
                "Could not determine active turn_id; provide turn_id explicitly."
            )
        res = self.call(
            "turn/steer",
            {
                "threadId": thread_id,
                "expectedTurnId": eff_turn_id,
                "input": [{"type": "text", "text": prompt}],
            },
            timeout=30.0,
        )
        return {"thread_id": thread_id, "turn_id": eff_turn_id, "result": res}

    def interrupt_task(
        self, thread_id: str, turn_id: Optional[str] = None
    ) -> Dict[str, Any]:
        with self._state_lock:
            tracker = self._turns.get(thread_id)
            eff_turn_id = turn_id or (tracker.turn_id if tracker else None)
        if not eff_turn_id:
            raise ValueError(
                "Could not determine active turn_id; provide turn_id explicitly."
            )
        self.call(
            "turn/interrupt",
            {"threadId": thread_id, "turnId": eff_turn_id},
            timeout=30.0,
        )
        # Wait briefly for turn/completed notification then unsubscribe
        summary = self.wait_for_turn(thread_id, 5.0)
        if not summary.get("codex_app_unlocked"):
            unlocked = self.try_unsubscribe(thread_id)
            summary["codex_app_unlocked"] = unlocked
        return summary

    def respond_approval(
        self,
        request_id: str,
        decision: Optional[str] = None,
        content: Any = None,
        answers: Optional[Dict[str, Any]] = None,
        meta: Any = None,
        permissions: Optional[Dict[str, Any]] = None,
        scope: Optional[str] = None,
        wait_seconds: int = 0,
    ) -> Dict[str, Any]:
        key = str(request_id)
        with self._state_lock:
            entry = self._pending_approvals.get(key)
        if entry is None:
            raise ValueError(f"No pending request found for request_id={request_id}")

        wire_result = build_server_request_response(
            method=entry["method"],
            params=entry["params"],
            decision=decision,
            content=content,
            answers=answers,
            meta=meta,
            permissions=permissions,
            scope=scope,
        )

        with self._state_lock:
            entry = self._pending_approvals.pop(key, None)
        if entry is None:
            raise ValueError(f"Pending request already resolved for request_id={request_id}")

        self._send_raw(
            {
                "jsonrpc": "2.0",
                "id": entry["raw_id"],
                "result": wire_result,
            }
        )
        out: Dict[str, Any] = {
            "request_id": key,
            "kind": entry.get("kind") or "approval",
            "thread_id": entry["thread_id"],
            "method": entry["method"],
            "response": wire_result,
            "status": "sent",
        }
        if decision is not None:
            out["decision"] = decision

        clamped_wait = max(0, min(int(wait_seconds or 0), 300))
        if clamped_wait > 0 and entry["thread_id"]:
            with self._state_lock:
                tracked = entry["thread_id"] in self._turns
            if tracked:
                out["turn_status"] = self.wait_for_turn(
                    entry["thread_id"], float(clamped_wait)
                )
        return out

    def list_projects(self, name: Optional[str] = None) -> Dict[str, Any]:
        codex_home = self._codex_home or os.environ.get(
            "CODEX_HOME", os.path.expanduser("~/.codex")
        )
        gs_db = os.path.join(codex_home, ".codex-global-state.sqlite")
        projects: List[Dict[str, Any]] = []
        if os.path.isfile(gs_db):
            try:
                conn = sqlite3.connect(f"file:{gs_db}?mode=ro", uri=True)
                try:
                    row = conn.execute(
                        "SELECT value FROM settings WHERE key = ?",
                        ("local-projects",),
                    ).fetchone()
                finally:
                    conn.close()
                if row and row[0]:
                    raw = json.loads(row[0])
                    if isinstance(raw, dict):
                        for pid, p in raw.items():
                            if not isinstance(p, dict):
                                continue
                            pname = p.get("name") or ""
                            if name and name.lower() not in pname.lower():
                                continue
                            roots = p.get("rootPaths") or []
                            projects.append(
                                {
                                    "project_id": p.get("id") or pid,
                                    "name": pname,
                                    "root_paths": roots,
                                    "primary_cwd": roots[0] if roots else None,
                                    "updated_at": p.get("updatedAt"),
                                }
                            )
            except Exception as exc:
                log_err(f"Failed reading local-projects from {gs_db}: {exc}")

        projects.sort(key=lambda x: x.get("updated_at") or 0, reverse=True)
        return {"count": len(projects), "projects": projects}

    def list_threads(
        self,
        cwd: Optional[str] = None,
        search_term: Optional[str] = None,
        limit: int = 15,
        include_subdirectories: bool = True,
    ) -> Dict[str, Any]:
        req_limit = max(1, min(int(limit), 50))
        abs_cwd = normalize_cwd(cwd) if cwd else None

        params: Dict[str, Any] = {
            "limit": 50 if (abs_cwd and include_subdirectories) else req_limit,
            "archived": False,
            "useStateDbOnly": True,
        }
        if abs_cwd and not include_subdirectories:
            params["cwd"] = abs_cwd
        if search_term:
            params["searchTerm"] = search_term

        res = self.call("thread/list", params, timeout=30.0)
        raw_list = res.get("data") or []
        seen = set()
        threads: List[Dict[str, Any]] = []
        prefix = (abs_cwd.rstrip(os.sep) + os.sep) if abs_cwd else None
        for t in raw_list:
            if not isinstance(t, dict):
                continue
            tid = t.get("id")
            if not tid or tid in seen:
                continue
            t_cwd = t.get("cwd") or ""
            if abs_cwd and include_subdirectories:
                norm_t = normalize_cwd(t_cwd) if t_cwd else ""
                if norm_t != abs_cwd and not (prefix and norm_t.startswith(prefix)):
                    continue
            seen.add(tid)
            threads.append(
                {
                    "thread_id": tid,
                    "name": t.get("name"),
                    "preview": truncate(t.get("preview"), 160),
                    "cwd": t_cwd,
                    "originator": t.get("originator"),
                    "source": t.get("source"),
                    "updated_at": t.get("updatedAt"),
                    "status": t.get("status"),
                }
            )
            if len(threads) >= req_limit:
                break
        return {"count": len(threads), "threads": threads}

    def read_thread(self, thread_id: str, max_turns: int = 10) -> Dict[str, Any]:
        res = self.call(
            "thread/read",
            {"threadId": thread_id, "includeTurns": True},
            timeout=30.0,
        )
        thread = res.get("thread") or {}
        raw_turns = thread.get("turns") or []
        slice_turns = raw_turns[-max(1, min(int(max_turns), 30)) :]
        formatted_turns: List[Dict[str, Any]] = []
        for turn in slice_turns:
            if not isinstance(turn, dict):
                continue
            user_texts: List[str] = []
            agent_texts: List[str] = []
            cmds: List[Dict[str, Any]] = []
            files: List[Any] = []
            mcp_calls: List[Dict[str, Any]] = []
            for item in turn.get("items") or []:
                if not isinstance(item, dict):
                    continue
                itype = item.get("type")
                if itype == "userMessage":
                    content = item.get("content") or []
                    for c in content:
                        if isinstance(c, dict) and c.get("text"):
                            user_texts.append(c["text"])
                elif itype == "agentMessage":
                    if item.get("text"):
                        agent_texts.append(item["text"])
                elif itype == "commandExecution":
                    cmds.append(
                        {
                            "command": item.get("command"),
                            "exit_code": item.get("exitCode"),
                            "status": item.get("status"),
                            "output": truncate(item.get("aggregatedOutput"), 800),
                        }
                    )
                elif itype == "fileChange":
                    files.append(item.get("changes"))
                elif itype == "mcpToolCall":
                    mcp_calls.append(summarize_mcp_tool_call(item, output_limit=600))
            formatted_turns.append(
                {
                    "turn_id": turn.get("id"),
                    "status": turn.get("status"),
                    "user": truncate("\n".join(user_texts), 3000),
                    "agent": truncate("\n\n".join(agent_texts), 4000),
                    "commands": cmds[-10:],
                    "file_changes": files,
                    "mcp_tool_calls": mcp_calls[-15:],
                    "error": turn.get("error"),
                }
            )
        return {
            "thread_id": thread.get("id") or thread_id,
            "name": thread.get("name"),
            "cwd": thread.get("cwd"),
            "originator": thread.get("originator"),
            "status": thread.get("status"),
            "total_turns": len(raw_turns),
            "turns": formatted_turns,
        }


# ---------- MCP Tool Definitions ----------

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "codex_start_task",
        "description": (
            "Start a new persistent Codex conversation thread via local `codex app-server` "
            "and run the initial coding/testing/debugging task. Threads are saved to ~/.codex "
            "with Codex Desktop originator metadata and unlocked on completion so they appear "
            "natively in the Codex App sidebar under the matching `cwd` project."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "Clear, detailed task plan, file context, and test/verification criteria for Codex.",
                },
                "cwd": {
                    "type": "string",
                    "description": "Absolute path to the project directory (match the folder opened in Codex App).",
                },
                "title": {
                    "type": "string",
                    "description": "Short human-readable title shown in the Codex App sidebar.",
                },
                "sandbox": {
                    "type": "string",
                    "enum": ["workspace-write", "read-only", "danger-full-access"],
                    "description": "Codex sandbox mode. Defaults to workspace-write.",
                },
                "approval_policy": {
                    "type": "string",
                    "enum": ["never", "on-request", "untrusted"],
                    "description": "Approval policy. Defaults to never (autonomous within workspace sandbox).",
                },
                "model": {
                    "type": "string",
                    "description": "Optional Codex model override (defaults to CODEX_DEFAULT_MODEL).",
                },
                "effort": {
                    "type": "string",
                    "description": "Optional reasoning effort (e.g. low, medium, high, xhigh; defaults to CODEX_DEFAULT_EFFORT).",
                },
                "service_tier": {
                    "type": "string",
                    "description": "Optional service speed tier (e.g. default, priority/fast; defaults to CODEX_DEFAULT_SERVICE_TIER).",
                },
                "wait": {
                    "type": "boolean",
                    "description": "Wait for turn completion (default true). Set false for async execution.",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": "Max seconds to wait when wait=true (default 600).",
                },
            },
            "required": ["prompt", "cwd"],
        },
    },
    {
        "name": "codex_continue_task",
        "description": (
            "Continue an existing Codex thread by `thread_id` (e.g. to fix failing tests, "
            "apply review feedback, or debug further). Keeps all follow-up work in the same "
            "Codex App thread and releases the writer lock when finished."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {
                    "type": "string",
                    "description": "Existing Codex thread ID.",
                },
                "prompt": {
                    "type": "string",
                    "description": "Follow-up instructions, bug details, or review comments for Codex.",
                },
                "cwd": {
                    "type": "string",
                    "description": "Optional workspace path override.",
                },
                "sandbox": {
                    "type": "string",
                    "enum": ["workspace-write", "read-only", "danger-full-access"],
                },
                "approval_policy": {
                    "type": "string",
                    "enum": ["never", "on-request", "untrusted"],
                },
                "model": {"type": "string"},
                "effort": {"type": "string"},
                "service_tier": {"type": "string"},
                "wait": {
                    "type": "boolean",
                    "description": "Wait for turn completion (default true).",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": "Max seconds to wait when wait=true (default 600).",
                },
            },
            "required": ["thread_id", "prompt"],
        },
    },
    {
        "name": "codex_get_task_status",
        "description": (
            "Check progress or wait for completion of an asynchronous or timed-out Codex turn. "
            "Releases the Codex App writer lock once the turn completes."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {"type": "string"},
                "wait_seconds": {
                    "type": "integer",
                    "description": "Optional seconds to wait for completion (0-300, default 0).",
                },
            },
            "required": ["thread_id"],
        },
    },
    {
        "name": "codex_steer_task",
        "description": "Send mid-turn guidance or corrections to a currently running Codex turn.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {"type": "string"},
                "prompt": {"type": "string"},
                "turn_id": {
                    "type": "string",
                    "description": "Optional active turn ID (auto-detected if omitted).",
                },
            },
            "required": ["thread_id", "prompt"],
        },
    },
    {
        "name": "codex_interrupt_task",
        "description": "Interrupt a currently running Codex turn and unlock the thread for Codex App.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {"type": "string"},
                "turn_id": {"type": "string"},
            },
            "required": ["thread_id"],
        },
    },
    {
        "name": "codex_respond_approval",
        "description": (
            "Respond to a pending Codex server request surfaced in `pending_approvals`: "
            "(1) command/file/permissions approvals (pass `decision`), "
            "(2) MCP server elicitations such as Computer Use app permission prompts "
            "(`mcpServer/elicitation/request`: pass `decision` and optional `content` / `meta`), or "
            "(3) tool user-input questions (`item/tool/requestUserInput`: pass `answers` mapping question IDs to answers). "
            "Optionally pass `wait_seconds` (1-300) to wait for the turn to resume and report updated status."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "request_id": {"type": "string"},
                "decision": {
                    "type": "string",
                    "enum": ["accept", "acceptForSession", "decline", "cancel"],
                    "description": "Approval or elicitation decision (required for approval & mcp_elicitation; optional cancel/decline for user_input).",
                },
                "content": {
                    "description": "Optional structured form payload for `mcpServer/elicitation/request` when decision is accept (matching params.requestedSchema).",
                },
                "answers": {
                    "type": "object",
                    "description": "For `item/tool/requestUserInput`: object mapping each question `id` to a string, array of strings, or `{answers: [...]}`.",
                },
                "meta": {
                    "type": "object",
                    "description": "Optional `_meta` object for `mcpServer/elicitation/request` form-mode actions.",
                },
                "permissions": {
                    "type": "object",
                    "description": "Optional explicit GrantedPermissionProfile override for `item/permissions/requestApproval`.",
                },
                "scope": {
                    "type": "string",
                    "enum": ["turn", "session"],
                    "description": "Optional grant scope for `item/permissions/requestApproval`.",
                },
                "wait_seconds": {
                    "type": "integer",
                    "description": "Optional seconds (0-300, default 0) to wait for turn progress/completion after sending the response.",
                },
            },
            "required": ["request_id"],
        },
    },
    {
        "name": "codex_list_projects",
        "description": (
            "List local project folders registered in the Codex App sidebar (name -> local root path), "
            "optionally filtered by project name. Use this during codex-bridge mode onboarding or "
            "whenever the user refers to a Codex project by name (e.g. my-app)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Optional case-insensitive substring filter on project name.",
                },
            },
        },
    },
    {
        "name": "codex_list_threads",
        "description": (
            "List recent local Codex threads (including threads created directly in Codex App), "
            "optionally filtered by project `cwd` (matches subdirectories by default) or `search_term`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {
                    "type": "string",
                    "description": "Optional project directory filter.",
                },
                "search_term": {
                    "type": "string",
                    "description": "Optional search keyword.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max threads to return (1-50, default 15).",
                },
                "include_subdirectories": {
                    "type": "boolean",
                    "description": "When cwd is provided, also match threads in subdirectories (default true).",
                },
            },
        },
    },
    {
        "name": "codex_read_thread",
        "description": (
            "Read recent turns (user prompts, Codex replies, commands, file changes, MCP/Computer Use tool calls) "
            "from any local Codex thread so Antigravity can sync context after you chat directly in Codex App."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {"type": "string"},
                "max_turns": {
                    "type": "integer",
                    "description": "Number of recent turns to include (1-30, default 10).",
                },
            },
            "required": ["thread_id"],
        },
    },
]


class McpStdioServer:
    def __init__(self, client: CodexAppServerClient) -> None:
        self.client = client
        self._stdout_lock = threading.Lock()

    def send(self, payload: Dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False)
        with self._stdout_lock:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()

    def send_result(self, req_id: Any, result: Any) -> None:
        self.send({"jsonrpc": "2.0", "id": req_id, "result": result})

    def send_error(self, req_id: Any, code: int, message: str) -> None:
        self.send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": code, "message": message},
            }
        )

    def dispatch_tool(self, name: str, args: Dict[str, Any]) -> Any:
        if name == "codex_start_task":
            return self.client.start_task(
                prompt=args["prompt"],
                cwd=args["cwd"],
                title=args.get("title"),
                sandbox=args.get("sandbox"),
                approval_policy=args.get("approval_policy"),
                model=args.get("model"),
                effort=args.get("effort"),
                service_tier=args.get("service_tier"),
                wait=bool(args.get("wait", True)),
                timeout_seconds=int(args.get("timeout_seconds", 600)),
            )
        if name == "codex_continue_task":
            return self.client.continue_task(
                thread_id=args["thread_id"],
                prompt=args["prompt"],
                cwd=args.get("cwd"),
                sandbox=args.get("sandbox"),
                approval_policy=args.get("approval_policy"),
                model=args.get("model"),
                effort=args.get("effort"),
                service_tier=args.get("service_tier"),
                wait=bool(args.get("wait", True)),
                timeout_seconds=int(args.get("timeout_seconds", 600)),
            )
        if name == "codex_get_task_status":
            return self.client.get_task_status(
                thread_id=args["thread_id"],
                wait_seconds=int(args.get("wait_seconds", 0)),
            )
        if name == "codex_steer_task":
            return self.client.steer_task(
                thread_id=args["thread_id"],
                prompt=args["prompt"],
                turn_id=args.get("turn_id"),
            )
        if name == "codex_interrupt_task":
            return self.client.interrupt_task(
                thread_id=args["thread_id"],
                turn_id=args.get("turn_id"),
            )
        if name == "codex_respond_approval":
            return self.client.respond_approval(
                request_id=args["request_id"],
                decision=args.get("decision"),
                content=args.get("content"),
                answers=args.get("answers"),
                meta=args.get("meta"),
                permissions=args.get("permissions"),
                scope=args.get("scope"),
                wait_seconds=int(args.get("wait_seconds", 0)),
            )
        if name == "codex_list_projects":
            return self.client.list_projects(name=args.get("name"))
        if name == "codex_list_threads":
            return self.client.list_threads(
                cwd=args.get("cwd"),
                search_term=args.get("search_term"),
                limit=int(args.get("limit", 15)),
                include_subdirectories=bool(args.get("include_subdirectories", True)),
            )
        if name == "codex_read_thread":
            return self.client.read_thread(
                thread_id=args["thread_id"],
                max_turns=int(args.get("max_turns", 10)),
            )
        raise ValueError(f"Unknown tool: {name}")

    def handle_request(self, msg: Dict[str, Any]) -> None:
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        # Notifications have no id
        if req_id is None:
            return

        try:
            if method == "initialize":
                proto = params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION
                self.send_result(
                    req_id,
                    {
                        "protocolVersion": proto,
                        "capabilities": {"tools": {}},
                        "serverInfo": {
                            "name": SERVER_NAME,
                            "version": SERVER_VERSION,
                        },
                    },
                )
            elif method == "ping":
                self.send_result(req_id, {})
            elif method == "tools/list":
                self.send_result(req_id, {"tools": TOOLS})
            elif method == "tools/call":
                tool_name = params.get("name", "")
                tool_args = params.get("arguments") or {}
                try:
                    result_obj = self.dispatch_tool(tool_name, tool_args)
                    self.send_result(
                        req_id,
                        {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(
                                        result_obj, ensure_ascii=False, indent=2
                                    ),
                                }
                            ],
                            "isError": False,
                        },
                    )
                except Exception as exc:
                    self.send_result(
                        req_id,
                        {
                            "content": [
                                {
                                    "type": "text",
                                    "text": f"Error executing `{tool_name}`: {exc}",
                                }
                            ],
                            "isError": True,
                        },
                    )
            else:
                self.send_error(req_id, -32601, f"Method not found: {method}")
        except Exception as exc:
            self.send_error(req_id, -32603, f"Internal error: {exc}")

    def serve_forever(self) -> None:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                log_err(f"Invalid JSON on stdin: {exc}")
                continue
            if not isinstance(msg, dict):
                continue

            # Run tools/call on worker threads so concurrent MCP calls never block
            if msg.get("method") == "tools/call":
                t = threading.Thread(
                    target=self.handle_request, args=(msg,), daemon=True
                )
                t.start()
            else:
                self.handle_request(msg)


def main() -> None:
    client = CodexAppServerClient()
    server = McpStdioServer(client)

    def _on_signal(_signum: int, _frame: Any) -> None:
        client.shutdown()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    try:
        server.serve_forever()
    finally:
        client.shutdown()


if __name__ == "__main__":
    main()
