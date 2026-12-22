"""The guard of one project: a socket that admits only callers whose sandbox
can write the project, and starts Podman for them on first use. Callers come
through the router, which names them in its first line.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

from . import paths, placeholders
from .common import (
    IDLE_SECONDS,
    is_within,
    log,
    may_use,
    mountinfo,
    peer_pid,
    read_json,
    same_mount_namespace,
    splice,
    write_file,
)
from .podman import engine_command, open_mounts, plan_mounts, prepare

# How long stopping the engine waits for its processes to go.
STOP_SECONDS = 10
CALLER = re.compile(rb"caller (\d{1,10})\n")


def sandboxed(pid: int) -> bool:
    return not same_mount_namespace(pid)


async def read_caller(reader: asyncio.StreamReader, peer: int) -> int | None:
    """The client the router names in its first line. Only a process outside
    every sandbox, as the router is, may name one."""
    if not same_mount_namespace(peer):
        return None
    try:
        line = await asyncio.wait_for(reader.readline(), 5)
    except (TimeoutError, ValueError):  # ValueError: no newline within the limit
        return None
    return int(m[1]) if (m := CALLER.fullmatch(line)) else None


def own_files() -> list[Path]:
    """Files a project must not contain: the agent could rewrite what runs it."""
    return [paths.state_dir(), Path(sys.prefix), paths.unit_dir(), paths.ports_conf()]


def eligible(folder: Path) -> str | None:
    """Why a folder can't go into an engine, or None if it can."""
    home = paths.home().resolve()
    if not folder.is_absolute() or not folder.is_dir():
        return f"{folder} is not a folder"
    if folder == Path("/") or home.is_relative_to(folder):
        return f"{folder} is or contains your home folder"
    for own in own_files():
        if is_within(own.resolve(), [folder]):
            return f"{own} is inside {folder}, where an agent can write"
    return None


def sandbox_folders(pid: int, project: Path, proc: Path = Path("/proc")) -> set[Path]:
    """Folders in your home, besides the project, that the caller's sandbox binds
    writable and the engine may take: what a session added with /add-dir,
    "Add folder" or --add-dir. Each must be the same folder, writable, in the
    caller's view, as may_use checks for the project. Folders under a hidden
    folder of home are the apps' own (Claude Desktop's side-session notes in
    ~/.local/share, for one), not yours to share with containers."""
    try:
        mounts = mountinfo((proc / str(pid) / "mountinfo").read_text())
    except OSError:
        return set()
    home = paths.home().resolve()
    found = set()
    for point, options in mounts:
        if ("rw" not in options or point == home or not point.is_relative_to(home)
                or any(part.startswith(".") for part in point.relative_to(home).parts)
                or is_within(point, [project]) or os.path.realpath(point) != str(point)
                or eligible(point)):
            continue
        try:
            st = point.stat()
        except OSError:
            continue
        if may_use(pid, point, (st.st_dev, st.st_ino)):
            found.add(point)
    return found


def own_cgroup() -> Path | None:
    for line in Path("/proc/self/cgroup").read_text().splitlines():
        if line.startswith("0::"):
            return Path("/sys/fs/cgroup" + line[3:])
    return None


