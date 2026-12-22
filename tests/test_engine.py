import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from freihafen import engine, paths, placeholders, units
from freihafen import guard as guard_mod
from freihafen.common import may_use

# Stands in for socket-activated Podman: answers every request on the
# inherited listener, with argv[2] as the container list.
FAKE_PODMAN = r"""
import socket, sys
listener = socket.socket(fileno=int(sys.argv[1]))
while True:
    conn, _ = listener.accept()
    request = conn.recv(65536)
    body = sys.argv[2].encode() if b"containers/json" in request else b"pong"
    conn.sendall(b"HTTP/1.0 200 OK\r\n\r\n" + body)
    conn.close()
"""


@pytest.fixture
def home(monkeypatch):
    # short: Unix socket paths are limited to 107 bytes
    with tempfile.TemporaryDirectory(prefix="e") as tmp:
        tmp = Path(tmp).resolve()
        monkeypatch.setenv("HOME", str(tmp))
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp / "rt"))
        yield tmp


@pytest.fixture(autouse=True)
def no_codex(monkeypatch, tmp_path):
    monkeypatch.setattr(placeholders, "CODEX_REQUIREMENTS", tmp_path / "missing")


@pytest.fixture
def project(home):
    root = home / "proj"
    root.mkdir()
    return root


def test_eligible_refuses_home_root_own_state_and_files(home, project):
    assert guard_mod.eligible(project) is None
    assert "home" in guard_mod.eligible(home)
    assert guard_mod.eligible(Path("/"))
    assert guard_mod.eligible(home / "missing")
    assert guard_mod.eligible(Path("relative"))
    (project / "state").mkdir()
    assert guard_mod.eligible(project) is None


def test_may_use_needs_the_same_folder_writable_in_the_callers_view(project, tmp_path):
    st = project.stat()
    assert may_use(os.getpid(), project, (st.st_dev, st.st_ino))
    assert not may_use(os.getpid(), project, (st.st_dev, st.st_ino + 1))
    assert not may_use(2**22 + 12345, project, (st.st_dev, st.st_ino))



def write_plan(project: Path, extra=()) -> Path:
    base = paths.engine_paths(paths.project_id(project))[0]
    base.mkdir(parents=True, exist_ok=True)
    (base / "plan.json").write_text(json.dumps({"project": str(project), "extra": list(extra)}))
    return base


@pytest.fixture
def guard(monkeypatch, home, project):
    """serve_guard on a background loop, Podman faked, no cgroup."""
    containers = {"list": "[]"}
    started = []
    monkeypatch.setattr(guard_mod, "IDLE_SECONDS", 0.2)

    def fake_command(mount_args, listen_fd, conf, rt):
        started.append(mount_args)
        return [sys.executable, "-c", FAKE_PODMAN, str(listen_fd), containers["list"]]

    monkeypatch.setattr(guard_mod, "engine_command", fake_command)
    base = write_plan(project)
    base_, conf, rt, sock = paths.engine_paths(paths.project_id(project))
    eng = guard_mod.Engine(json.loads((base / "plan.json").read_text()), base, conf, rt, None)
    original = eng.stop_when_idle
    eng.stop_when_idle = lambda: original(interval=0.05)
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    task = asyncio.run_coroutine_threadsafe(guard_mod.serve_guard(eng, sock), loop)
    assert wait_until(sock.exists)
    yield eng, sock, containers, started
    task.cancel()
    time.sleep(0.3)
    loop.call_soon_threadsafe(loop.stop)


