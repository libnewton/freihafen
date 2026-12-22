"""The one Docker socket for every agent: it hands each client to the guard
of the project its sandbox can write.

Guard sockets sit in each engine's state dir, where no sandbox reaches. The
router names the client in a first line, `caller <pid>`, so the guard can
check it again and learn the folders its sandbox added.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

from . import paths
from .common import IDLE_SECONDS, is_within, log, may_use, peer_pid, read_json, splice


def running_guards() -> list[Path]:
    return sorted((paths.state_dir() / "engines").glob("*/guard.sock"))


def route_target(pid: int) -> Path | None:
    """The guard socket for a client: of the running engines whose project its
    sandbox can write, the innermost one holding its working directory, or
    else the only one. A shell outside any sandbox can write every project, so
    it needs to be inside one."""
    usable = []
    for guard in running_guards():
        project = Path(read_json(guard.parent / "plan.json").get("project", "/"))
        try:
            st = project.stat()
        except OSError:
            continue
        if project != Path("/") and may_use(pid, project, (st.st_dev, st.st_ino)):
            usable.append((project, guard))
    try:
        cwd = Path(os.readlink(f"/proc/{pid}/cwd"))
    except OSError:
        cwd = None
    inside = [u for u in usable if cwd and is_within(cwd, [u[0]])]
    if inside:
        return max(inside, key=lambda u: len(u[0].parts))[1]
    return usable[0][1] if len(usable) == 1 else None


async def serve_router(idle_seconds: float = IDLE_SECONDS) -> None:
    clients = 0

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal clients
        clients += 1
        pid = peer_pid(writer)
        try:
            if not (guard := route_target(pid)):
                log(f"refused pid {pid}: no running engine for a project its sandbox can write")
                return
            upstream = await asyncio.open_unix_connection(str(guard))
            upstream[1].write(f"caller {pid}\n".encode())
            await splice(reader, writer, upstream)
        except OSError as e:
            log(f"pid {pid}: {e}")
        finally:
            clients -= 1
            writer.close()

    sock = paths.router_sock()
    sock.parent.mkdir(parents=True, exist_ok=True)
    sock.unlink(missing_ok=True)
    server = await asyncio.start_unix_server(handle, path=str(sock))
    sock.chmod(0o600)
    try:
        async with server:
            idle = 0  # two idle checks in a row, so a guard that is just starting counts
            while idle < 2:
                await asyncio.sleep(idle_seconds)
                idle = 0 if clients or running_guards() else idle + 1
    finally:
        sock.unlink(missing_ok=True)
    log("no engine running; router exiting")
