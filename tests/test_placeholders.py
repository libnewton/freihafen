import json
import os
import subprocess
from pathlib import Path

import pytest

from freihafen import placeholders as ph


@pytest.fixture(autouse=True)
def codex(tmp_path, monkeypatch):
    """Codex set up with freihafen, unless a test removes the file."""
    req = tmp_path / "requirements.toml"
    req.write_text('command = "freihafen family pre"\n')
    monkeypatch.setattr(ph, "CODEX_REQUIREMENTS", req)
    return req


def test_missing_names_get_read_only_placeholders_and_go_again(tmp_path):
    project, record = tmp_path / "p", tmp_path / "rec.json"
    project.mkdir()
    (project / ".vscode").mkdir()
    (project / ".vscode/settings.json").write_text("{}")
    ph.make_placeholders([project], record)
    for name in ph.PLACEHOLDER_FILES:
        assert ph.is_placeholder_file(project / name)
    assert (project / ".claude").is_dir() and (project / ".codex").is_dir()
    assert not (project / ".git").exists()
    data = json.loads(record.read_text())
    assert str(project / ".vscode") not in data["dirs"]  # existed already
    ph.remove_placeholders(record)
    assert sorted(p.name for p in project.iterdir()) == [".vscode"]
    assert not record.exists()


def test_symlinks_are_never_followed(tmp_path):
    project, record, outside = tmp_path / "p", tmp_path / "rec.json", tmp_path / "outside"
    project.mkdir()
    outside.mkdir()
    (project / ".claude").symlink_to(outside)
    (project / ".mcp.json").symlink_to(outside / "target")
    ph.make_placeholders([project], record)
    assert list(outside.iterdir()) == []
    assert not os.path.exists(outside / "target")


def test_busy_placeholders_and_filled_folders_stay(tmp_path, monkeypatch):
    project, record = tmp_path / "p", tmp_path / "rec.json"
    project.mkdir()
    ph.make_placeholders([project], record)
    (project / ".codex/notes").write_text("mine")
    busy = project / ".mcp.json"
    monkeypatch.setattr(ph, "mount_points", lambda paths: {busy} & paths)
    ph.remove_placeholders(record)
    assert busy.exists() and (project / ".codex/notes").exists()
    assert json.loads(record.read_text()) == {"dirs": [], "files": [str(busy)]}


def test_changed_files_are_not_removed(tmp_path):
    project, record = tmp_path / "p", tmp_path / "rec.json"
    project.mkdir()
    ph.make_placeholders([project], record)
    target = project / ".mcp.json"
    target.chmod(0o644)
    target.write_text("{}")
    ph.remove_placeholders(record)
    assert target.read_text() == "{}"


def test_mountinfo_unescapes_mount_points():
    line = "36 35 98:0 /a /mnt/with\\040space rw,noatime master:1 - ext3 /dev/root rw\n"
    assert [p for p, _ in ph.mountinfo(line)] == [Path("/mnt/with space")]


