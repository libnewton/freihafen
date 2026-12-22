"""The systemd user units freihafen runs as, written by `freihafen engine up`."""
from __future__ import annotations

import subprocess
import sys

from . import paths
from .common import write_file

ENGINE_UNIT = "freihafen-engine@.service"
ROUTER_UNIT = "freihafen-router.service"
PORTS_UNIT = "freihafen-ports.service"
CLEAN_UNIT = "freihafen-clean.service"
CLEAN_TIMER = "freihafen-clean.timer"

# Delegate=yes: Podman runs in a child cgroup, so it can be stopped as a whole
# while the guard keeps running.
UNIT_TEMPLATES = {
    ENGINE_UNIT: """\
[Unit]
Description=freihafen: Docker engine for project %i

[Service]
ExecStart={python} -m freihafen engine run %i
ExecStopPost={python} -m freihafen engine cleanup %i
Restart=on-failure
Delegate=yes
""",
    # Exits by itself once no guard has run for a while; `up` starts it again.
    ROUTER_UNIT: """\
[Unit]
Description=freihafen: route clients of the fixed Docker socket to their project's engine

[Service]
ExecStart={python} -m freihafen route
Restart=on-failure
""",
    # No systemd sandboxing: options like ProtectSystem put the service in a user
    # namespace of its own, from which it could no longer join an agent's.
    PORTS_UNIT: """\
[Unit]
Description=freihafen: offer ports that agent sandboxes listen on at host 127.0.0.1

[Service]
ExecStart={python} -m freihafen ports
Restart=on-failure
""",
    CLEAN_UNIT: """\
[Unit]
Description=freihafen: remove placeholders that stopped engines and aborted sandbox commands left

[Service]
Type=oneshot
ExecStart={python} -m freihafen engine clean
""",
    CLEAN_TIMER: """\
[Unit]
Description=freihafen: remove leftover placeholders every 5 minutes

[Timer]
OnActiveSec=5min
OnUnitActiveSec=5min
""",
}


def systemctl(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], check=check,
                          capture_output=not check, text=True)


def unit_name(pid: str) -> str:
    return f"freihafen-engine@{pid}.service"


def unit_state(pid: str) -> str:
    return systemctl("show", "-P", "ActiveState", unit_name(pid), check=False).stdout.strip()


def ensure_units() -> set[str]:
    """Install or update the unit files; the names of those that changed."""
    changed = set()
    for name, template in UNIT_TEMPLATES.items():
        path = paths.unit_dir() / name
        text = template.format(python=sys.executable)
        if not path.exists() or path.read_text() != text:
            write_file(path, text)
            changed.add(name)
    if changed:
        systemctl("daemon-reload")
    return changed