class Engine:
    """Podman for one project, started by the first client and stopped once idle,
    so placeholders exist only while containers can use them. With a cgroup it
    runs in the `engine` child cgroup of the unit, killed as a whole."""

    def __init__(self, plan: dict, base: Path, conf: Path, rt: Path, cgroup: Path | None) -> None:
        self.plan, self.base, self.conf, self.rt = plan, base, conf, rt
        self.project = Path(plan["project"])
        self.api_sock = base / "api.sock"
        self.record = base / "placeholders.json"
        self.cgroup = cgroup
        self.lock = asyncio.Lock()
        self.proc: subprocess.Popen | None = None
        self.listener: socket.socket | None = None
        self.clients = 0
        self.idle_since = time.monotonic()
        self.bound: dict[Path, tuple[int, int]] = {}
        self.foreign: set[Path] = set()
        self.added: set[Path] = set()

    def folders(self) -> list[Path]:
        return [self.project, *sorted(self.added)]

    def learn(self, pid: int) -> None:
        """Add the folders the caller's sandbox may write; they join at the next
        start. A caller outside every sandbox, such as your terminal, would
        bring every mount in your home, so it adds none."""
        if not sandboxed(pid):
            return
        new = sandbox_folders(pid, self.project) - self.added
        if not new:
            return
        self.added |= new
        self.record_added()
        if self.proc:
            message = (f"{', '.join(map(str, sorted(new)))}: available to containers once the "
                       f"engine restarts ({IDLE_SECONDS} s after the last container stops).")
            log(message)
            try:  # not waited for: a hanging desktop bus must not hold up Docker
                subprocess.Popen(["notify-send", "freihafen", message], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                pass  # no notify-send

    def record_added(self) -> None:
        """Keep the added folders in plan.json, for `freihafen engine status`."""
        plan = read_json(self.base / "plan.json") or dict(self.plan)
        plan["extra"] = [str(f) for f in sorted(self.added)]
        write_file(self.base / "plan.json", json.dumps(plan, indent=2) + "\n")

    async def acquire(self, pid: int) -> None:
        """Start the engine if needed; the caller must `release` afterwards."""
        async with self.lock:
            self.learn(pid)
            if self.proc is not None and not self.intact():
                await self.stop()
            if self.proc is None:
                await self.start()
            self.clients += 1

    def release(self) -> None:
        self.clients -= 1
        if not self.clients:
            self.idle_since = time.monotonic()

    async def start(self) -> None:
        folders = [f for f in self.folders() if not eligible(f)]
        try:
            prepare(self.base)
            self.api_sock.unlink(missing_ok=True)
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.listener = listener
            listener.bind(str(self.api_sock))
            listener.listen(128)
            with placeholders.locked():
                self.foreign = placeholders.make_placeholders(folders, self.record)
                mounts = plan_mounts(folders, self.conf, self.rt)
                args, fds = open_mounts(mounts)
                # before unlocking, so `engine release` leaves the placeholders alone
                write_file(self.base / "engine", "running\n")
            try:
                self.bound = {path: (st.st_dev, st.st_ino)
                              for (_, path), st in zip(mounts, map(os.fstat, fds), strict=True)}
                argv = engine_command(args, listener.fileno(), self.conf, self.rt)
                if self.cgroup:
                    self.cgroup.mkdir(exist_ok=True)
                    # sh moves itself into the engine cgroup, then becomes the engine
                    argv = ["sh", "-c", 'echo 0 > "$0" && exec "$@"',
                            str(self.cgroup / "cgroup.procs"), *argv]
                self.proc = subprocess.Popen(argv, pass_fds=[*fds, listener.fileno()],
                                             stdin=subprocess.DEVNULL)
                # the port bridge finds the engine's network namespace below it
                write_file(self.base / "engine.pid", f"{self.proc.pid}\n")
            finally:
                for fd in fds:
                    os.close(fd)
            asyncio.get_running_loop().create_task(self.watch(self.proc))
        except BaseException:
            await self.stop()
            raise
        log(f"{self.project}: engine started")

    def intact(self) -> bool:
        """Whether every path bound into the engine is still the one bound.
        Deleting or replacing a mount point on the host detaches its mount in
        the engine too, which would leave that path writable in containers."""
        for path, ident in self.bound.items():
            try:
                st = os.lstat(path)
            except OSError:
                break
            if (st.st_dev, st.st_ino) != ident:
                break
        else:
            return True
        hint = (" (an agent's sandbox removed its placeholder: is the `freihafen engine hold`"
                " hook installed?)" if path in self.foreign else "")
        log(f"{self.project}: {path} changed on the host; restarting the engine{hint}")
        return False

    async def stop(self) -> None:
        """Kill everything the engine started, then remove its placeholders,
        which are mount points in it until its last process is gone."""
        deadline = time.monotonic() + STOP_SECONDS
        if self.cgroup and self.cgroup.exists():
            (self.cgroup / "cgroup.kill").write_text("1")
            while "populated 1" in (self.cgroup / "cgroup.events").read_text():
                if time.monotonic() > deadline:
                    log(f"{self.project}: engine processes still alive after {STOP_SECONDS} s")
                    break
                await asyncio.sleep(0.05)
        proc, self.proc = self.proc, None
        if proc:
            if proc.poll() is None:
                proc.terminate()
            try:
                await asyncio.to_thread(proc.wait, max(deadline - time.monotonic(), 0.1))
            except subprocess.TimeoutExpired:
                log(f"{self.project}: engine process {proc.pid} still alive after {STOP_SECONDS} s")
        if self.listener:
            self.listener.close()  # connections still queued for Podman get reset
            self.listener = None
        self.api_sock.unlink(missing_ok=True)
        (self.base / "engine.pid").unlink(missing_ok=True)
        self.bound, self.foreign = {}, set()
        with placeholders.locked():
            write_file(self.base / "engine", "idle\n")
            placeholders.tidy([], self.record, running=False)

    async def watch(self, proc: subprocess.Popen) -> None:
        await asyncio.to_thread(proc.wait)
        async with self.lock:
            if self.proc is proc:  # not stopped by us
                log(f"{self.project}: engine exited with status {proc.returncode}")
                await self.stop()

    async def connect(self):
        return await asyncio.open_unix_connection(str(self.api_sock))

    async def containers_running(self) -> bool:
        """Ask Podman whether any container runs; any doubt counts as yes."""
        try:
            reader, writer = await self.connect()
            try:
                writer.write(b"GET /v4.0.0/libpod/containers/json HTTP/1.0\r\nHost: engine\r\n\r\n")
                await writer.drain()
                # under the lock, so new clients wait meanwhile; no answer counts as yes
                response = await asyncio.wait_for(reader.read(), 5)
            finally:
                writer.close()
            head, _, body = response.partition(b"\r\n\r\n")
            if head.split(b"\r\n")[0].split()[1:2] != [b"200"]:
                return True
            return bool(json.loads(body))
        except (OSError, ValueError, TimeoutError):
            return True

    async def stop_when_idle(self, interval: float = 5) -> None:
        while True:
            await asyncio.sleep(interval)
            async with self.lock:
                if self.proc and not self.intact():
                    await self.stop()  # the next request starts it again, protected
                elif (self.proc and not self.clients
                        and time.monotonic() - self.idle_since >= IDLE_SECONDS
                        and not await self.containers_running()):
                    log(f"{self.project}: engine idle; stopping it")
                    await self.stop()
                await asyncio.to_thread(self.tidy)

    def tidy(self) -> None:
        with placeholders.locked():
            folders = [f for f in self.folders() if not eligible(f)]
            placeholders.tidy(folders, self.record, running=self.proc is not None)


async def serve_guard(engine: Engine, guard_sock: Path) -> None:
    project = engine.project
    st = project.stat()
    ident = (st.st_dev, st.st_ino)
    await engine.stop()  # whatever a previous run of the unit left behind
    engine.record_added()  # none yet: callers bring them

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = peer_pid(writer)
        pid = None
        try:
            if (pid := await read_caller(reader, peer)) is None:
                log(f"refused pid {peer}: only the router may connect here")
                return
            if not may_use(pid, project, ident):
                log(f"refused pid {pid}: its sandbox can't write {project}")
                return
            await engine.acquire(pid)
            try:
                await splice(reader, writer, await engine.connect())
            finally:
                engine.release()
        except OSError as e:
            log(f"pid {pid or peer}: {e}")
        finally:
            writer.close()

    guard_sock.parent.mkdir(parents=True, exist_ok=True)
    guard_sock.unlink(missing_ok=True)
    server = await asyncio.start_unix_server(handle, path=str(guard_sock))
    guard_sock.chmod(0o600)
    try:
        async with server:
            await engine.stop_when_idle()
    finally:
        await engine.stop()
