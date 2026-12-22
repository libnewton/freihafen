import asyncio
import json
import os
import tempfile
from pathlib import Path

from freihafen import paths, router


def setup(tmp_path, monkeypatch, projects):
    monkeypatch.setenv("HOME", str(tmp_path))
    paths.sock_dir().mkdir(parents=True)
    guards = {}
    for p in projects:
        p.mkdir(parents=True, exist_ok=True)
        pid = paths.project_id(p)
        base = paths.engine_paths(pid)[0]
        base.mkdir(parents=True)
        (base / "plan.json").write_text(json.dumps({"project": str(p)}))
        guard = paths.engine_paths(pid)[3]
        guard.touch()
        guards[p] = guard
    paths.router_sock().touch()
    return guards


def test_routes_to_the_innermost_writable_project_holding_the_cwd(tmp_path, monkeypatch):
    outer, inner = tmp_path / "w/outer", tmp_path / "w/outer/inner"
    guards = setup(tmp_path, monkeypatch, [outer, inner])
    monkeypatch.setattr(router, "may_use", lambda pid, project, ident: True)
    monkeypatch.setattr(router.os, "readlink", lambda p: str(inner / "src"))
    assert router.route_target(1) == guards[inner]
    monkeypatch.setattr(router.os, "readlink", lambda p: str(tmp_path))
    assert router.route_target(1) is None  # two candidates, cwd in neither


def test_the_only_writable_project_wins_and_others_are_refused(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    guards = setup(tmp_path, monkeypatch, [a, b])
    monkeypatch.setattr(router, "may_use", lambda pid, project, ident: project == a)
    monkeypatch.setattr(router.os, "readlink", lambda p: "/")
    assert router.route_target(1) == guards[a]
    monkeypatch.setattr(router, "may_use", lambda pid, project, ident: False)
    assert router.route_target(os.getpid()) is None


def test_router_socket_is_not_a_guard(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch, [tmp_path / "a"])
    assert paths.router_sock() not in router.running_guards()


def test_router_names_the_caller_to_the_guard(monkeypatch):
    async def scenario(guard: Path) -> bytes:
        received = asyncio.get_running_loop().create_future()

        async def fake_guard(reader, writer):
            received.set_result(await reader.readline() + await reader.readexactly(4))
            writer.close()

        server = await asyncio.start_unix_server(fake_guard, path=str(guard))
        monkeypatch.setattr(router, "route_target", lambda pid: guard)
        task = asyncio.create_task(router.serve_router(idle_seconds=60))
        while not paths.router_sock().exists():
            await asyncio.sleep(0.01)
        _, writer = await asyncio.open_unix_connection(str(paths.router_sock()))
        writer.write(b"ping")
        try:
            return await asyncio.wait_for(received, 5)
        finally:
            writer.close()
            task.cancel()
            server.close()

    with tempfile.TemporaryDirectory(prefix="r") as tmp:  # short: socket paths max 107 bytes
        monkeypatch.setenv("HOME", tmp)
        got = asyncio.run(scenario(Path(tmp) / "guard.sock"))
    assert got == b"caller %d\nping" % os.getpid()