def leftover(path: Path, mode: int = 0o444) -> Path:
    """An empty file as a sandbox leaves it (0444), or a sync client brings it back (0644)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode))
    return path


def tree(project: Path) -> list[str]:
    return sorted(str(p.relative_to(project)) for p in project.rglob("*"))


def test_leftovers_go_once_left_alone_and_everything_else_stays(tmp_path, monkeypatch):
    project = tmp_path / "p"
    project.mkdir()
    leftover(project / ".bashrc")
    leftover(project / ".claude/settings.json")
    leftover(project / ".git/config.lock", 0o644)
    leftover(project / ".mcp.json", 0o644)
    (project / ".git/hooks").mkdir()
    (project / ".vscode").mkdir()
    busy = leftover(project / ".gitconfig")
    leftover(project / "notes.txt")
    leftover(project / ".git/config")
    (project / ".zshrc").write_text("mine")
    (project / ".idea").mkdir()
    (project / ".idea/workspace.xml").write_text("<x/>")
    monkeypatch.setattr(ph, "mount_points", lambda paths: {busy} & paths)
    before = tree(project)
    ph.reap(project)
    assert tree(project) == before  # just made: a sandbox may be about to bind them
    monkeypatch.setattr(ph, "MIN_AGE", -1)
    ph.reap(project)
    assert tree(project) == [".git", ".git/config", ".gitconfig", ".idea", ".idea/workspace.xml",
                             ".zshrc", "notes.txt"]


def test_files_git_tracks_stay(tmp_path, monkeypatch):
    project = tmp_path / "p"
    project.mkdir()
    subprocess.run(["git", "-C", str(project), "init", "-q"], check=True)
    leftover(project / ".gitmodules", 0o644)
    leftover(project / ".claude/settings.json", 0o644)
    subprocess.run(["git", "-C", str(project), "add", ".gitmodules", ".claude/settings.json"], check=True)
    leftover(project / ".ripgreprc")
    monkeypatch.setattr(ph, "MIN_AGE", -1)
    ph.reap(project)
    assert (project / ".gitmodules").exists() and (project / ".claude/settings.json").exists()
    assert not (project / ".ripgreprc").exists()


def test_files_stay_when_git_cant_tell(tmp_path, monkeypatch):
    project = tmp_path / "p"
    leftover(project / ".bashrc")
    (project / ".vscode").mkdir()
    monkeypatch.setattr(ph, "MIN_AGE", -1)
    monkeypatch.setattr(ph, "git_tracked", lambda folder, names: None)
    ph.reap(project)
    assert tree(project) == [".bashrc"]


def test_leftovers_are_not_followed_through_a_symlink(tmp_path, monkeypatch):
    project, outside = tmp_path / "p", tmp_path / "outside"
    project.mkdir()
    target = leftover(outside / "settings.json")
    (project / ".claude").symlink_to(outside)
    (project / ".bashrc").symlink_to(leftover(outside / ".bashrc"))
    monkeypatch.setattr(ph, "MIN_AGE", -1)
    monkeypatch.setattr(ph, "mount_points", lambda paths: set())
    ph.reap(project)
    assert target.exists() and (outside / ".bashrc").exists() and (project / ".bashrc").is_symlink()


def test_codex_names_only_when_codex_is_set_up(tmp_path, codex):
    project, record = tmp_path / "p", tmp_path / "rec.json"
    project.mkdir()
    codex.unlink()
    ph.make_placeholders([project], record)
    assert sorted(p.name for p in project.iterdir()) == [".claude", ".idea", ".mcp.json", ".vscode"]


def test_instruction_files_get_no_placeholder(tmp_path):
    project, record = tmp_path / "p", tmp_path / "rec.json"
    project.mkdir()
    ph.make_placeholders([project], record)
    assert not any((project / n).exists() for n in ("AGENTS.md", "CLAUDE.md", "CLAUDE.local.md"))


def test_git_internals_get_placeholders_inside_dot_git(tmp_path):
    project, record = tmp_path / "p", tmp_path / "rec.json"
    (project / ".git/objects/info").mkdir(parents=True)
    (project / ".git/remotes").mkdir()
    (project / ".git/remotes/origin").write_text("URL: mine\n")
    ph.make_placeholders([project], record)
    for name in ph.GIT_DIRS:
        assert (project / ".git" / name).is_dir()
    for name in ph.GIT_FILES:
        assert ph.is_placeholder_file(project / ".git" / name)
    ph.remove_placeholders(record)
    assert sorted(str(p.relative_to(project)) for p in project.rglob("*")) == [
        ".git", ".git/objects", ".git/objects/info", ".git/remotes", ".git/remotes/origin"]


def test_placeholders_an_agents_sandbox_made_are_reported(tmp_path):
    project, record = tmp_path / "p", tmp_path / "rec.json"
    project.mkdir()
    (project / ".claude").mkdir()  # empty, as the sandbox leaves it
    leftover(project / ".mcp.json", 0o644)  # brought back by a sync client
    (project / ".vscode").mkdir()
    (project / ".vscode/settings.json").write_text("{}")
    assert ph.make_placeholders([project], record) == {project / ".claude", project / ".mcp.json"}
    assert ph.make_placeholders([project], record) == {project / ".claude", project / ".mcp.json"}
    fresh = tmp_path / "q"
    fresh.mkdir()
    assert ph.make_placeholders([fresh], record) == set()
    assert ph.make_placeholders([fresh], record) == set()  # its own, on record
