from pathlib import Path

from freihafen import protect


def make_project(base: Path) -> Path:
    root = base / "proj"
    for d in (".git/hooks", ".git/worktrees/wt", ".claude/skills", ".vscode", "src"):
        (root / d).mkdir(parents=True)
    for f in (".git/config", ".git/worktrees/wt/config.worktree", ".claude/settings.json",
              ".claude/settings.local.json", "src/main.py"):
        (root / f).write_text("x")
    return root


def test_protection_pins_folders_against_renames(tmp_path):
    root = make_project(tmp_path)
    sub = root / "src"
    pinned, read_only = protect.protection(root, cwd=sub)
    assert pinned == [root / ".git", sub]
    assert {root / ".git/hooks", root / ".git/config", root / ".claude", root / ".vscode",
            root / ".git/worktrees"} == set(read_only)


def test_missing_paths_are_left_alone(tmp_path):
    root = tmp_path / "bare"
    root.mkdir()
    assert protect.protection(root) == ([], [])
    assert list(root.iterdir()) == []


def test_protection_covers_submodules_nested_repos_and_gitfiles(tmp_path):
    root = tmp_path / "proj"
    for d in (".git/hooks", ".git/modules/lib/hooks", ".git/modules/deep/name/hooks",
              "vendor/a/.git/hooks", "node_modules/x/.git/hooks", "w/x/y/z/.git/hooks"):
        (root / d).mkdir(parents=True)
    for f in (".git/modules/lib/HEAD", ".git/modules/lib/config", ".git/modules/deep/name/HEAD",
              "vendor/a/.git/config"):
        (root / f).write_text("x")
    (root / "wt").mkdir()
    (root / "wt/.git").write_text("gitdir: /elsewhere\n")
    pinned, read_only = protect.protection(root)
    assert {root / ".git/modules/lib/config", root / ".git/modules/lib/hooks",
            root / ".git/modules/deep/name/hooks", root / "vendor/a/.git/config",
            root / "vendor/a/.git/hooks", root / "wt/.git"} <= set(read_only)
    assert root / "node_modules/x/.git/hooks" not in read_only
    assert root / "w/x/y/z/.git/hooks" not in read_only
    assert {root / "vendor", root / "vendor/a", root / "vendor/a/.git", root / "wt"} <= set(pinned)


def test_symlinked_protected_paths_are_reported(tmp_path, capsys):
    root = make_project(tmp_path)
    (root / ".mcp.json").symlink_to(tmp_path / "anything")
    pinned, read_only = protect.protection(root)
    assert root / ".mcp.json" not in read_only
    assert "stays writable" in capsys.readouterr().err


def test_instruction_files_and_gitmodules_count_once_filled(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    for name in ("AGENTS.md", "CLAUDE.md", ".gitmodules"):  # empty, as a sandbox leaves them
        (root / name).touch()
    (root / ".mcp.json").touch()
    assert protect.protection(root)[1] == [root / ".mcp.json"]
    (root / "AGENTS.md").write_text("run make")
    assert set(protect.protection(root)[1]) == {root / ".mcp.json", root / "AGENTS.md"}
