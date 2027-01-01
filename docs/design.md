# How freihafen works

Claude Code and Codex already sandbox the commands an agent runs. freihafen relies on that and adds what they lack:

- a Docker engine per project that is limited to what the agent itself may touch
- a port bridge, so the browser on the host reaches servers in containers and in Claude's sandbox
- a hook that keeps an agent's session tools away from other projects

The templates in `config/` turn the sandboxes on and connect the hooks.

## The engine

```
docker in the agent's sandbox
  -> router            one socket for all projects
  -> guard             one per project, checks the caller, starts Podman
  -> rootless Podman   in its own user, mount and network namespaces
```

When a session starts, a hook runs `freihafen engine up`. It starts the project's guard, the router and the port bridge as systemd user services. Podman itself starts with the first Docker request and stops after 30 seconds without a client or a running container. The guard stops when the project's last session ends.

Every agent uses the same `DOCKER_HOST`, because Codex can't set one per session. The router looks at which project the caller's sandbox can write and passes the connection to that project's guard, which checks the caller again. The guards' sockets are in a folder no sandbox can see. Your own terminal can use every engine and gets the one for its working folder.

### Isolation

The engine sees `/usr`, `/etc` and `/sys` read-only, its own storage, the project and [added folders](#added-folders). The rest of your home doesn't exist there, so mounting `~/.ssh` fails.

The mounts are made in an outer namespace, and Podman runs in an inner one. The kernel locks mounts that are inherited this way, so a container can't unmount them or make them writable, even with `--cap-add ALL`. `--privileged` containers need a writable `/sys` and don't start.

The engine has network access through pasta, but no route to the host's loopback. Only DNS is passed on, to the host's first IPv4 nameserver.

### Protected files

A container may do in the project what a sandboxed command may do, commits included. It can't write files that git, an editor or an agent on the host would run or obey:

- in `.git`: `hooks`, `config`, `config.worktree`, `worktrees`, `branches`, `remotes`, `objects/info/alternates`, `glab-cli` and `NOTES_MERGE_WORKTREE`
- `.claude`, `.codex`, `.agents`, `.vscode`, `.idea` and `.mcp.json`
- `.gitmodules`, `AGENTS.md`, `AGENTS.override.md`, `CLAUDE.md` and `CLAUDE.local.md`, once they have content

This also covers submodules and repositories up to three levels below the project, if they exist when the engine starts. `git worktree add` and `git sparse-checkout init` therefore fail in containers. A protected path that is a symlink stays writable, and the engine's log says so.

If one of these files is deleted or replaced on the host, its protection in the engine is lost. The guard notices within 5 seconds and restarts the engine, which stops running containers.

### Placeholders

A container could create a protected file that doesn't exist yet. The engine prevents this by mounting an empty placeholder read-only in its place.

The agents' sandboxes do the same for each command and delete their placeholders afterwards. If the engine had mounted one of those, it would have to restart. So a hook runs `freihafen engine hold` before each shell command and creates the placeholders first, and the sandbox leaves them alone. `freihafen engine release` removes them after the command, unless the engine is running.

Things to know:

- Aborted commands and sync clients such as Nextcloud can leave placeholders behind. freihafen removes them after a later command, or within about 5 minutes. An empty, untracked `.bashrc` or `.mcp.json` that you made in the project yourself is removed too.
- Nothing is removed for 10 seconds after a hold. If a command waits longer than that for your approval while the engine stops, a container it starts can be stopped again.
- Instruction files and `.gitmodules` get no placeholder, because the sandboxes would delete it after every command. So a container can create a new `CLAUDE.md`.
- `.codex` and `.agents` get one only if `/etc/codex/requirements.toml` uses freihafen.

### Added folders

Folders you add to a session (`/add-dir`, `--add-dir` or "Add folder") are available to containers too, with the same protection. The guard finds them by looking at which folders in your home the caller's sandbox can write.

They join when Podman next starts, so if it is already running, stop your containers and wait 30 seconds. The first Docker command after adding a folder can restart the engine once when it ends. Run `docker ps` before starting a container that should keep running.

An engine belongs to the project, so all its sessions share the added folders.

## Ports

Claude's sandbox and the engine have their own networks, which the browser on the host can't reach. The port bridge checks once a second which ports are open there and offers them on `127.0.0.1`, if they are in the [allowed ranges](../README.md#ports). The first sandbox or engine to use a port keeps it, and ports of host services are left alone.

Codex shares the host's network, so its own servers need no bridge.

Every local process and every website in your browser can reach a forwarded port.

## Sessions

The session tools of Claude Desktop and the thread tools of Codex can read and control the sessions of every project. A hook limits them to the session itself, the one that started it and the ones it started:

- Claude's session list shows only these. Searching all transcripts is refused.
- Codex's thread lists, automations and cloud threads are refused, because they can't be limited to a project.
- Claude can't start sessions in other folders, on other hosts or for other repositories.
- Claude can create scheduled tasks, but not list, run, change or delete them. It can't read cloud sessions or clean up worktrees either. These tools reach every project, so the template denies them.

If the check before a call crashes or times out, the call is refused.

## Settings for Claude Code

- `blockReadsOutsideWorkingDirectories` and `blockWritesOutsideWorkingDirectories` limit the file tools, in every permission mode.
- `allowUnsandboxedCommands: false` and `failIfUnavailable` make sure that no command runs outside the sandbox.
- `allowAllUnixSockets` is needed for Docker, because sockets can't be allowed one by one on Linux. `denyRead` therefore hides `/run` and most of `/tmp`, where other programs keep their sockets.
- `denyRead` also hides logs, core dumps, mail, `/boot` and saved Wi-Fi networks. So `journalctl` is empty in the sandbox, and you read the engine's log in your own terminal.

They belong in `~/.claude/settings.json`. A policy file in `/etc/claude-code` would by default switch off the settings that Claude Desktop passes to Claude Code.

## Settings for Codex

`requirements.toml` is enforced, and `config.toml` holds defaults. The profile `workspace-isolated` hides everything that it doesn't list.

- Codex never asks to leave the sandbox. Such requests are refused. Only MCP tools may ask, which the app's browser needs.
- Only the hooks in `/etc/codex` run.
- `/tmp` is hidden, and `~/.cache/codex-tmp` replaces it.
- Uploads and downloads in the app's browser are denied. Whether the app enforces this is untested.

## What holds and what doesn't

| An agent or container tries to | Result |
|---|---|
| read or write other projects or `~/.ssh` | refused |
| change existing git hooks, git config or agent settings | refused, in containers and in shell commands. The Claude template also denies most of these to the file tools |
| use another project's engine or the Podman API | refused |
| read, message or delete other projects' sessions | refused |
| reach the host's local ports from a container or Claude's sandbox | refused |

These gaps are known and accepted:

- Containers and Codex have full network access. Codex can also reach the host's local ports and abstract sockets such as X11.
- The browsers in the desktop apps run on the host. They can open every local port, and pages in them aren't limited by the sandbox's network filter.
- A repository that an agent creates below the project can have its own hooks. They run when you use git there.
- `/tmp/claude-<uid>` and `~/.cache/codex-tmp` are shared by all your projects.
- Claude's sandbox can read `/etc/machine-id`, public SSH host keys, MAC addresses and the names of files in `/tmp`. It can also reach the proxy sockets of other Claude sessions.
- `/etc/codex` applies to every user of the machine, but its paths point to your home. Use it only on machines you don't share.
- Hooks and MCP servers that you set up yourself run with your full rights.
