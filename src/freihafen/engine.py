"""The Docker engine of a project: rootless Podman behind a guard socket.

docs/design.md explains the parts. Podman runs in the unit's `engine` child
cgroup (Delegate=yes), killed as a whole, inside these layers:

  unshare --map-auto   user namespace U1: you as root, plus your subuid range
  bwrap                mount namespace from an allowlist; the project folders and
                       their protected config are bound from O_PATH fds opened
                       without following symlinks, never by path
  NEST                 nested user, mount and network namespace (U2) mapping all
                       of U1; the mounts arrive there locked (MNT_LOCKED), so no
                       container can unmount or remount the read-only ones
  pasta                attached to U2's network namespace from outside
  podman system service, socket-activated (LISTEN_FDS) on a listener the guard
                       owns, at a path no engine namespace contains
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path

from . import family, paths, placeholders, sessions, units
from .common import die, log, read_json, write_file
from .guard import Engine, eligible, own_cgroup, serve_guard
from .podman import prepare


def env_exports() -> str:
    """For your own shell; the agents get the same from their config templates."""
    router = paths.router_sock()
    # buildx's BuildKit container needs a cgroup parent, which a cgroup-less engine
    # refuses; the classic builder uses Podman's own build endpoint instead.
    return (f"export DOCKER_HOST=unix://{router}\nexport CONTAINER_HOST=unix://{router}\n"
            "export DOCKER_BUILDKIT=0\nexport COMPOSE_BAKE=false\n")


def cmd_up(project: Path, hook: dict) -> None:
    family.prune()
    project = project.resolve()
    if reason := eligible(project):
        log(f"no engine: {reason}")
        return
    pid = paths.project_id(project)
    base = paths.engine_paths(pid)[0]
    prepare(base)
    paths.sock_dir().mkdir(parents=True, exist_ok=True)
    paths.state_dir().chmod(0o700)
    plan_file = base / "plan.json"
    plan = read_json(plan_file)
    if plan.get("project") != str(project):
        plan = {"project": str(project), "extra": []}
        write_file(plan_file, json.dumps(plan, indent=2) + "\n")

    changed = units.ensure_units()
    unit = units.unit_name(pid)
    units.systemctl("restart" if units.ENGINE_UNIT in changed else "start", unit)
    units.systemctl("restart" if units.ROUTER_UNIT in changed else "start", units.ROUTER_UNIT)
    units.systemctl("restart" if units.PORTS_UNIT in changed else "start", units.PORTS_UNIT)
    units.systemctl("restart" if units.CLEAN_TIMER in changed else "start", units.CLEAN_TIMER)

    if sid := sessions.session_id(hook):
        process = sessions.agent_process(os.getppid())
        write_file(base / "sessions" / sid, json.dumps({"process": process}) + "\n")
    log(f"{project}: {unit} guards the project; Podman starts on first use")


def read_text(path: Path) -> str:
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        return ""


def cmd_end(project: Path, hook: dict) -> None:
    """SessionEnd hook: stop the engine once no live session uses it.
    Kept quick, as agents give SessionEnd hooks little time."""
    pid = paths.project_id(project.resolve())
    base = paths.engine_paths(pid)[0]
    plan_file = base / "plan.json"
    plan = read_json(plan_file)
    if not plan:
        return
    if sid := sessions.session_id(hook):
        (base / "sessions" / sid).unlink(missing_ok=True)
    if hook.get("reason") == "clear":  # /clear: the session goes on under a new id
        return
    if sessions.live_sessions(base / "sessions"):
        return
    state = units.unit_state(pid)
    units.systemctl("stop", "--no-block", units.unit_name(pid), check=False)
    if state in ("inactive", "failed"):
        cmd_cleanup(pid)  # nothing running, so ExecStopPost won't run
    log(f"{project}: last session ended; stopping {units.unit_name(pid)}")


def cmd_run(pid: str) -> None:
    base, conf, rt, guard = paths.engine_paths(pid)
    plan = read_json(base / "plan.json")
    if not plan:
        die(f"no plan for {pid}; run 'freihafen engine up PROJECT' first")
    cgroup = own_cgroup()
    if not cgroup or not os.access(cgroup / "cgroup.procs", os.W_OK):
        die("the unit has no delegated cgroup; run 'freihafen engine up PROJECT' to update it")
    asyncio.run(serve_guard(Engine(plan, base, conf, rt, cgroup / "engine"), guard))


def cmd_cleanup(pid: str) -> None:
    """Once the unit is gone: remove the guard socket, the placeholders and
    what Claude Code's sandbox left in the project. Placeholders are mount
    points in the engine; removing them while it runs would unprotect those
    names, so this refuses unless the unit has stopped."""
    if "SERVICE_RESULT" in os.environ:  # ExecStopPost: engine processes are gone
        if os.environ["SERVICE_RESULT"] != "success":
            return  # a crash; Restart=on-failure brings the guard back, which cleans up
    elif units.unit_state(pid) not in ("inactive", "failed"):
        log(f"{units.unit_name(pid)} is still running; not removing placeholders")
        return
    clean_stopped(pid)


def clean_stopped(pid: str) -> None:
    base, _, _, guard = paths.engine_paths(pid)
    guard.unlink(missing_ok=True)
    (base / "engine").unlink(missing_ok=True)
    (base / "engine.pid").unlink(missing_ok=True)
    (base / "api.sock").unlink(missing_ok=True)
    clean_project(pid)


def clean_project(pid: str) -> None:
    """Remove the engine's placeholders that nothing mounts any more, and the
    leftovers in its folders."""
    base = paths.engine_paths(pid)[0]
    with placeholders.locked():
        placeholders.tidy(plan_folders(read_json(base / "plan.json")),
                          base / "placeholders.json", running=False)


def cmd_clean() -> None:
    """The timer: clean up after each stopped engine again, for placeholders
    still mounted when it stopped and leftovers of agent commands since. The
    guard socket is left to ExecStopPost: a unit starting right now may have
    just bound it."""
    engines = paths.state_dir() / "engines"
    for base in sorted(engines.iterdir()) if engines.is_dir() else ():
        if units.unit_state(base.name) in ("inactive", "failed"):
            clean_project(base.name)


def plan_folders(plan: dict) -> list[Path]:
    """The project and the folders sessions added, those an engine may take."""
    folders = [Path(f) for f in (plan.get("project"), *plan.get("extra", [])) if f]
    return [f for f in folders if not eligible(f)]


def engine_folders(project: Path) -> tuple[Path, list[Path]] | None:
    """(state dir, folders) of the project's engine, or None if it has no plan."""
    base = paths.engine_paths(paths.project_id(project))[0]
    plan = read_json(base / "plan.json")
    if plan.get("project") != str(project):
        return None
    return base, plan_folders(plan)


