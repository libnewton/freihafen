"""The port bridge: offers ports that listen in an agent's sandbox, or that an
engine's containers publish, on the host's 127.0.0.1.

A sandbox belongs to an agent if its network namespace holds a descendant of a
process that a SessionStart hook recorded.
"""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

from . import paths, sessions
from .common import IDLE_SECONDS, log, splice, write_file
from .sessions import proc_stat

# Kept narrow: a sandbox that listens first on a port takes it from host services
# that start later.
DEFAULT_PORT_RANGES = ((3000, 3099), (4173, 4173), (4200, 4200), (5000, 5199),
                       (8000, 8099), (8443, 8443), (8888, 8888))
# Claude Code's sandbox listens on these itself, to reach its egress proxy.
EXCLUDED_PORTS = {1080, 3128}


# The helper joins only the sandbox's user and network namespace, so it never sees
# the sandbox's files.
NETNS_HELPER = Path(__file__).with_name("netns_helper.py").read_text()


def port_ranges() -> tuple[tuple[int, int], ...]:
    """Allowed host ports: the ports config ("8000-8099" or "8085" per line, # for
    comments) if it exists, else DEFAULT_PORT_RANGES."""
    try:
        text = paths.ports_conf().read_text()
    except FileNotFoundError:
        return DEFAULT_PORT_RANGES
    ranges = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if not (m := re.fullmatch(r"(\d+)(?:\s*-\s*(\d+))?", line)):
            log(f"{paths.ports_conf()}: ignoring {line!r}")
            continue
        ranges.append((max(int(m[1]), 1024), min(int(m[2] or m[1]), 65535)))
    return tuple(ranges)


def port_allowed(port: int, ranges) -> bool:
    return port not in EXCLUDED_PORTS and any(lo <= port <= hi for lo, hi in ranges)


def ns_key(path) -> tuple[int, int]:
    st = os.stat(path)
    return st.st_dev, st.st_ino


def scan_netns(root: Path) -> tuple[dict[int, int], dict[int, tuple[int, int]]]:
    """({pid: parent}, {pid: network namespace}) for our processes outside our namespace."""
    host, uid = ns_key(root / "self/ns/net"), os.getuid()
    parent, netns = {}, {}
    for proc in root.iterdir():
        if not proc.name.isdigit():
            continue
        pid = int(proc.name)
        try:
            if proc.stat().st_uid != uid:
                continue
            key = ns_key(proc / "ns/net")
        except OSError:
            continue  # gone
        if not (info := proc_stat(pid, root)):
            continue
        parent[pid] = info[1]
        if key != host:
            netns[pid] = key
    return parent, netns


def sandbox_netns(agents: set[int], root: Path = Path("/proc")) -> dict[tuple[int, int], int]:
    """{network namespace: lowest PID in it} for the namespaces other than ours
    that hold a descendant of an agent process."""
    if not agents:
        return {}
    parent, netns = scan_netns(root)
    found: dict[tuple[int, int], int] = {}
    for pid, key in sorted(netns.items()):
        if key in found:
            continue
        p, hops = pid, 0
        while p not in agents and p in parent and hops < 256:
            p, hops = parent[p], hops + 1
        if p in agents:
            found[key] = pid
    return found


def engine_netns(engine: int, root: Path = Path("/proc")) -> tuple[tuple[int, int], int] | None:
    """The engine's own network namespace and a PID in it: that of its
    shallowest descendant outside ours. Its containers' namespaces sit deeper."""
    parent, netns = scan_netns(root)
    best = None
    for pid, key in netns.items():
        p, depth = pid, 0
        while p != engine and p in parent and depth < 256:
            p, depth = parent[p], depth + 1
        if p == engine and (best is None or (depth, pid) < best[0]):
            best = ((depth, pid), key, pid)
    return (best[1], best[2]) if best else None


