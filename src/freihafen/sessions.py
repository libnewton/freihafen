"""Agent sessions (Claude Code, Codex) as SessionStart hooks record them.

A marker engines/<id>/sessions/<session_id> holds [pid, start time] of the
agent process that ran the hook. The start time guards against PID reuse.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from . import paths
from .common import read_json

SHELLS = {"sh", "bash", "dash", "zsh", "fish"}


def hook_input() -> dict:
    """The JSON an agent passes to hooks on stdin; {} when run by hand."""
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def session_id(hook: dict) -> str | None:
    sid = hook.get("session_id")
    return sid if isinstance(sid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", sid) else None


def proc_stat(pid: int, proc: Path = Path("/proc")) -> tuple[str, int, str] | None:
    """(comm, ppid, start time) of a process, or None if it is gone."""
    try:
        text = (proc / str(pid) / "stat").read_text()
    except OSError:
        return None
    comm = text[text.index("(") + 1:text.rindex(")")]
    fields = text[text.rindex(")") + 2:].split()  # starts at field 3, "state"
    return comm, int(fields[1]), fields[19]


def agent_process(start: int) -> list | None:
    """[pid, start time] of the agent running this hook: the nearest ancestor
    of `start` that isn't a shell."""
    pid = start
    while pid > 1 and (info := proc_stat(pid)):
        comm, ppid, began = info
        if comm not in SHELLS:
            return [pid, began]
        pid = ppid
    return None


def alive(owner) -> bool:
    return (isinstance(owner, list) and len(owner) == 2 and isinstance(owner[0], int)
            and (info := proc_stat(owner[0])) is not None and info[2] == owner[1])


def live_sessions(sessions: Path) -> int:
    """Count sessions whose agent still runs, and forget the rest. A session
    whose process couldn't be identified counts as live."""
    count = 0
    for marker in sessions.glob("*"):
        owner = read_json(marker).get("process")
        if owner is None or alive(owner):
            count += 1
        else:
            marker.unlink(missing_ok=True)
    return count


def agent_pids() -> set[int]:
    """Agent processes that SessionStart hooks recorded and that still run."""
    agents = set()
    for marker in (paths.state_dir() / "engines").glob("*/sessions/*"):
        owner = read_json(marker).get("process")
        if alive(owner):
            agents.add(owner[0])
    return agents
