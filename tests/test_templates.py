"""The agent templates in config/ call what the code handles."""
import json
import re
import tomllib
from pathlib import Path

from freihafen import family, protect

CONFIG = Path(__file__).resolve().parents[1] / "config"
CLAUDE = json.loads((CONFIG / "claude/settings.json").read_text())
CODEX = tomllib.loads((CONFIG / "codex/requirements.toml").read_text())
CODEX_CONFIG = tomllib.loads((CONFIG / "codex/config.toml").read_text())
READ_DENIED = ("/var/lib/systemd/coredump", "/var/log", "/var/spool/mail", "/var/mail", "/boot",
               "/etc/NetworkManager")


def hooks(settings: dict, event: str) -> list[tuple[str, dict]]:
    return [(group.get("matcher", ""), h) for group in settings["hooks"].get(event, [])
            for h in group["hooks"]]


def matching(settings: dict, event: str, tool: str) -> list[str]:
    return [h["command"] for matcher, h in hooks(settings, event) if re.search(matcher, tool)]


def test_claude_hooks_cover_the_tools_family_handles():
    for tool in ("mcp__ccd_session_mgmt__delete_session", "mcp__ccd_sidebar__move_sessions",
                 "mcp__ccd_window__open_session_in", family.START, family.HANDOFF, "SendMessage"):
        assert any("family pre" in c for c in matching(CLAUDE, "PreToolUse", tool)), tool
    for tool in (family.LIST, family.START, family.HANDOFF):
        assert any("family post" in c for c in matching(CLAUDE, "PostToolUse", tool)), tool
    assert not matching(CLAUDE, "PreToolUse", "Read")


def test_claude_tools_that_reach_every_project_are_denied():
    deny = CLAUDE["permissions"]["deny"]
    for tool in ("list_scheduled_tasks", "list_task_runs", "run_scheduled_task",
                 "update_scheduled_task", "delete_scheduled_task"):
        assert f"mcp__scheduled-tasks__{tool}" in deny, tool
    for tool in ("get_storage_usage", "clean_up_worktrees", "discard_kept_worktree"):
        assert f"mcp__ccd_host__{tool}" in deny, tool
    assert "mcp__claude-code-remote__*" in deny and "RemoteTrigger" in deny


def test_claude_family_hook_blocks_when_it_fails():
    for matcher, h in hooks(CLAUDE, "PreToolUse"):
        if "family" in h["command"]:
            assert h["onFailure"] == "block"


def test_both_agents_hold_and_release_placeholders_around_shell_commands():
    for settings in (CLAUDE, CODEX):
        assert any("engine hold" in c for c in matching(settings, "PreToolUse", "Bash"))
        assert any("engine release" in c for c in matching(settings, "PostToolUse", "Bash"))
    for event, command in (("PreToolUse", "engine hold"), ("PostToolUse", "engine release")):
        assert any(command in c for c in matching(CLAUDE, event, "Monitor"))
        assert not any(command in c for c in matching(CLAUDE, event, "BashOutput"))
        assert any("engine up" in h["command"] for _, h in hooks(settings, "SessionStart"))
        assert any("engine end" in h["command"] for _, h in hooks(settings, "SessionEnd"))


def test_codex_hooks_cover_local_and_remote_thread_tools():
    for tool in ("mcp__codex_tui__read_thread", "mcp__codex_app__automation_update",
                 "codex_tuilist_threads", "mcp__cloud_threads__send_message"):
        assert any("family pre" in c for c in matching(CODEX, "PreToolUse", tool)), tool
    assert any("family permit" in c for c in matching(CODEX, "PermissionRequest",
                                                      "mcp__codex_tui__create_thread"))


def test_codex_blocks_on_failure_only_where_it_may():
    assert CODEX["allow_managed_hooks_only"] is True and CODEX["features"]["hooks"] is True
    for event in ("PreToolUse", "PermissionRequest"):
        for _, h in hooks(CODEX, event):
            if "family" in h["command"]:
                assert h["onFailure"] == "block"
    for event in ("SessionStart", "SessionEnd", "PostToolUse"):  # SessionEnd: a load error
        assert all("onFailure" not in h for _, h in hooks(CODEX, event))


def test_read_denials_are_in_both_templates():
    sandbox = CLAUDE["sandbox"]["filesystem"]
    deny = CLAUDE["permissions"]["deny"]
    for path in READ_DENIED:
        assert path in sandbox["denyRead"] and f"Read(/{path}/**)" in deny
    assert "/tmp/*" in sandbox["denyRead"] and "/tmp/claude-@UID@" in sandbox["allowRead"]
    assert CLAUDE["sandbox"]["network"]["allowAllUnixSockets"] is True
    fs = CODEX["permissions"]["workspace-isolated"]["filesystem"]
    assert fs["/etc/NetworkManager"] == "deny" and fs[":root"] == "deny"


def test_codex_protects_the_git_paths_the_engine_protects():
    roots = CODEX["permissions"]["workspace-isolated"]["filesystem"][":workspace_roots"]
    for rel in protect.GIT_PROTECTED:
        assert roots[f".git/{rel}"] == "read", rel
    for rel in protect.PROTECTED:
        assert roots[rel] == "read", rel


def test_codex_profile_leaves_tmp_out_instead_of_denying_it():
    # A deny on /tmp voids every read grant below it (codex-rs linux-sandbox
    # bwrap.rs), including the folder node_repl starts its kernel from.
    profile = CODEX["permissions"]["workspace-isolated"]
    assert "extends" not in profile
    fs = profile["filesystem"]
    assert ":slash_tmp" not in fs and "/tmp" not in fs
    assert fs[":root"] == "deny" and fs[":tmpdir"] == "write"


def test_both_agents_point_docker_at_the_router():
    codex = CODEX_CONFIG["shell_environment_policy"]["set"]
    assert codex["DOCKER_HOST"] == "unix://@HOME@/.local/state/freihafen/sock/router.sock"
    claude = CLAUDE["env"]
    for key in ("DOCKER_HOST", "CONTAINER_HOST", "DOCKER_BUILDKIT", "COMPOSE_BAKE"):
        assert claude[key] == codex[key], key


def test_codex_refuses_every_request_to_leave_the_sandbox():
    policy = CODEX_CONFIG["approval_policy"]
    assert CODEX["allowed_approval_policies"] == [policy]
    assert policy["granular"] == {"sandbox_approval": False, "rules": False, "skill_approval": False,
                                  "request_permissions": False, "mcp_elicitations": True}


def test_codex_allows_the_browser_servers_sandbox_check():
    # node_repl runs `codex sandbox -c default_permissions="node_repl"
    # -c permissions.node_repl={filesystem = {":root" = "read"}, network = {enabled = false}}`.
    assert CODEX["allowed_permission_profiles"]["node_repl"] is True
    assert "node_repl" not in CODEX["permissions"]
    profile = CODEX_CONFIG["permissions"]["node_repl"]
    assert profile["filesystem"] == {":root": "read"}
    assert profile["network"] == {"enabled": False}