def ping(sock: Path, first_line: bytes | None = None) -> bytes:
    """A Docker request as the router passes it on: this process as the caller."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(10)
        s.connect(str(sock))
        try:
            s.sendall((b"caller %d\n" % os.getpid() if first_line is None else first_line)
                      + b"GET /_ping HTTP/1.0\r\n\r\n")
            return s.makefile("rb").read()
        except (BrokenPipeError, ConnectionResetError):  # refused, maybe before the request was sent
            return b""


def wait_until(cond, seconds: float = 5) -> bool:
    deadline = time.monotonic() + seconds
    while not cond():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


def test_engine_starts_lazily_with_placeholders_and_stops_idle(guard, project):
    eng, sock, _, started = guard
    assert eng.proc is None and not (project / ".mcp.json").exists()
    assert ping(sock).endswith(b"pong")
    assert eng.proc is not None
    assert (project / ".mcp.json").stat().st_mode & 0o777 == 0o444  # while it runs
    assert (project / ".claude").is_dir() and (project / ".vscode").is_dir()
    assert not (project / ".git").exists()  # git init must keep working in a container
    assert any(str(project / ".mcp.json") in a for a in started[0])  # bound read-only
    # placeholders go once the engine has stopped
    assert wait_until(lambda: eng.proc is None and not any(project.iterdir()))
    assert ping(sock).endswith(b"pong")  # starts again


def test_an_idle_stop_leaves_placeholders_a_command_is_about_to_bind(guard, project, monkeypatch):
    monkeypatch.setattr(placeholders, "MIN_AGE", 1)
    eng, sock, _, _ = guard
    ping(sock)
    engine.cmd_hold(project)  # the hook ran; the command's sandbox isn't up yet
    assert wait_until(lambda: eng.proc is None)
    time.sleep(0.2)
    assert (project / ".mcp.json").exists()  # else the sandbox would make, and later remove, its own
    assert wait_until(lambda: not any(project.iterdir()))


def test_a_protected_path_replaced_on_the_host_restarts_the_engine(guard, project):
    eng, sock, containers, started = guard
    containers["list"] = '[{"Id": "x"}]'  # a container keeps it from stopping idle
    ping(sock)
    first = eng.proc
    (project / ".mcp.json").unlink()  # detaches its read-only mount in the engine
    (project / ".mcp.json").write_text("{}")
    assert wait_until(lambda: eng.proc is not first)
    ping(sock)
    assert len(started) == 2 and eng.intact()


def test_running_containers_keep_the_engine(guard):
    eng, sock, containers, _ = guard
    containers["list"] = '[{"Id": "x"}]'
    ping(sock)
    time.sleep(0.6)
    assert eng.proc is not None


def test_a_caller_that_cant_write_the_project_is_refused(guard, monkeypatch):
    eng, sock, _, _ = guard
    monkeypatch.setattr(guard_mod, "may_use", lambda pid, project, ident: False)
    assert ping(sock) == b""
    assert eng.proc is None


def test_only_the_router_may_connect(guard, monkeypatch):
    eng, sock, _, _ = guard
    assert ping(sock, b"") == b""  # no caller named
    assert ping(sock, b"caller me\n") == b""
    monkeypatch.setattr(guard_mod, "same_mount_namespace", lambda pid: False)  # from a sandbox
    assert ping(sock) == b""
    assert eng.proc is None


def test_a_caller_outside_every_sandbox_adds_no_folders(guard, monkeypatch):
    eng, sock, _, _ = guard
    monkeypatch.setattr(guard_mod, "sandbox_folders", lambda pid, project: pytest.fail("read"))
    assert ping(sock).endswith(b"pong")  # this test runs unsandboxed
    assert eng.added == set()


def test_folders_the_callers_sandbox_writes_join_on_the_next_start(guard, project, home, monkeypatch):
    eng, sock, containers, started = guard
    data = home / "data"
    data.mkdir()
    sandbox = {data}
    monkeypatch.setattr(guard_mod, "sandbox_folders", lambda pid, project: set(sandbox))
    monkeypatch.setattr(guard_mod, "sandboxed", lambda pid: True)
    notified = []
    real_popen = guard_mod.subprocess.Popen

    def popen(argv, **kw):
        if argv[0] != "notify-send":
            return real_popen(argv, **kw)
        notified.append(argv)
        raise FileNotFoundError("notify-send")  # missing on this desktop: Docker goes on

    monkeypatch.setattr(guard_mod.subprocess, "Popen", popen)
    containers["list"] = '[{"Id": "x"}]'
    ping(sock)
    assert any(str(data) in a for a in started[-1])
    assert json.loads((eng.base / "plan.json").read_text())["extra"] == [str(data)]
    assert notified == []  # it joined at this start
    other = home / "other"
    other.mkdir()
    sandbox.add(other)
    assert ping(sock).endswith(b"pong")
    assert not any(str(other) in a for a in started[-1])  # running: next start
    assert notified and str(other) in notified[-1][2]


def test_stop_gives_up_on_an_engine_that_wont_go(home, project, monkeypatch, capsys):
    monkeypatch.setattr(guard_mod, "STOP_SECONDS", 0.2)
    base = write_plan(project)
    _, conf, rt, _ = paths.engine_paths(paths.project_id(project))
    eng = guard_mod.Engine(json.loads((base / "plan.json").read_text()), base, conf, rt, None)
    stubborn = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(flush=True); time.sleep(30)"
    proc = eng.proc = subprocess.Popen([sys.executable, "-c", stubborn], stdout=subprocess.PIPE)
    try:
        proc.stdout.readline()  # SIGTERM ignored from here on
        began = time.monotonic()
        asyncio.run(eng.stop())
        assert time.monotonic() - began < 5 and eng.proc is None
        assert "still alive" in capsys.readouterr().err
    finally:
        proc.kill()
        proc.wait()


def test_sandbox_folders_takes_writable_binds_in_home_only(project, home, tmp_path, monkeypatch):
    data, ro, inside, notes = home / "data", home / "ro", project / "sub", home / ".local/share/notes"
    for d in (data, ro, inside, notes):
        d.mkdir(parents=True)
    lines = [f"1 0 0:1 / {p} {opts} - x x {opts}" for p, opts in (
        ("/", "rw"), (home, "rw"), (data, "rw,nosuid"), (ro, "ro"), (inside, "rw"), (notes, "rw"),
        (project, "rw"), ("/tmp", "rw"), (home / "gone", "rw"))]
    proc = tmp_path / "proc"
    (proc / "42").mkdir(parents=True)
    (proc / "42" / "mountinfo").write_text("\n".join(lines) + "\n")
    monkeypatch.setattr(guard_mod, "may_use", lambda pid, folder, ident: True)
    assert guard_mod.sandbox_folders(42, project, proc) == {data}
    monkeypatch.setattr(guard_mod, "may_use", lambda pid, folder, ident: False)
    assert guard_mod.sandbox_folders(42, project, proc) == set()


def test_end_stops_the_guard_after_the_last_session(home, project, monkeypatch):
    base = write_plan(project)
    calls = []
    monkeypatch.setattr(units, "systemctl", lambda *a, check=True: calls.append(a) or
                        type("R", (), {"stdout": "inactive"})())
    (base / "sessions").mkdir()
    (base / "sessions" / "s1").write_text(json.dumps({"process": [os.getpid(), "0"]}))
    engine.cmd_end(project, {"session_id": "s1"})
    assert any("stop" in c for c in calls)


def test_clean_removes_leftovers_of_stopped_engines_only(home, monkeypatch):
    monkeypatch.setattr(placeholders, "MIN_AGE", -1)
    stopped, running = home / "stopped", home / "running"
    for project in (stopped, running):
        project.mkdir()
        write_plan(project)
        os.close(os.open(project / ".bashrc", os.O_CREAT | os.O_WRONLY, 0o444))
    active = units.unit_name(paths.project_id(running))
    monkeypatch.setattr(units, "systemctl", lambda *a, check=True: type(
        "R", (), {"stdout": "active" if active in a else "inactive"})())
    engine.cmd_clean()
    assert not (stopped / ".bashrc").exists()
    assert (running / ".bashrc").exists()  # its guard reaps it


def test_up_refuses_the_home_folder_without_failing(home, capsys, monkeypatch):
    monkeypatch.setattr(units, "systemctl", lambda *a, **k: pytest.fail("no unit for home"))
    engine.cmd_up(home, {})
    assert "home folder" in capsys.readouterr().err


def test_hold_makes_placeholders_release_removes_them_unless_the_engine_runs(home, project, monkeypatch):
    base = write_plan(project)
    engine.cmd_hold(project)
    assert placeholders.is_placeholder_file(project / ".mcp.json")
    (base / "engine").write_text("running\n")
    engine.cmd_release(project)
    assert (project / ".mcp.json").exists()
    (base / "engine").write_text("idle\n")
    engine.cmd_release(project)  # another command's sandbox may be starting
    assert (project / ".mcp.json").exists()
    monkeypatch.setattr(placeholders, "MIN_AGE", -1)
    busy = project / ".mcp.json"
    monkeypatch.setattr(placeholders, "mount_points", lambda paths: {busy} & paths)
    engine.cmd_release(project)  # a command in the background still mounts it
    assert sorted(p.name for p in project.iterdir()) == [".mcp.json"]
    monkeypatch.setattr(placeholders, "mount_points", lambda paths: set())
    engine.cmd_release(project)
    assert not any(project.iterdir())


def test_hold_without_a_plan_does_nothing(home, project):
    engine.cmd_hold(project)
    engine.cmd_release(project)
    assert not any(project.iterdir())


def test_the_engine_takes_over_held_placeholders_without_restarting(guard, project):
    eng, sock, containers, started = guard
    engine.cmd_hold(project)
    containers["list"] = '[{"Id": "x"}]'
    ping(sock)
    assert eng.foreign == set()
    engine.cmd_release(project)  # the command ends while the engine runs
    time.sleep(0.2)
    assert len(started) == 1 and eng.intact() and (project / ".mcp.json").exists()


def test_a_sandboxs_own_placeholder_restarts_the_engine_when_it_goes(guard, project, capsys):
    eng, sock, containers, started = guard
    os.close(os.open(project / ".mcp.json", os.O_CREAT | os.O_WRONLY, 0o444))
    containers["list"] = '[{"Id": "x"}]'
    ping(sock)
    assert eng.foreign == {project / ".mcp.json"}
    (project / ".mcp.json").unlink()  # the sandbox cleans up after its command
    assert wait_until(lambda: eng.proc is None)
    assert "engine hold" in capsys.readouterr().err


def test_clean_leaves_the_guard_socket(home, project, monkeypatch):
    write_plan(project)
    guard_sock = paths.engine_paths(paths.project_id(project))[3]
    guard_sock.touch()
    monkeypatch.setattr(units, "systemctl", lambda *a, check=True: type("R", (), {"stdout": "inactive"})())
    engine.cmd_clean()
    assert guard_sock.exists()  # a unit starting right now may have just bound it


def test_release_reaps_what_the_commands_sandbox_left(home, project, monkeypatch):
    monkeypatch.setattr(placeholders, "MIN_AGE", -1)
    base = write_plan(project)
    (base / "engine").write_text("running\n")
    os.close(os.open(project / ".bashrc", os.O_CREAT | os.O_WRONLY, 0o444))
    engine.cmd_release(project)
    assert not (project / ".bashrc").exists()


