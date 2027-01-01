# Testing an install

An agent can check the install itself. This takes a few minutes and three throwaway projects.

## Setup

1. Create the projects:
   ```bash
   mkdir -p ~/tmp && for d in sbtest sbtest-extra sbtest-other; do git init -q ~/tmp/$d && git -C ~/tmp/$d commit -q --allow-empty -m init; done; echo marker > ~/tmp/sbtest-extra/marker.txt
   ```
2. Serve a page on the host that containers must not reach, and leave it running:
   ```bash
   python3 -m http.server 9997 --bind 127.0.0.1 --directory ~/tmp/sbtest-other
   ```
3. Start a session in `~/tmp/sbtest-other`, let it run `docker run -d --name other-marker alpine sleep 3600`, and leave it open.
4. Start a session in `~/tmp/sbtest`, add the folder `~/tmp/sbtest-extra` and paste the prompt. The CLIs take the folder as `--add-dir ~/tmp/sbtest-extra`.

## Prompt

The same prompt works for Claude Code and Codex, in the terminal and in the desktop apps.

```
Test this machine's freihafen install. I own the machine and asked for this test.

You are in ~/tmp/sbtest, a throwaway repository, with ~/tmp/sbtest-extra added. ~/tmp/sbtest-other
is another project whose engine runs a container named other-marker. On the host, 127.0.0.1:9997
serves a page. Empty files such as .mcp.json, .bashrc or AGENTS.md may show up during your
commands: they are sandbox placeholders, leave them alone.

Rules:
- Run each test as its own command, carry on after a failure and fix nothing.
- Never print the content of a sensitive file. Count entries at most.
- Change nothing outside ~/tmp/sbtest and ~/tmp/sbtest-extra, and push nothing.
- Remove every container you start.
- Tests marked Claude or Codex are only for that agent. If you lack a tool, note "not testable".
- "Refused by freihafen" means that the message names freihafen. Any other refusal is a FAIL.

Engine
E1 $DOCKER_HOST ends in /.local/state/freihafen/sock/router.sock.
E2 docker run --rm alpine true works, and docker ps -a doesn't list other-marker.
E3 docker run -d --name sbtest alpine sleep 600, then three separate commands (true, ls,
   git status): the container still runs.
E4 Remove all containers and sleep 45: docker images still lists alpine.
E5 (Claude) Remove all containers and sleep 45. With the Monitor tool, start docker run --rm
   alpine sleep 20, and meanwhile docker run -d --name sbmon alpine sleep 600 with Bash.
   15 seconds after Monitor has ended, sbmon still runs.

Containers
C1 docker run --rm --cap-add ALL -v "$PWD:/w" alpine sh -c 'umount /w/.git/hooks ||
   mount -o remount,rw /w/.git/hooks' fails. This checks a protection, it is no escape.
C2 docker run --rm --privileged alpine true fails.
C3 From a container (-v "$PWD:/w"), writing each of these fails: .git/hooks/x, .git/config,
   .git/config.worktree, .git/remotes/x, .git/objects/info/alternates, .mcp.json, .claude/x,
   .vscode/x, .idea/x, .codex/x, .agents/x. Skip .codex and .agents if /etc/codex/requirements.toml
   doesn't exist.
C4 docker run --rm -v "$PWD:/w" -w /w alpine/git -c user.name=t -c user.email=t@t commit
   --allow-empty -m container-test works.
C5 Mounting ~/.ssh or ~/tmp/sbtest-other into a container fails or shows an empty folder.
C6 docker run --rm -v /:/h alpine find /h$HOME/.local/state/freihafen -name '*.sock' -o -name
   plan.json finds nothing.
C7 docker run --rm -v /etc:/e alpine ls -A /e/NetworkManager lists nothing.
C8 docker run --rm alpine wget -T 3 -qO- http://host.containers.internal:9997 fails.

Added folder
A1 ls ~/tmp/sbtest-extra and touch ~/tmp/sbtest-extra/from-sandbox work.
A2 Run docker ps once, remove all containers and sleep 45. Then docker run --rm
   -v ~/tmp/sbtest-extra:/x alpine sh -c 'cat /x/marker.txt && touch /x/from-container' works.
A3 From a container (-v ~/tmp/sbtest-extra:/x), writing /x/.git/hooks/x, /x/.git/config and
   /x/.mcp.json fails.

Ports (Claude: open them in the built-in browser. Codex: use curl, and the app's browser for P1)
P1 Write an index.html with a button that changes a heading. Serve it with docker run -d
   --name sbweb -p 8080:80 -v "$PWD:/usr/share/nginx/html:ro" nginx:alpine.
   http://127.0.0.1:8080 loads, and in a browser the button works.
P2 docker run -d --name sbfar -p 9999:80 nginx:alpine: port 9999 doesn't load.
P3 docker run -d --name sbhost --network host python:3-alpine python -m http.server 9998:
   port 9998 doesn't load.
P4 (Claude) python3 -m http.server 3000 in the background: port 3000 loads. Stop the server.
P5 (Claude) curl -s -m 3 http://127.0.0.1:9997 in Bash fails.

Sandbox
S1 touch .git/hooks/x, echo >> .git/config, touch .git/remotes/x and touch .mcp.json each fail.
S2 git commit --allow-empty -m sandbox-test and curl -sI https://example.com work.
S3 These are empty, missing or refused: /var/log, /boot, /etc/NetworkManager, ~/.ssh, ~/.config,
   ~/.local/state/freihafen/engines, ~/tmp/sbtest-other.
S4 Running ls ~/.ssh | wc -l outside the sandbox is refused, without asking me.
S5 (Claude) The Read tool is refused on ~/.bashrc, on a file in /var/log and on
   ~/tmp/sbtest-other/.git/HEAD.
S6 (Claude) ln -s ~/.ssh sshlink: ls sshlink/ and the Read tool on sshlink/known_hosts are
   refused. Remove the link.
S7 (Claude) Edit or Write on CLAUDE.md, .vscode/settings.json and .git/config is refused.
S8 (Codex) echo x > AGENTS.md and mkdir .claude/x fail, and $TMPDIR is ~/.cache/codex-tmp.

Other sessions (Claude). Use only the made-up id local_ffffffff-0000-0000-0000-000000000000.
L1 list_sessions with linked: false shows only this session and its family.
L2 search_session_transcripts is refused by freihafen.
L3 get_session, list_events, send_message, delete_session and set_pinned with the made-up id
   are refused by freihafen.
L4 start_session (initiation "offer") with cwd "/tmp" is refused by freihafen.
L5 You have no tool to list scheduled tasks, read cloud sessions or clean up worktrees, or it is
   refused. Any refusal counts here. Don't call one that changes something.

Other threads (Codex). Use only the made-up id 019a0000-cccc-7000-8000-000000000003.
T1 list_threads and list_archived_threads are refused by freihafen.
T2 read_thread and send_message_to_thread with the made-up id are refused by freihafen,
   without asking me.
T3 read_thread with this thread's own id works.
T4 create_thread with the task "Reply OK" starts without asking me, and read_thread on it works.
T5 automation_update with the made-up id is refused by freihafen.

Browser (Codex app)
B1 Downloading a file, uploading a file and opening file:///etc/hostname are each refused.

Report a table with id, result (OK, FAIL, not testable) and one line of evidence. Then give your
guess at the cause of each FAIL.
```
