"""How Podman is started for a project: its config, its mounts and the
namespace layers around it (see engine.py for the picture).
"""
from __future__ import annotations

import contextlib
import errno
import ipaddress
import json
import os
import stat
from pathlib import Path

from . import protect
from .common import write_file

DNS_FORWARD_ADDR = "169.254.1.1"  # pasta answers DNS here, forwarding to the host resolver
# Runs NEST inside the engine, where only /usr is there; not the venv's interpreter.
ENGINE_PYTHON = "/usr/bin/python3"
NEST = Path(__file__).with_name("nest.py").read_text()


def open_nofollow(path: Path) -> int:
    """An O_PATH fd for an absolute path, refusing a symlink in any component."""
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError(f"{path}: need an absolute path without '..'")
    fd = os.open("/", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for name in path.parts[1:]:
            parent, fd = fd, -1
            try:
                fd = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
            finally:
                os.close(parent)
            if stat.S_ISLNK(os.fstat(fd).st_mode):
                raise OSError(errno.ELOOP, f"{path}: {name} is a symlink")
    except BaseException:
        if fd >= 0:
            os.close(fd)
        raise
    return fd


def plan_mounts(folders: list[Path], conf: Path, rt: Path) -> list[tuple[str, Path]]:
    """(bwrap fd option, path bound onto itself) in order: outer folders first,
    then the pinned folders, then every read-only path, so nothing covers one."""
    folders = sorted({f for f in folders if f.is_dir()}, key=lambda f: len(f.parts))
    protections = [protect.protection(f) for f in folders]
    pinned = sorted({p for pins, _ in protections for p in pins} - set(folders), key=lambda p: (len(p.parts), p))
    read_only = list(dict.fromkeys(p for _, ro in protections for p in ro))
    mounts = [("--bind-fd", f) for f in folders] + [("--bind-fd", p) for p in pinned]
    mounts += [("--ro-bind-fd", p) for p in read_only]
    return mounts + [("--bind-fd", rt), ("--ro-bind-fd", conf)]


def open_mounts(mounts: list[tuple[str, Path]]) -> tuple[list[str], list[int]]:
    """bwrap arguments for the plan and the fds they name; the caller closes the fds."""
    args, fds = [], []
    try:
        for option, path in mounts:
            fds.append(open_nofollow(path))
            args += [option, str(fds[-1]), str(path)]
    except BaseException:
        for fd in fds:
            os.close(fd)
        raise
    return args, fds


def write_engine_config(conf: Path, rt: Path) -> None:
    write_file(conf / "storage.conf", f"""\
[storage]
driver = "overlay"
graphroot = "{rt / 'storage'}"
runroot = "{rt / 'run/containers'}"
""")
    write_file(conf / "containers.conf", f"""\
[containers]
cgroups = "disabled"      # no delegated cgroup inside the namespaces
log_driver = "k8s-file"   # no journald inside the namespaces

[engine]
cgroup_manager = "cgroupfs"
events_logger = "file"
image_copy_tmp_dir = "{rt / 'tmp'}"

[network]
network_config_dir = "{rt / 'networks'}"  # /etc is read-only in the engine
""")
    write_file(conf / "resolv.conf", f"nameserver {DNS_FORWARD_ADDR}\n")


def prepare(base: Path) -> tuple[Path, Path]:
    """Create the engine's config dir (read-only inside) and runtime dir (writable inside)."""
    conf, rt = base / "conf", base / "rt"
    for sub in ("storage", "run", "tmp", "home", "networks"):
        (rt / sub).mkdir(parents=True, exist_ok=True)
    base.chmod(0o700)
    # rt is writable from containers: never follow a symlink planted there
    fd = os.open(rt / "run", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)
    write_engine_config(conf, rt)
    return conf, rt


def host_resolver(resolv_conf: Path = Path("/etc/resolv.conf")) -> str | None:
    """The host's first IPv4 nameserver, as DNS_FORWARD_ADDR is IPv4."""
    try:
        lines = resolv_conf.read_text().splitlines()
    except OSError:
        return None
    for keyword, *values in filter(None, map(str.split, lines)):
        with contextlib.suppress(ValueError, IndexError):
            if keyword == "nameserver":
                return str(ipaddress.IPv4Address(values[0]))
    return None


def pasta_command() -> list[str]:
    # pasta starts inside bwrap, where resolv.conf already names DNS_FORWARD_ADDR;
    # left to find the resolver there, it would forward DNS to itself
    resolver = host_resolver()
    return [
        "pasta", "--config-net", "--quiet",
        "--map-host-loopback", "none",   # no route from the engine to host loopback
        "--dns-forward", DNS_FORWARD_ADDR,
        *(["--dns-host", resolver] if resolver else []),
        # No ports to the host: pasta would offer every port a --network host
        # container listens on, past the allowed ranges. Published ports reach
        # the host through the port bridge only.
        "-t", "none", "-u", "none",
        "-T", "none", "-U", "none",      # don't forward host ports into the engine
    ]


def bwrap_command(mount_args: list[str], conf: Path, rt: Path) -> list[str]:
    cmd = [
        "bwrap",  # root of U1 already, so no --unshare-user: the mounts belong to U1
        # NEST writes U2's id maps, which needs CAP_SETUID/SETGID and, for uid 0,
        # CAP_SETFCAP in U1; caps in U1 grant nothing outside it
        "--cap-add", "ALL",
        "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--hostname", "freihafen-engine",
        "--die-with-parent", "--new-session", "--clearenv",
        "--ro-bind", "/usr", "/usr",
        "--ro-bind", "/etc", "/etc",
    ]
    # Saved Wi-Fi networks, by name; containers could mount /etc and list them
    if Path("/etc/NetworkManager").is_dir():
        cmd += ["--tmpfs", "/etc/NetworkManager"]
    cmd += [
        "--ro-bind", "/sys", "/sys",
        "--proc", "/proc",
        # netavark sets ip_forward/route_localnet in the engine's network namespace
        "--bind", "/proc/sys/net", "/proc/sys/net",
        "--dev", "/dev",
        "--dev-bind", "/dev/net/tun", "/dev/net/tun",
        "--tmpfs", "/tmp",
        "--tmpfs", "/run",
        "--dir", "/var", "--tmpfs", "/var/tmp", "--symlink", "../run", "/var/run",
    ]
    for name in ("bin", "sbin", "lib", "lib64"):
        p = Path("/") / name
        if p.is_symlink():
            cmd += ["--symlink", os.readlink(p), str(p)]
        elif p.is_dir():
            cmd += ["--ro-bind", str(p), str(p)]
    if Path("/dev/fuse").exists():
        cmd += ["--dev-bind", "/dev/fuse", "/dev/fuse"]
    # DNS through pasta; the host's 127.0.0.53 stub isn't reachable from the engine
    cmd += ["--ro-bind", str(conf / "resolv.conf"), os.path.realpath("/etc/resolv.conf")]
    cmd += mount_args
    # Read-only root: Podman can't auto-create missing bind sources (e.g. ~/.ssh)
    # as empty dirs in the engine; such mounts fail instead. /tmp, /run, /dev stay writable.
    cmd += ["--remount-ro", "/"]
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/usr/sbin",
        "HOME": str(rt / "home"),
        "LANG": "C.UTF-8",
        "TMPDIR": str(rt / "tmp"),
        "XDG_RUNTIME_DIR": str(rt / "run"),
        "CONTAINERS_CONF": str(conf / "containers.conf"),
        "CONTAINERS_STORAGE_CONF": str(conf / "storage.conf"),
    }
    for key, value in env.items():
        cmd += ["--setenv", key, value]
    return cmd


def engine_command(mount_args: list[str], listen_fd: int, conf: Path, rt: Path) -> list[str]:
    return [
        "unshare", "--user", "--map-root-user", "--map-auto", "--",
        *bwrap_command(mount_args, conf, rt), "--",
        ENGINE_PYTHON, "-I", "-S", "-c", NEST, str(listen_fd), json.dumps(pasta_command()),
        "podman", "system", "service", "--time=0",
    ]
