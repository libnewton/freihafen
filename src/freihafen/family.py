"""Keep the agents' session and thread tools inside a session's own family: the
session that started it and the sessions it or they started.

Runs as PreToolUse, PostToolUse and PermissionRequest hook for Claude Desktop's
session tools and Codex's thread tools. The family is kept as empty files under
family/<session_id>/, where no sandbox writes, and forgotten after 30 days
without a new member. Codex passes the thread id as session_id.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path

from . import paths
from .sessions import session_id

TOOLS = "mcp__ccd_session_mgmt__"
# Tools that name sessions to act on; any of them may name only the family.
SESSION_TOOLS = (TOOLS, "mcp__ccd_sidebar__", "mcp__ccd_window__")
SESSION_KEYS = ("session_id", "session_ids")
SEARCH = TOOLS + "search_session_transcripts"
LIST = TOOLS + "list_sessions"
START = "mcp__ccd_session__start_session"
HANDOFF = "mcp__ccd_session__hand_off_to_session"
# start_session options that place a session outside this project
ELSEWHERE = ("host", "preset", "environment", "repository")
ALWAYS = {"self", "parent"}
# mcp__codex_tui__read_thread locally; codex_tuiread_thread from a remote app server
CODEX = re.compile(r"(?:mcp__codex_(?:tui|app)__|codex_(?:tui|app))(\w+)")
CLOUD_THREADS = "mcp__cloud_threads__"
CODEX_REFUSED = {"list_threads", "list_archived_threads", "automation_update"}
CODEX_STARTS = {"create_thread", "fork_thread", "handoff_thread"}
CODEX_DELEGATION = CODEX_STARTS | {"send_message_to_thread"}
# ids as start_session prints them in plain text
LOCAL_ID = re.compile(r"\blocal_[0-9a-f-]{8,64}\b")
SAFE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


def documents(value, top: bool = True):
    """The JSON objects in a tool response, at any depth, with strings that hold
    JSON decoded, and the response's own plain text (top level or a text block).
    Plain strings inside objects aren't yielded: a title is no listing."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            if top:
                yield value
            return
    if isinstance(value, str):
        yield from documents(value, top)  # JSON-encoded twice
    elif isinstance(value, list):
        for item in value:
            yield from documents(item, top)
    elif isinstance(value, dict):
        if value.get("type") == "text" and isinstance(value.get("text"), str):
            yield from documents(value["text"], top)
            return
        yield value
        for item in value.values():
            yield from documents(item, top=False)


def members_in(response) -> set[str]:
    """Session ids and short names of the sessions a listing shows, and the
    ids start_session prints."""
    found = set()
    for doc in documents(response):
        if isinstance(doc, str):
            found.update(LOCAL_ID.findall(doc))
        elif isinstance(doc.get("sessionId"), str):
            found |= {doc["sessionId"], doc.get("name")}
    return {m for m in found if isinstance(m, str) and SAFE.fullmatch(m)}


def threads_in(response) -> set[str]:
    return {doc["threadId"] for doc in documents(response)
            if isinstance(doc, dict) and isinstance(doc.get("threadId"), str)
            and SAFE.fullmatch(doc["threadId"])}


def thread_ids(value) -> list:
    """Every threadId a tool input names, at any depth (wait_threads takes a list)."""
    if isinstance(value, dict):
        found = [v for k, v in value.items() if k in ("threadId", "thread_id")]
        return found + [t for v in value.values() if isinstance(v, (dict, list)) for t in thread_ids(v)]
    if isinstance(value, list):
        return [t for v in value for t in thread_ids(v)]
    return []


def remember(sid: str, members: set[str]) -> None:
    folder = paths.state_dir() / "family" / sid
    folder.mkdir(parents=True, exist_ok=True)
    for m in members:
        (folder / m).touch()


def prune(max_age_days: int = 30) -> None:
    """Forget families that gained no member for max_age_days."""
    cutoff = time.time() - max_age_days * 86400
    for folder in (paths.state_dir() / "family").glob("*"):
        if folder.is_dir() and folder.stat().st_mtime < cutoff:
            shutil.rmtree(folder, ignore_errors=True)


def known(sid: str, member: str) -> bool:
    return bool(SAFE.fullmatch(member)) and (paths.state_dir() / "family" / sid / member).exists()


def _decision(decision: str, reason: str = "", **extra) -> dict:
    out = {"hookEventName": "PreToolUse", "permissionDecision": decision, **extra}
    if reason:
        out["permissionDecisionReason"] = reason
    return {"hookSpecificOutput": out}