def parse_published(body: bytes) -> set[int]:
    """Host TCP ports in a Docker-compatible container list, published on all
    addresses or loopback, which the engine's loopback reaches."""
    try:
        containers = json.loads(body)
    except ValueError:
        return set()
    return {port["PublicPort"] for c in containers if isinstance(c, dict) for port in c.get("Ports") or ()
            if port.get("Type") == "tcp" and port.get("PublicPort")
            and port.get("IP", "") in ("", "0.0.0.0", "::", "127.0.0.1", "::1")}


async def published_ports(api_sock: Path) -> set[int]:
    """The host ports an engine's running containers publish; none if it doesn't answer."""
    try:
        reader, writer = await asyncio.open_unix_connection(str(api_sock))
        try:
            writer.write(b"GET /v1.41/containers/json HTTP/1.0\r\nHost: engine\r\n\r\n")
            await writer.drain()
            response = await asyncio.wait_for(reader.read(), 5)
        finally:
            writer.close()
    except (OSError, TimeoutError):
        return set()
    head, _, body = response.partition(b"\r\n\r\n")
    if head.split(b"\r\n")[0].split()[1:2] != [b"200"]:
        return set()
    return parse_published(body)


async def engine_candidates(ranges) -> dict[int, list]:
    """{port: [(namespace, pid, address, where)]} for the running engines' published ports."""
    wanted: dict[int, list] = {}
    for base in sorted((paths.state_dir() / "engines").glob("*/engine.pid")):
        base = base.parent
        try:
            engine = int((base / "engine.pid").read_text())
            project = json.loads((base / "plan.json").read_text())["project"]
        except (OSError, ValueError, KeyError):
            continue
        if not (found := engine_netns(engine)):
            continue
        for port in await published_ports(base / "api.sock"):
            if port_allowed(port, ranges):
                wanted.setdefault(port, []).append((*found, "127.0.0.1", f"the engine of {project}"))
    return wanted


def proc_net_address(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """An address as /proc/net/tcp{,6} prints it: 32-bit words in host (little-endian) order."""
    try:
        raw = bytes.fromhex(text)
    except ValueError:
        return None
    if len(raw) == 4:
        return ipaddress.IPv4Address(raw[::-1])
    if len(raw) == 16:
        return ipaddress.IPv6Address(b"".join(raw[i:i + 4][::-1] for i in range(0, 16, 4)))
    return None


def parse_listeners(tables: list[str]) -> dict[int, str]:
    """{port: loopback address to connect to} for the listening TCP sockets in
    the given /proc/net/tcp6 and tcp texts. Later tables win."""
    found = {}
    for text in tables:
        for line in text.splitlines()[1:]:
            fields = line.split()
            if len(fields) < 4 or fields[3] != "0A":  # TCP_LISTEN
                continue
            address, _, port = fields[1].partition(":")
            ip = proc_net_address(address)
            if ip is None:
                continue
            if ip.version == 6 and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            if ip.is_unspecified:
                ip = ipaddress.ip_address("::1" if ip.version == 6 else "127.0.0.1")
            elif not ip.is_loopback:
                continue
            found[int(port, 16)] = str(ip)
    return found


def listeners(pid: int) -> dict[int, str]:
    """Listening TCP sockets in pid's network namespace, IPv4 preferred."""
    tables = []
    for name in ("tcp6", "tcp"):
        with contextlib.suppress(OSError):
            tables.append(Path(f"/proc/{pid}/net/{name}").read_text())
    return parse_listeners(tables)


def connect_in_netns(pid: int, ns: tuple[int, int], address: str, port: int) -> socket.socket:
    """A socket connected to address:port inside the network namespace ns,
    which pid is in; made by NETNS_HELPER, which exits right after."""
    ours, theirs = socket.socketpair()
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-c", NETNS_HELPER, str(pid), str(ns[0]), str(ns[1]),
             address, str(port), str(theirs.fileno())],
            pass_fds=(theirs.fileno(),), env={}, cwd="/", stdin=subprocess.DEVNULL,
            capture_output=True, timeout=10)
        theirs.close()
        if result.returncode:
            reason = result.stderr.decode(errors="replace").strip().splitlines()
            raise OSError(f"can't connect in the sandbox: {reason[-1] if reason else result.returncode}")
        _, fds, _, _ = socket.recv_fds(ours, 1, 1)
        if not fds:
            raise OSError("helper passed no socket")
        return socket.socket(fileno=fds[0])
    finally:
        ours.close()
        theirs.close()


