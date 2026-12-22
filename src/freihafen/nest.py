"""Runs as root of U1 inside bwrap, as `python3 -I -S -c <this file>`: the engine
holds only /usr, so this can't import freihafen. argv: the listener fd, pasta's
argv as JSON, then Podman's.

U2 must be created by a child whose maps the parent writes, as only a process
outside U2 may map more than one id.
"""
import json
import os
import socket
import subprocess
import sys

MS_NOSUID = 0x02
MS_NODEV = 0x04
MS_NOEXEC = 0x08
MS_REC = 0x4000
MS_SHARED = 1 << 20


def mount(source: bytes, target: bytes, fstype: bytes | None, flags: int) -> None:
    # Imported only after main has closed the fds it was given: newer libffi keeps
    # a file open from here on and closes it by number in a forked child. Had main
    # closed it, that number would be the socket to the parent by then.
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.mount(source, target, fstype, flags, None):
        sys.exit(f"mount {target.decode()}: {os.strerror(ctypes.get_errno())}")


def identity_maps() -> dict[str, str]:
    """U2 maps every range of U1 onto itself, one line per U1 line: the kernel
    wants each line to fall within a single line of the parent's map."""
    maps = {}
    for name in ("uid_map", "gid_map"):
        with open(f"/proc/self/{name}") as f:
            maps[name] = "".join(f"{a} {a} {n}\n" for a, _, n in (line.split() for line in f))
    return maps


def main(argv: list[str]) -> None:
    listen_fd, pasta, command = int(argv[0]), json.loads(argv[1]), argv[2:]
    if listen_fd != 3:
        os.dup2(listen_fd, 3)
    os.closerange(4, os.sysconf("SC_OPEN_MAX"))
    mount(b"none", b"/", None, MS_REC | MS_SHARED)
    # In U2 the kernel mounts a new proc (each container's) only while some proc
    # mount there is fully visible. bwrap covers parts of /proc, and in U2 those
    # covers are locked, so mount an uncovered proc while still in U1.
    os.mkdir("/run/proc")
    mount(b"proc", b"/run/proc", b"proc", MS_NOSUID | MS_NODEV | MS_NOEXEC)
    maps = identity_maps()

    ours, theirs = socket.socketpair()
    pid = os.fork()
    if pid == 0:
        ours.close()
        os.unshare(os.CLONE_NEWUSER | os.CLONE_NEWNS | os.CLONE_NEWNET)
        theirs.send(b".")
        if theirs.recv(1) != b".":
            os._exit(1)
        os.environ.update(LISTEN_FDS="1", LISTEN_PID=str(os.getpid()))
        os.execvp(command[0], command)
    theirs.close()
    ours.recv(1)
    for name, text in maps.items():
        try:
            with open(f"/proc/{pid}/{name}", "w") as f:
                f.write(text)
        except OSError as e:
            with open("/proc/self/status") as status:
                caps = [line.strip() for line in status if line.startswith("Cap")]
            sys.exit(f"writing {name} of the nested namespace: {e}; {caps}")
    subprocess.run([*pasta, str(pid)], check=True)
    ours.send(b".")
    sys.exit(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]))


if __name__ == "__main__":
    main(sys.argv[1:])
