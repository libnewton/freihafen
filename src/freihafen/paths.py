"""Where freihafen keeps its state. Computed per call so tests can move HOME."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path


def home() -> Path:
    return Path(os.environ.get("HOME") or Path.home())


def state_dir() -> Path:
    """Plans, engine configs and storage; never writable from a sandbox."""
    return home() / ".local/state/freihafen"


def sock_dir() -> Path:
    """The router's socket; Claude's and Codex's sandboxes may read this folder."""
    return state_dir() / "sock"


def router_sock() -> Path:
    return sock_dir() / "router.sock"


def ports_status() -> Path:
    return state_dir() / "ports.json"


def ports_conf() -> Path:
    """Host ports a sandbox may claim; no sandbox can read or write it."""
    return home() / ".config/freihafen/ports"


def unit_dir() -> Path:
    return home() / ".config/systemd/user"


def project_id(project: Path) -> str:
    return hashlib.sha256(str(project).encode()).hexdigest()[:12]


def engine_paths(pid: str) -> tuple[Path, Path, Path, Path]:
    """(state dir, config dir mounted read-only, runtime dir mounted read-write, guard socket).
    plan.json, the guard's and Podman's API socket sit in the state dir itself,
    outside both mounts and every sandbox, so only the router and your own
    processes reach them."""
    base = state_dir() / "engines" / pid
    return base, base / "conf", base / "rt", base / "guard.sock"
