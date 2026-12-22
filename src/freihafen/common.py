"""Small helpers shared by the engine guard, the router and the port bridge."""
from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import struct
import sys
from pathlib import Path

# How long an engine, the router or the port bridge waits, idle, before it stops.
IDLE_SECONDS = 30


def log(msg: str) -> None:
    # stderr only: a SessionStart hook's stdout would be added to Claude's context
    print(f"freihafen: {msg}", file=sys.stderr, flush=True)


def die(msg: str) -> None:
    log(msg)
    sys.exit(1)


def read_json(path: Path) -> dict:
    """The JSON object in path; {} if it is missing, not JSON or not an object."""
    try:
        data = json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_file(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


def is_within(path: Path, roots: list[Path]) -> bool:
    return any(path == root or path.is_relative_to(root) for root in roots)


def peer_pid(writer: asyncio.StreamWriter) -> int:
    creds = writer.get_extra_info("socket").getsockopt(
        socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[0]


def same_mount_namespace(pid: int) -> bool:
    """Whether pid sees the file system as we do, outside every sandbox."""
    try:
        theirs, ours = os.stat(f"/proc/{pid}/ns/mnt"), os.stat("/proc/self/ns/mnt")
    except OSError:
        return False
    return (theirs.st_dev, theirs.st_ino) == (ours.st_dev, ours.st_ino)


def may_use(pid: int, project: Path, ident: tuple[int, int]) -> bool:
    """True if the caller's own mount namespace shows this project, writable.
    A sandboxed command sees only its own project writable; an unsandboxed
    process of yours sees every project."""
    view = f"/proc/{pid}/root{project}"
    try:
        st = os.stat(view)
    except OSError:
        return False
    return (st.st_dev, st.st_ino) == ident and os.access(view, os.W_OK)


async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(1 << 16):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()  # docker exec -i and attach rely on half-close
    except OSError:
        pass


async def splice(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, upstream) -> None:
    """Copy both ways between a client and the (reader, writer) of upstream."""
    up_reader, up_writer = upstream
    try:
        await asyncio.gather(pipe(reader, up_writer), pipe(up_reader, writer))
    finally:
        up_writer.close()


def mountinfo(text: str) -> list[tuple[Path, list[str]]]:
    """(mount point, mount options) of each line of a /proc/PID/mountinfo."""
    out = []
    for line in text.splitlines():
        fields = line.split()
        point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4])
        out.append((Path(point), fields[5].split(",")))
    return out
