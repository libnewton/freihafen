"""Config paths in a project that git, IDEs and Claude Code execute or obey.

The Docker engine binds them read-only over the project, and pins the folders
leading to them, so a container cannot rewrite or move them aside.
"""
from __future__ import annotations

import os
from pathlib import Path

from .common import log

INSTRUCTIONS = ("AGENTS.md", "AGENTS.override.md", "CLAUDE.md", "CLAUDE.local.md")
# .claude as a whole: Claude Code replaces settings.local.json on each save, and a
# file bound on its own would come loose.
PROTECTED = (".claude", ".mcp.json", ".gitmodules", ".vscode", ".idea", ".codex", ".agents",
             *INSTRUCTIONS)
# An empty one is most likely a sandbox's placeholder, which goes after the command
# and would make the engine restart.
WHEN_FILLED = frozenset((".gitmodules", *INSTRUCTIONS))
GIT_PROTECTED = ("config", "config.worktree", "hooks", "worktrees", "branches", "remotes",
                 "glab-cli", "NOTES_MERGE_WORKTREE", "objects/info/alternates")
REPO_SEARCH_DEPTH = 3
REPO_SEARCH_SKIP = frozenset({"node_modules"})


def _subdirs(path: Path) -> list[Path]:
    try:
        return sorted(Path(e.path) for e in os.scandir(path) if e.is_dir(follow_symlinks=False))
    except OSError:
        return []


def git_dirs(git: Path) -> list[Path]:
    """`git` and the git dirs of its submodules, under modules/<name> (a name may hold slashes)."""
    found = [git]

    def walk(folder: Path) -> None:
        for d in _subdirs(folder):
            if (d / "HEAD").is_file():
                found.extend(git_dirs(d))
            else:
                walk(d)

    walk(git / "modules")
    return found


def nested_repos(folder: Path, depth: int = REPO_SEARCH_DEPTH) -> list[Path]:
    """Folders below `folder` that hold a repository of their own."""
    found = []
    for d in _subdirs(folder):
        if d.name.startswith(".") or d.name in REPO_SEARCH_SKIP:
            continue
        if os.path.lexists(d / ".git"):
            found.append(d)
        if depth > 1:
            found += nested_repos(d, depth - 1)
    return found


def protected_paths(base: Path) -> list[Path]:
    """The protected paths of one folder, whether or not they exist."""
    found = [base / rel for rel in PROTECTED]
    git = base / ".git"
    if git.is_symlink() or git.is_file():
        found.append(git)  # a gitfile names the repository; rewritten, it points git elsewhere
    elif git.is_dir():
        for d in git_dirs(git):
            found += [d / rel for rel in GIT_PROTECTED]
    return found


def _plain(path: Path) -> bool:
    return os.path.lexists(path) and os.path.realpath(path) == str(path)


def _filled(path: Path) -> bool:
    return path.name not in WHEN_FILLED or path.stat().st_size > 0


def protection(folder: Path, cwd: Path | None = None) -> tuple[list[Path], list[Path]]:
    """What to mount over a project folder: (folders to pin, paths to make read-only).

    Covers the folder, the repositories nested in it, and each folder from it
    down to `cwd`, where Claude Code and git also read settings. Only what
    exists, never a symlink. Pinned folders are bound onto themselves: a mount
    point cannot be renamed or removed, so a session cannot move .git or
    .claude aside and put an unprotected copy in its place.
    """
    bases = [folder, *nested_repos(folder)]
    if cwd is not None and cwd.is_relative_to(folder):
        bases += [d for d in (cwd, *cwd.parents) if d.is_relative_to(folder)]
    candidates = list(dict.fromkeys(p for b in bases for p in protected_paths(b)))
    for link in filter(os.path.islink, candidates):
        log(f"{link} is a symlink and stays writable")
    read_only = [p for p in candidates if _plain(p) and _filled(p)]
    pinned = set(bases) | {a for p in read_only for a in p.parents}
    pinned = [p for p in pinned if p != folder and p.is_relative_to(folder) and p not in read_only and _plain(p)]
    return sorted(pinned, key=lambda p: (len(p.parts), p)), read_only
