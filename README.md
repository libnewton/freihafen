# freihafen

freihafen lets coding agents use Docker without leaving the sandbox of Claude Code or Codex. Each project gets its own rootless Podman engine, which only that project's agents can use. The name is German for a free port, a fenced-off part of a harbour.

- Containers get the project folder, not the rest of your home
- Git hooks, git config and agent settings stay read-only
- Published ports open on `127.0.0.1`
- Other projects' containers and sessions are off limits

## How it works

Agents run `docker` as usual. The first command starts the project's engine, and it stops again when idle.

```
agent runs docker
  -> router     finds the project the sandbox belongs to
  -> guard      one per project, checks the caller, starts Podman
  -> Podman     isolated, stops after 30 s idle
```

freihafen only covers Docker, ports and session tools. What the agent itself may do is up to the sandbox of Claude Code or Codex, so that has to be on. The settings below take care of it.

| Part | Runs as |
|---|---|
| Router, guards, port bridge | systemd user services, no root |
| Start, stop and session checks | hooks in Claude Code or Codex |

The details are in [docs/design.md](docs/design.md).

## What it changes

Installing the tool only adds a command. It takes effect once you merge the settings.

| Where | What |
|---|---|
| `~/.local/bin/freihafen` | the command |
| `~/.claude/settings.json` | hooks and sandbox settings, which you merge yourself |
| `~/.config/systemd/user` | services, created by the first session |
| `~/.local/state/freihafen` | images, containers and volumes |
| `/etc/codex` | only for Codex, needs `sudo` |

The Claude Code settings apply to **all your projects**, so read [the template](config/claude/settings.json) first. It

- turns on the sandbox and auto mode
- blocks file access outside the project
- turns off some tools, such as Claude in Chrome and those that manage scheduled tasks

## Install

You need:

- Linux with systemd and cgroup v2
- Python 3.12 or later as `/usr/bin/python3`, and [uv](https://docs.astral.sh/uv/getting-started/installation/)
- the current version of Claude Code or Codex, older ones aren't supported
- a subuid and subgid range for your user, which `grep "^$USER:" /etc/subuid /etc/subgid` shows
- on Ubuntu, an AppArmor setting that allows unprivileged user namespaces, as for Claude Code's sandbox

Then:

1. Install the packages for your distribution. Only the `docker` client is used, so its daemon needn't run.

   ```bash
   # Fedora
   sudo dnf install podman passt bubblewrap socat docker-cli uv
   # Arch
   sudo pacman -S --needed podman passt bubblewrap socat docker uv
   # Debian 13, Ubuntu 26.04
   sudo apt install podman passt bubblewrap uidmap socat docker-cli
   ```

2. Install the tool from a clone of this repository:

   ```bash
   uv tool install .
   ```

3. Print the settings and merge them into `~/.claude/settings.json`:

   ```bash
   sed -e "s|@UID@|$(id -u)|g" -e "s|@HOME@|$HOME|g" config/claude/settings.json
   ```

4. Start a new session and ask Claude to run `docker run --rm hello-world`.

For a full check, use the prompt in [docs/testing.md](docs/testing.md).

### Codex

The settings for Codex go to `/etc/codex` and apply to every user of the machine. This command overwrites existing files there, so merge by hand if you have any:

```bash
mkdir -p ~/.cache/codex-tmp && sudo mkdir -p /etc/codex && for f in config requirements; do sed "s|@HOME@|$HOME|g" config/codex/$f.toml | sudo tee /etc/codex/$f.toml >/dev/null; done
```

- Hooks in `~/.codex` and in plugins stop running.
- `codex sandbox -- echo ok` must print `ok`. If it doesn't, Codex is probably installed somewhere other than `/usr` or `~/.npm-global`. Change that path in `requirements.toml`.

### Update

This stops running containers:

```bash
uv tool install --force . && systemctl --user try-restart 'freihafen-engine@*.service' freihafen-router.service freihafen-ports.service
```

### Uninstall

1. Remove the freihafen parts from `~/.claude/settings.json` and `/etc/codex`.
2. Run `freihafen engine rm PROJECT` for each project that `freihafen engine status` lists.
3. Remove the services, the remaining files and the tool:

   ```bash
   systemctl --user stop freihafen-clean.timer freihafen-router.service freihafen-ports.service
   rm -rf ~/.config/systemd/user/freihafen-* ~/.local/state/freihafen ~/.config/freihafen
   systemctl --user daemon-reload
   uv tool uninstall freihafen
   ```

## Commands

Everything runs by itself. These are for when you want to look or clean up:

| Command | What it does |
|---|---|
| `freihafen engine status` | list engines and forwarded ports |
| `freihafen engine env` | print `DOCKER_HOST` for your own shell |
| `freihafen engine down [PROJECT]` | stop a project's engine |
| `freihafen engine rm [PROJECT]` | also delete its images, containers and volumes |

## Ports

These ports reach the host: 3000–3099, 4173, 4200, 5000–5199, 8000–8099, 8443 and 8888.

To use others, put your own list in `~/.config/freihafen/ports`. It replaces the default, with one port or range per line, such as `8085` or `9000-9099`.

## Limits

- No `--privileged` containers
- Only the ports listed above reach the host
- Containers have full network access
- The desktop apps' browsers can open every local port, also those of other projects

The full list is in [What holds and what doesn't](docs/design.md#what-holds-and-what-doesnt).

## Development

Run the tests with `uv run pytest -q`.

## License

[MIT](LICENSE)
