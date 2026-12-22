"""freihafen: a Docker engine per project for agents in Claude Code's (and Codex's) sandbox.

  freihafen engine up [PROJECT]      SessionStart hook: start the project's guard
                                     and the router, which agents use as DOCKER_HOST
  freihafen engine end [PROJECT]     SessionEnd hook: stop the guard after the last session
  freihafen engine hold [PROJECT]    PreToolUse hook for shell commands: create the
                                     engine's placeholders before the sandbox does
  freihafen engine release [PROJECT] PostToolUse hook: remove them unless the engine runs
  freihafen engine down [PROJECT]    stop the project's engine
  freihafen engine rm [PROJECT]      stop it and delete its images and state
  freihafen engine env               print the DOCKER_HOST exports for your shell
  freihafen engine status            list engines and forwarded ports
  freihafen engine run ID            internal: the guard, started by systemd
  freihafen engine cleanup ID        internal: run by systemd after the guard stops
  freihafen engine clean             internal: the timer cleaning up after stopped engines
  freihafen route                    internal: the router behind every agent's DOCKER_HOST
  freihafen ports                    internal: the port bridge
  freihafen family pre|post|permit   PreToolUse/PostToolUse/PermissionRequest hook:
                                     Claude's session tools and Codex's thread tools
                                     reach only the session's own family

Hooks read the agent's hook JSON on stdin. PROJECT defaults to the current folder.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from .common import die


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if not args or args[0] in ("-h", "--help"):
        print(__doc__)
        return
    command, rest = args[0], args[1:]
    if command == "route":
        from .router import serve_router
        asyncio.run(serve_router())
        return
    if command == "ports":
        from .ports import serve_ports
        asyncio.run(serve_ports())
        return
    if command == "family" and rest in (["pre"], ["post"], ["permit"]):
        from . import family
        from .sessions import hook_input
        family.main(rest[0], hook_input())
        return
    if command != "engine" or not rest:
        die(f"unknown command: {' '.join(args)}; see 'freihafen --help'")

    from . import engine
    from .sessions import hook_input
    action, rest = rest[0], rest[1:]
    target = Path(rest[0]).expanduser() if rest else Path.cwd()
    if action == "up":
        engine.cmd_up(target, hook_input())
    elif action == "end":
        engine.cmd_end(target, hook_input())
    elif action == "hold":
        engine.cmd_hold(target)
    elif action == "release":
        engine.cmd_release(target)
    elif action == "down":
        engine.cmd_down(target)
    elif action == "rm":
        engine.cmd_rm(target)
    elif action == "env":
        print(engine.env_exports(), end="")
    elif action == "status":
        engine.cmd_status()
    elif action == "run" and rest:
        engine.cmd_run(rest[0])
    elif action == "cleanup" and rest:
        engine.cmd_cleanup(rest[0])
    elif action == "clean" and not rest:
        engine.cmd_clean()
    else:
        die(f"unknown command: engine {' '.join([action, *rest])}")