class Forward:
    """Host 127.0.0.1:port, forwarded to a listener in one sandbox or engine."""

    def __init__(self, port: int, ns: tuple[int, int], pid: int, address: str, where: str) -> None:
        self.port, self.ns, self.pid, self.address, self.where = port, ns, pid, address, where
        self.server: asyncio.Server | None = None

    async def start(self) -> None:
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", self.port)

    def close(self) -> None:
        if self.server:
            self.server.close()  # connections already open keep going

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        pid, ns, address = self.pid, self.ns, self.address
        try:
            sock = await asyncio.to_thread(connect_in_netns, pid, ns, address, self.port)
            await splice(reader, writer, await asyncio.open_connection(sock=sock))
        except (OSError, subprocess.SubprocessError) as e:
            log(f"127.0.0.1:{self.port}: {e}")
        finally:
            writer.close()


def write_ports_status(forwards: dict[int, Forward]) -> None:
    text = json.dumps({str(port): {"pid": f.pid, "address": f.address, "where": f.where}
                       for port, f in sorted(forwards.items())}) + "\n"
    try:
        if paths.ports_status().read_text() == text:
            return
    except FileNotFoundError:
        pass
    write_file(paths.ports_status(), text)


async def serve_ports() -> None:
    """Poll once a second, like pasta's auto-forwarding. Exits once no agent
    session has run for a while; `up` starts it again."""
    forwards: dict[int, Forward] = {}
    taken: set[int] = set()  # held by a host service; logged once
    last_agent = time.monotonic()
    try:
        while True:
            agents = sessions.agent_pids()
            if agents:
                last_agent = time.monotonic()
            elif time.monotonic() - last_agent > 2 * IDLE_SECONDS:
                break
            ranges = port_ranges()
            wanted: dict[int, list] = {}
            for ns, pid in sandbox_netns(agents).items():
                for port, address in listeners(pid).items():
                    if port_allowed(port, ranges):
                        wanted.setdefault(port, []).append(
                            (ns, pid, address, f"the sandbox of pid {pid}"))
            for port, candidates in (await engine_candidates(ranges)).items():
                wanted.setdefault(port, []).extend(candidates)
            for port, fwd in list(forwards.items()):
                # first come, first served: keep a port with the sandbox that has it
                same = [c for c in wanted.get(port, ()) if c[0] == fwd.ns]
                if same:
                    _, fwd.pid, fwd.address, fwd.where = same[0]
                else:
                    fwd.close()
                    del forwards[port]
                    log(f"127.0.0.1:{port}: no longer forwarded")
            for port, candidates in wanted.items():
                if port in forwards:
                    continue
                fwd = Forward(port, *candidates[0])
                try:
                    await fwd.start()
                except OSError as e:
                    if port not in taken:
                        log(f"127.0.0.1:{port} is taken on the host ({e.strerror}); not forwarding")
                        taken.add(port)
                    continue
                taken.discard(port)
                forwards[port] = fwd
                log(f"127.0.0.1:{port}: forwarded to {fwd.address}:{port} in {fwd.where}")
            taken &= set(wanted)
            write_ports_status(forwards)
            await asyncio.sleep(1)
    finally:
        for fwd in forwards.values():
            fwd.close()
        paths.ports_status().unlink(missing_ok=True)
    log("no agent session running; port bridge exiting")
