import ast
import errno
import json
import os
from pathlib import Path

import pytest

from freihafen import podman, ports


def make(base, *names: str) -> None:
    for name in names:
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if name.endswith((".json", "config")):
            path.write_text("{}")
        else:
            path.mkdir()


def test_plan_mounts_binds_outer_folders_first_then_protections(tmp_path):
    outer, inner, gone = tmp_path / "outer", tmp_path / "outer/inner", tmp_path / "gone"
    make(tmp_path, "outer/inner/.git/hooks", "outer/.vscode")
    conf, rt = tmp_path / "conf", tmp_path / "rt"
    mounts = podman.plan_mounts([inner, gone, outer], conf, rt)
    assert mounts == [
        ("--bind-fd", outer),
        ("--bind-fd", inner),
        ("--bind-fd", inner / ".git"),
        ("--ro-bind-fd", outer / ".vscode"),
        ("--ro-bind-fd", inner / ".git/hooks"),
        ("--bind-fd", rt),
        ("--ro-bind-fd", conf),
    ]


def test_open_mounts_passes_fds_and_refuses_symlinks(tmp_path):
    (tmp_path / "dir").mkdir()
    args, fds = podman.open_mounts([("--bind-fd", tmp_path / "dir")])
    try:
        assert args == ["--bind-fd", str(fds[0]), str(tmp_path / "dir")]
        assert os.fstat(fds[0]).st_ino == (tmp_path / "dir").stat().st_ino
    finally:
        for fd in fds:
            os.close(fd)
    (tmp_path / "swapped").symlink_to(tmp_path / "dir")
    with pytest.raises(OSError):
        podman.open_mounts([("--bind-fd", tmp_path / "dir"), ("--bind-fd", tmp_path / "swapped")])


def test_engine_command_layers(tmp_path):
    conf, rt = tmp_path / "conf", tmp_path / "rt"
    argv = podman.engine_command(["--bind-fd", "7", "/p"], 9, conf, rt)
    unshare = argv.index("unshare")
    assert unshare == 0
    assert argv[unshare:unshare + 5] == ["unshare", "--user", "--map-root-user", "--map-auto", "--"]
    bwrap = argv.index("bwrap")
    assert "--unshare-user" not in argv  # mounts must belong to the outer namespace
    assert argv.index("--remount-ro") > argv.index("--bind-fd")  # after every mount
    sep = argv.index("--", bwrap)
    mount = argv.index("--bind-fd")
    assert bwrap < mount < sep and argv[mount:mount + 3] == ["--bind-fd", "7", "/p"]
    assert argv[sep + 1:sep + 5] == [podman.ENGINE_PYTHON, "-I", "-S", "-c"]
    assert argv[sep + 6] == "9"
    assert json.loads(argv[sep + 7])[0] == "pasta"
    assert argv[-4:] == ["podman", "system", "service", "--time=0"]
    assert "podman.sock" not in " ".join(argv)


def test_pasta_forwards_no_ports_either_way():
    # the port bridge alone decides which engine ports reach the host
    pasta = podman.pasta_command()
    for option in ("-t", "-u", "-T", "-U"):
        assert pasta[pasta.index(option) + 1] == "none"
    assert not any("auto" in arg for arg in pasta)


def test_pasta_gets_the_hosts_resolver(tmp_path, monkeypatch):
    conf = tmp_path / "resolv.conf"
    conf.write_text("# nameserver 9.9.9.9\n\nsearch lan\nnameserver\nnameserver fe80::1%eth0\n"
                    "nameserver 127.0.0.53\nnameserver 1.1.1.1\n")
    assert podman.host_resolver(conf) == "127.0.0.53"
    assert podman.host_resolver(tmp_path / "missing") is None

    monkeypatch.setattr(podman, "host_resolver", lambda: "127.0.0.53")
    pasta = podman.pasta_command()
    assert pasta[pasta.index("--dns-host") + 1] == "127.0.0.53"
    monkeypatch.setattr(podman, "host_resolver", lambda: None)
    assert "--dns-host" not in podman.pasta_command()


def test_bwrap_binds_project_after_system_and_sets_engine_env(tmp_path):
    conf, rt = tmp_path / "conf", tmp_path / "rt"
    argv = podman.bwrap_command(["--bind-fd", "7", "/p"], conf, rt)
    assert argv.index("--bind-fd") > argv.index("/usr")
    env = {argv[i + 1]: argv[i + 2] for i, a in enumerate(argv) if a == "--setenv"}
    assert env["CONTAINERS_CONF"] == str(conf / "containers.conf")
    assert env["XDG_RUNTIME_DIR"] == str(rt / "run")
    if Path("/etc/NetworkManager").is_dir():  # saved Wi-Fi names stay hidden from containers
        i = argv.index("/etc/NetworkManager")
        assert argv[i - 1] == "--tmpfs" and i > argv.index("/etc")


def test_nest_and_the_netns_helper_import_nothing_of_freihafen():
    # both run as `python3 -I -S -c SOURCE` where freihafen isn't importable
    for source in (podman.NEST, ports.NETNS_HELPER):
        tree = ast.parse(source)
        modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        assert not any(m is None or m.startswith("freihafen") for m in modules)


def test_nest_loads_ctypes_only_after_closing_its_fds():
    # libffi may hold a file open from the import on; closing it breaks the fork
    top = {a.name for n in ast.parse(podman.NEST).body if isinstance(n, ast.Import) for a in n.names}
    assert "ctypes" not in top


def test_prepare_writes_config(tmp_path):
    conf, rt = podman.prepare(tmp_path / "engine")
    assert (tmp_path / "engine").stat().st_mode & 0o777 == 0o700
    assert (rt / "run").stat().st_mode & 0o777 == 0o700
    assert f'graphroot = "{rt / "storage"}"' in (conf / "storage.conf").read_text()
    assert (conf / "resolv.conf").read_text() == f"nameserver {podman.DNS_FORWARD_ADDR}\n"



def test_open_nofollow_refuses_symlinks_anywhere(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    for path in (tmp_path / "link", tmp_path / "link/sub"):
        with pytest.raises(OSError) as e:
            podman.open_nofollow(path)
        assert e.value.errno == errno.ELOOP
    assert not (tmp_path / "real/sub").exists()


def test_open_nofollow_rejects_relative_and_dotdot(tmp_path):
    with pytest.raises(ValueError):
        podman.open_nofollow("relative/path")
    with pytest.raises(ValueError):
        podman.open_nofollow(tmp_path / ".." / "x")
