"""Connects to a listener inside a sandbox's network namespace and hands the
socket back. Run as `python3 -I -S -c <this file>` in a fresh process:
setns(CLONE_NEWUSER) needs a single-threaded caller.

argv: pid, netns dev, netns inode, address, port, and the fd of the channel
the connected socket goes back through.
"""
import fcntl
import os
import signal
import socket
import sys

NS_GET_USERNS = 0xB701  # ioctl: the user namespace that owns a namespace


def main(argv: list[str]) -> None:
    pid, dev, ino, address, port, chan = (int(argv[0]), int(argv[1]), int(argv[2]), argv[3],
                                          int(argv[4]), int(argv[5]))
    pidfd = os.pidfd_open(pid)
    net = os.open(f"/proc/{pid}/ns/net", os.O_RDONLY | os.O_CLOEXEC)
    signal.pidfd_send_signal(pidfd, 0)  # still alive, so /proc/{pid} was this process
    st = os.fstat(net)
    if (st.st_dev, st.st_ino) != (dev, ino):
        sys.exit("network namespace changed")
    user = fcntl.ioctl(net, NS_GET_USERNS)
    st, own = os.fstat(user), os.stat("/proc/self/ns/user")
    if (st.st_dev, st.st_ino) != (own.st_dev, own.st_ino):
        os.setns(user, os.CLONE_NEWUSER)
    os.setns(net, os.CLONE_NEWNET)
    s = socket.socket(socket.AF_INET6 if ":" in address else socket.AF_INET)
    s.settimeout(5)
    s.connect((address, port))
    socket.send_fds(socket.socket(fileno=chan), [b"."], [s.fileno()])


if __name__ == "__main__":
    main(sys.argv[1:])
