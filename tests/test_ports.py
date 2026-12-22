import os
from pathlib import Path

from freihafen import paths, ports

TCP = """  sl  local_address rem_address   st
   0: 0100007F:0BB8 00000000:0000 0A 00000000
   1: 00000000:1F90 00000000:0000 0A 00000000
   2: 0A00020F:1F91 00000000:0000 0A 00000000
   3: 0100007F:0BB9 0100007F:1234 01 00000000
"""
TCP6 = """  sl  local_address rem_address   st
   0: 00000000000000000000000001000000:0BBA 00000000000000000000000000000000:0000 0A 0
   1: 0000000000000000FFFF00000100007F:0BB8 00000000000000000000000000000000:0000 0A 0
"""


def test_parse_listeners_keeps_loopback_and_wildcard_listeners():
    found = ports.parse_listeners([TCP6, TCP])
    assert found == {3000: "127.0.0.1", 8080: "127.0.0.1", 3002: "::1"}


def test_port_ranges_from_config(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert ports.port_ranges() == ports.DEFAULT_PORT_RANGES
    conf = paths.ports_conf()
    conf.parent.mkdir(parents=True)
    conf.write_text("# mine\n8000-8010\n80\nbad\n9000 - 9001  # dev\n")
    assert ports.port_ranges() == ((8000, 8010), (1024, 80), (9000, 9001))
    assert ports.port_allowed(8005, ports.port_ranges())
    assert not ports.port_allowed(3128, ((3000, 4000),))
    conf.write_text("")
    assert ports.port_ranges() == ()


def fake_proc(root: Path, table: dict[int, tuple[int, str]]) -> None:
    """table: pid -> (ppid, netns name)."""
    nets = root / "nets"
    nets.mkdir(parents=True)
    for name in {ns for _, ns in table.values()} | {"host"}:
        (nets / name).touch()
    (root / "self/ns").mkdir(parents=True)
    os.symlink(nets / "host", root / "self/ns/net")
    for pid, (ppid, ns) in table.items():
        (root / str(pid) / "ns").mkdir(parents=True)
        (root / str(pid) / "stat").write_text(f"{pid} (x) S {ppid} " + "0 " * 17 + "77 0\n")
        os.symlink(nets / ns, root / str(pid) / "ns/net")


def test_sandbox_netns_only_below_agents(tmp_path):
    fake_proc(tmp_path, {10: (1, "host"), 11: (10, "a"), 12: (11, "a"), 20: (1, "b"), 13: (10, "c")})
    found = ports.sandbox_netns({10}, root=tmp_path)
    keys = {ports.ns_key(tmp_path / "nets" / n): n for n in "abc"}
    assert {keys[k]: pid for k, pid in found.items()} == {"a": 11, "c": 13}
    assert ports.sandbox_netns(set(), root=tmp_path) == {}


def test_engine_netns_is_the_shallowest_below_the_engine(tmp_path):
    # 10 engine (host) -> 11 nest (host) -> 12 podman (engine ns) -> 13 conmon -> 9 container
    fake_proc(tmp_path, {10: (1, "host"), 11: (10, "host"), 12: (11, "engine"), 13: (12, "engine"),
                         9: (13, "container"), 20: (1, "other")})
    ns, pid = ports.engine_netns(10, root=tmp_path)
    assert (ns, pid) == (ports.ns_key(tmp_path / "nets/engine"), 12)
    assert ports.engine_netns(99, root=tmp_path) is None


def test_parse_published_keeps_tcp_ports_the_engine_loopback_reaches():
    body = b"""[{"Ports": [{"IP": "0.0.0.0", "PrivatePort": 80, "PublicPort": 8080, "Type": "tcp"},
                          {"IP": "127.0.0.1", "PrivatePort": 81, "PublicPort": 3000, "Type": "tcp"},
                          {"IP": "0.0.0.0", "PrivatePort": 53, "PublicPort": 5353, "Type": "udp"},
                          {"IP": "192.0.2.1", "PrivatePort": 82, "PublicPort": 8081, "Type": "tcp"},
                          {"PrivatePort": 9000, "Type": "tcp"}]},
               {"Ports": null}]"""
    assert ports.parse_published(body) == {8080, 3000}
    assert ports.parse_published(b"not json") == set()