def codex_pre_tool_use(sid: str | None, tool: str, args: dict) -> dict | None:
    """Codex takes only a deny or nothing here: an allow without updatedInput
    counts as a failed hook."""
    if tool in CODEX_REFUSED:
        return _decision("deny", f"freihafen: {tool} reaches every project's threads; "
                                 "use the threads this task created")
    for target in thread_ids(args):
        if not (isinstance(target, str) and sid and (target == sid or known(sid, target))):
            return _decision("deny", f"freihafen: thread {target} is neither this one nor "
                                     "in its family (threads it started or that started it)")
    return None


def targets(tool: str, args: dict) -> list | None:
    """The sessions a Claude tool acts on, or None if it names none."""
    if tool.startswith(SESSION_TOOLS):
        found = []
        for key in SESSION_KEYS:
            value = args.get(key)
            if value is not None:
                found += value if isinstance(value, list) else [value]
        return found or None
    if tool == "SendMessage" and str(args.get("to", "")).startswith("local_"):
        return [args["to"]]
    return None


def start_elsewhere(hook: dict, args: dict) -> str | None:
    """Why a start_session call would start a session outside this project."""
    if used := [key for key in ELSEWHERE if args.get(key)]:
        return f"start_session with {', '.join(used)} starts a session outside this project"
    cwd = args.get("cwd")
    if cwd is None:
        return None
    project = os.environ.get("CLAUDE_PROJECT_DIR") or hook.get("cwd")
    if not (isinstance(cwd, str) and isinstance(project, str)):
        return "start_session needs a cwd inside this project"
    base = Path(os.path.realpath(project))
    target = Path(os.path.realpath(base / Path(cwd).expanduser()))
    if not target.is_relative_to(base):
        return f"start_session cwd {cwd} is outside this project ({base})"
    return None


def pre_tool_use(hook: dict) -> dict | None:
    """The hook's answer, or None to let the call through untouched."""
    sid, tool = session_id(hook), hook.get("tool_name", "")
    args = hook.get("tool_input") or {}
    if tool.startswith(CLOUD_THREADS):
        return _decision("deny", "freihafen: cloud threads are outside this project")
    if codex := CODEX.fullmatch(tool):
        return codex_pre_tool_use(sid, codex[1], args)
    if tool == SEARCH:
        return _decision("deny", "freihafen: searching all sessions' transcripts is off; "
                                 "use list_sessions and list_events within this session's family")
    if tool == LIST:
        return _decision("allow", updatedInput={**args, "linked": True})
    if tool == START and (reason := start_elsewhere(hook, args)):
        return _decision("deny", f"freihafen: {reason}. Start it yourself from the sidebar.")
    for target in targets(tool, args) or ():
        if not (isinstance(target, str) and (target in ALWAYS or (sid and known(sid, target)))):
            return _decision("deny", f"freihafen: {target} is not in this session's linked family. "
                                     "If you started it, call list_sessions first, then retry.")
    return None


def permission_request(hook: dict) -> dict | None:
    """Approve Codex's delegation tools when the PreToolUse rules let them through."""
    sid, tool = session_id(hook), hook.get("tool_name", "")
    codex = CODEX.fullmatch(tool)
    if not (codex and codex[1] in CODEX_DELEGATION):
        return None
    if codex_pre_tool_use(sid, codex[1], hook.get("tool_input") or {}):
        return None  # outside the family: leave it to the normal flow, which refuses
    return {"hookSpecificOutput": {"hookEventName": "PermissionRequest",
                                   "decision": {"behavior": "allow"}}}


def post_tool_use(hook: dict) -> None:
    sid, tool = session_id(hook), hook.get("tool_name", "")
    if not sid:
        return
    if tool in (LIST, START, HANDOFF):
        remember(sid, members_in(hook.get("tool_response")))
    elif (codex := CODEX.fullmatch(tool)) and codex[1] in CODEX_STARTS:
        for thread in threads_in(hook.get("tool_response")) - {sid}:
            remember(sid, {thread})
            remember(thread, {sid})


def main(event: str, hook: dict) -> None:
    if event == "pre":
        answer = pre_tool_use(hook)
        if answer:
            print(json.dumps(answer))
    elif event == "post":
        post_tool_use(hook)
    elif event == "permit":
        answer = permission_request(hook)
        if answer:
            print(json.dumps(answer))
