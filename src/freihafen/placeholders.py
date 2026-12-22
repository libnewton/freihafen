"""Placeholders for protected names a project lacks, so that a container can't
create them. docs/design.md explains when they come and go.

A missing .git gets none, so `git init` keeps working in a container.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import stat
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

from . import paths
from .common import mountinfo, read_json, write_file
from .podman import open_nofollow

PLACEHOLDER_DIRS = (".claude", ".vscode", ".idea")
CODEX_DIRS = (".codex", ".agents")
PLACEHOLDER_FILES = (".mcp.json",)
GIT_DIRS = ("hooks", "branches", "remotes", "worktrees", "glab-cli", "NOTES_MERGE_WORKTREE")
GIT_FILES = ("config", "config.worktree", "objects/info/alternates")
CODEX_REQUIREMENTS = Path("/etc/codex/requirements.toml")
# What Claude Code's sandbox binds /dev/null over in a project when it is missing.
SANDBOX_FILES = (
    ".bashrc", ".bash_profile", ".zshrc", ".zprofile", ".profile", ".gitconfig",
    ".gitmodules", ".ripgreprc", ".mcp.json", ".vscode", ".idea", ".git/config.lock",
    ".git/hooks",
    *(f".claude/{name}" for name in (
        "settings.json", "settings.local.json", "launch.json", "scheduled_tasks.json",
        "loop.md", "agents", "commands", "hooks", "output-styles", "routines", "skills",
        "workflows")),
)
# What reap may remove. Never .git/config, which may be the user's own.
REAPED = tuple(dict.fromkeys((
    *SANDBOX_FILES, *PLACEHOLDER_DIRS, *CODEX_DIRS, *PLACEHOLDER_FILES,
    *(f".git/{n}" for n in GIT_DIRS), *(f".git/{n}" for n in GIT_FILES if n != "config"))))
# Seconds before anything is removed: a sandbox may be about to bind it, which
# mount_points can't see yet.
MIN_AGE = 10


def codex_set_up() -> bool:
    try:
        return "freihafen" in CODEX_REQUIREMENTS.read_text()
    except OSError:
        return False


def wanted(folder: Path) -> tuple[list[Path], list[Path]]:
    """(folders, files) that get a placeholder in `folder` when missing."""
    dirs = [folder / n for n in (*PLACEHOLDER_DIRS, *(CODEX_DIRS if codex_set_up() else ()))]
    files = [folder / n for n in PLACEHOLDER_FILES]
    git = folder / ".git"
    if git.is_dir() and not git.is_symlink():
        dirs += [git / n for n in GIT_DIRS]
        files += [git / n for n in GIT_FILES]
    return dirs, files


@contextlib.contextmanager
def locked() -> Iterator[None]:
    """Held from creating placeholders until the engine has opened them, and
    while removing any, so no engine starts on a name removed beneath it."""
    lock = paths.state_dir() / "placeholders.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def write_record(record: Path, dirs, files) -> None:
    if dirs or files:
        write_file(record, json.dumps({"dirs": sorted(map(str, dirs)),
                                       "files": sorted(map(str, files))}) + "\n")
    else:
        record.unlink(missing_ok=True)


def _mkdir(path: Path, dirs: set[str]) -> bool:
    """Create path and its missing parents, recording each. False, creating
    nothing, if the part that exists isn't a plain directory reached without
    a symlink."""
    missing = []
    while not os.path.lexists(path):
        missing.append(path)
        path = path.parent
    if os.path.realpath(path) != str(path) or not path.is_dir():
        return False
    for d in reversed(missing):
        os.mkdir(d, 0o755)
        dirs.add(str(d))
    return True


def make_placeholders(folders: list[Path], record: Path) -> set[Path]:
    """Create the missing protected names in each folder and record them for
    `remove_placeholders`. Nothing is created through a symlink. Returns the
    names that already hold a placeholder not on record: an agent's sandbox
    made it and will remove it, which makes the engine restart."""
    old = read_json(record)
    dirs, files = set(old.get("dirs", [])), set(old.get("files", []))
    foreign = set()
    try:
        for folder in folders:
            want_dirs, want_files = wanted(folder)
            for path in want_dirs:
                _mkdir(path, dirs)
                if str(path) not in dirs and is_empty_dir(path):
                    foreign.add(path)
            for path in want_files:
                if not _mkdir(path.parent, dirs):
                    continue
                try:
                    # O_EXCL also refuses a symlink planted here
                    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o444))
                    files.add(str(path))
                except FileExistsError:
                    if str(path) not in files and is_placeholder_file(path):
                        foreign.add(path)
    finally:
        write_record(record, dirs, files)
    return foreign


def hold(folders: list[Path], record: Path) -> None:
    """Make the placeholders for a command whose sandbox is about to start."""
    make_placeholders(folders, record)
    record.with_name("hold").touch()


def held(record: Path) -> bool:
    try:
        return time.time() - record.with_name("hold").stat().st_mtime < MIN_AGE
    except FileNotFoundError:
        return False


def tidy(folders: list[Path], record: Path, running: bool) -> None:
    """Remove the leftovers in an engine's folders and, unless it runs, its
    placeholders that nothing mounts any more. Right after a `hold` all stay:
    the sandbox would miss them, make its own and take those away with it."""
    if held(record):
        return
    if not running:
        remove_placeholders(record)
    for folder in folders:
        reap(folder)


def is_empty_dir(path: Path) -> bool:
    try:
        return not path.is_symlink() and path.is_dir() and not any(path.iterdir())
    except OSError:
        return False


def is_placeholder_file(path: Path | str) -> bool:
    """An empty regular file, as make_placeholders and the agents' sandboxes
    create. Not by its mode: a sync client brings them back writable."""
    try:
        st = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size == 0


def mount_points(paths: set[Path], proc: Path = Path("/proc")) -> set[Path]:
    """Those of `paths` that are a mount point in any mount namespace we can see.
    Sandboxes and the engine bind host paths at the same place."""
    found, seen = set(), set()
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            ns = os.stat(entry / "ns/mnt").st_ino
            if ns in seen:
                continue
            text = (entry / "mountinfo").read_text()
        except OSError:
            continue  # gone, or another user's
        seen.add(ns)
        found.update(point for point, _ in mountinfo(text) if point in paths)
    return found


def remove_placeholders(record: Path) -> None:
    """Remove what make_placeholders recorded. Anything still a mount point
    somewhere stays: unlinking it would detach that mount in the other
    namespace too. It's kept on record for the next attempt. Folders are
    removed deepest first and only while empty."""
    old = read_json(record)
    if not old:
        return
    dirs = {Path(d) for d in old.get("dirs", [])}
    files = {Path(f) for f in old.get("files", []) if is_placeholder_file(Path(f))}
    busy = mount_points(files | dirs)
    for f in files - busy:
        f.unlink(missing_ok=True)
    for d in sorted(dirs - busy, key=lambda p: len(p.parts), reverse=True):
        with contextlib.suppress(OSError):  # gone, or no longer empty: keep it
            os.rmdir(d)
    write_record(record, dirs & busy, files & busy)


def leftover_kind(leaf: str, dir_fd: int, cutoff: float) -> str | None:
    """"file" or "dir" if leaf could be a leftover: an empty file or a folder
    (rmdir tells whether it is empty), unchanged since cutoff."""
    try:
        st = os.stat(leaf, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return None
    if st.st_ctime > cutoff:
        return None
    if stat.S_ISREG(st.st_mode) and st.st_size == 0:
        return "file"
    return "dir" if stat.S_ISDIR(st.st_mode) else None


def git_tracked(folder: Path, names: list[str]) -> set[str] | None:
    """Which of names git tracks in folder; None if git can't tell. The
    repository can't make this run code: fsmonitor is off."""
    if not names:
        return set()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        result = subprocess.run(
            ["git", "-C", str(folder), "-c", "core.fsmonitor=false", "ls-files", "-z", "--", *names],
            capture_output=True, env=env, stdin=subprocess.DEVNULL, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode == 0:
        return set(result.stdout.decode(errors="replace").split("\0")) - {""}
    return set() if b"not a git repository" in result.stderr else None


def reap(folder: Path) -> None:
    """Remove the leftovers in a folder: each name in REAPED that holds an empty
    file or folder, unchanged for MIN_AGE seconds, that no namespace mounts and
    git doesn't track. Names are looked up through folder fds opened without
    following a symlink anywhere, so nothing outside the folder is touched."""
    cutoff = time.time() - MIN_AGE
    dirs: dict[str, int] = {}
    try:
        for parent in dict.fromkeys(name.rpartition("/")[0] for name in REAPED):
            with contextlib.suppress(OSError, ValueError):  # missing, or not a plain folder
                dirs[parent] = open_nofollow(folder / parent)
        found = {}
        for name in REAPED:
            parent, _, leaf = name.rpartition("/")
            if parent in dirs and (kind := leftover_kind(leaf, dirs[parent], cutoff)):
                found[name] = (kind, leaf, dirs[parent])
        if not found:
            return
        files = [n for n, (kind, _, _) in found.items() if kind == "file" and not n.startswith(".git/")]
        tracked = git_tracked(folder, files)
        keep = set(files) if tracked is None else tracked
        busy = {str(p.relative_to(folder)) for p in mount_points({folder / n for n in found})}
        # deepest first, so a folder is empty once the leftovers in it are gone
        for name in sorted(found.keys() - keep - busy, key=lambda n: n.count("/"), reverse=True):
            kind, leaf, fd = found[name]
            with contextlib.suppress(OSError):  # gone, or a folder that isn't empty
                if kind == "file":
                    os.unlink(leaf, dir_fd=fd)
                else:
                    os.rmdir(leaf, dir_fd=fd)
    finally:
        for fd in dirs.values():
            os.close(fd)