def cmd_hold(project: Path) -> None:
    """PreToolUse hook for shell commands: create the engine's placeholders
    before the agent's sandbox wraps the command. The sandbox then finds them,
    binds them and leaves them; had it made its own, it would remove them after
    the command, and the engine, if the command started it, would restart."""
    if found := engine_folders(project.resolve()):
        base, folders = found
        with placeholders.locked():
            placeholders.hold(folders, base / "placeholders.json")


def cmd_release(project: Path) -> None:
    """PostToolUse hook for shell commands: remove the placeholders again unless
    the engine runs, and whatever the command's sandbox left behind. Those a
    running command still mounts stay, and all do within MIN_AGE of the last
    hold, for the guard or the timer to remove: another command may be starting."""
    if found := engine_folders(project.resolve()):
        base, folders = found
        with placeholders.locked():
            running = read_text(base / "engine") == "running"
            placeholders.tidy(folders, base / "placeholders.json", running)


def cmd_down(project: Path) -> None:
    pid = paths.project_id(project.resolve())
    units.systemctl("stop", units.unit_name(pid))
    cmd_cleanup(pid)  # in case the unit had already failed and ExecStopPost didn't run


def cmd_rm(project: Path) -> None:
    cmd_down(project)
    base, _, _, guard = paths.engine_paths(paths.project_id(project.resolve()))
    if base.exists():
        # storage holds files owned by subuids; only root of the namespace can remove them
        subprocess.run(["unshare", "--user", "--map-root-user", "--map-auto", "--",
                        "rm", "-rf", str(base)], check=True)
    guard.unlink(missing_ok=True)


def cmd_status() -> None:
    for plan_file in sorted((paths.state_dir() / "engines").glob("*/plan.json")):
        pid = plan_file.parent.name
        state = units.systemctl("is-active", units.unit_name(pid), check=False).stdout.strip()
        engine = (read_text(plan_file.parent / "engine") or "idle") if state == "active" else "-"
        plan = read_json(plan_file)
        extra = "".join(f" +{d}" for d in plan.get("extra", []))
        print(f"{state:10} {engine:8} {pid}  {plan.get('project')}{extra}")
    bridge = units.systemctl("is-active", units.PORTS_UNIT, check=False).stdout.strip()
    forwards = read_json(paths.ports_status()) if bridge == "active" else {}
    print(f"port bridge {bridge or 'inactive'}, {len(forwards)} forwarded")
    for port, f in forwards.items():
        print(f"  127.0.0.1:{port} -> {f['address']}:{port} in {f.get('where', 'pid ' + str(f['pid']))}")
