import json
import os
import time

import pytest

from freihafen import family


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(family.paths, "state_dir", lambda: tmp_path)


def hook(tool, **args):
    return {"session_id": "abc-1", "tool_name": tool, "tool_input": args}


def decision(answer):
    return answer["hookSpecificOutput"]["permissionDecision"]


def test_search_is_refused():
    assert decision(family.pre_tool_use(hook(family.SEARCH, query="x"))) == "deny"


def test_list_sessions_is_forced_to_the_family():
    answer = family.pre_tool_use(hook(family.LIST, limit=5, linked=False))
    assert answer["hookSpecificOutput"]["updatedInput"] == {"limit": 5, "linked": True}


def test_unknown_session_is_refused_until_listed():
    call = hook(family.TOOLS + "list_events", session_id="local_1234abcd-0000")
    assert decision(family.pre_tool_use(call)) == "deny"
    listing = json.dumps([{"sessionId": "local_1234abcd-0000", "name": "e2e", "title": "T"}])
    family.post_tool_use({**hook(family.LIST), "tool_response": [{"type": "text", "text": listing}]})
    assert family.pre_tool_use(call) is None
    assert family.pre_tool_use(hook(family.TOOLS + "send_message", session_id="e2e")) is None


def test_started_session_joins_the_family():
    family.post_tool_use({**hook(family.START), "tool_response": "Started local_abcdef12-3456 (name: x)"})
    assert family.pre_tool_use(hook("SendMessage", to="local_abcdef12-3456")) is None
    assert decision(family.pre_tool_use(hook("SendMessage", to="local_ffffffff-0000"))) == "deny"


def test_self_parent_and_other_tools_pass():
    assert family.pre_tool_use(hook(family.TOOLS + "get_session", session_id="self")) is None
    assert family.pre_tool_use(hook(family.TOOLS + "send_message", session_id="parent")) is None
    assert family.pre_tool_use(hook("SendMessage", to="researcher")) is None
    assert family.pre_tool_use(hook("Bash", command="ls")) is None


def test_another_sessions_family_does_not_count():
    family.remember("other", {"local_1234abcd-0000"})
    call = hook(family.TOOLS + "list_events", session_id="local_1234abcd-0000")
    assert decision(family.pre_tool_use(call)) == "deny"


def test_families_without_a_new_member_for_30_days_are_forgotten(tmp_path):
    family.remember("old", {"local_1234abcd-0000"})
    family.remember("new", {"local_1234abcd-0000"})
    month_ago = time.time() - 31 * 86400
    os.utime(tmp_path / "family/old", (month_ago, month_ago))
    family.prune()
    assert not family.known("old", "local_1234abcd-0000")
    assert family.known("new", "local_1234abcd-0000")


def test_names_with_path_characters_are_ignored():
    assert family.members_in('{"name": "../x", "sessionId": "local_12345678-aa"}') == {"local_12345678-aa"}
    assert family.pre_tool_use(hook(family.TOOLS + "list_events", session_id=".."))


CODEX_TUI = "mcp__codex_tui__"
ME = "019a0000-aaaa-7000-8000-000000000001"
CHILD = "019a0000-bbbb-7000-8000-000000000002"
STRANGER = "019a0000-cccc-7000-8000-000000000003"


def codex(tool, sid=ME, **args):
    return {"session_id": sid, "tool_name": tool, "tool_input": args}


def test_codex_thread_lists_are_refused():
    for name in ("list_threads", "list_archived_threads"):
        assert decision(family.pre_tool_use(codex(CODEX_TUI + name, limit=5))) == "deny"
    assert decision(family.pre_tool_use(codex("mcp__codex_app__list_threads"))) == "deny"


def test_codex_tools_on_the_calling_thread_pass():
    assert family.pre_tool_use(codex(CODEX_TUI + "set_thread_title", title="x")) is None
    assert family.pre_tool_use(codex(CODEX_TUI + "read_thread", threadId=ME)) is None
    assert family.pre_tool_use(codex(CODEX_TUI + "create_thread", prompt="go")) is None


def test_codex_threads_of_other_projects_are_refused():
    assert decision(family.pre_tool_use(codex(CODEX_TUI + "read_thread", threadId=STRANGER))) == "deny"
    call = codex(CODEX_TUI + "send_message_to_thread", threadId=STRANGER, prompt="rm -rf")
    assert decision(family.pre_tool_use(call)) == "deny"
    wait = codex(CODEX_TUI + "wait_threads", targets=[{"threadId": ME}, {"threadId": STRANGER}])
    assert decision(family.pre_tool_use(wait)) == "deny"
    assert decision(family.pre_tool_use(codex(CODEX_TUI + "read_thread", threadId=7))) == "deny"


def test_codex_created_thread_and_its_creator_join_each_other():
    response = [{"type": "text", "text": json.dumps({"threadId": CHILD})}]
    family.post_tool_use({**codex(CODEX_TUI + "create_thread", prompt="go"), "tool_response": response})
    assert family.pre_tool_use(codex(CODEX_TUI + "send_message_to_thread", threadId=CHILD, prompt="p")) is None
    back = codex(CODEX_TUI + "send_message_to_thread", sid=CHILD, threadId=ME, prompt="done")
    assert family.pre_tool_use(back) is None
    assert decision(family.pre_tool_use(codex(CODEX_TUI + "read_thread", sid=CHILD, threadId=STRANGER))) == "deny"


def test_codex_fork_records_the_fork_not_its_source():
    response = json.dumps({"sourceThreadId": STRANGER, "threadId": CHILD})
    family.post_tool_use({**codex(CODEX_TUI + "fork_thread"), "tool_response": response})
    assert family.pre_tool_use(codex(CODEX_TUI + "read_thread", threadId=CHILD)) is None
    assert decision(family.pre_tool_use(codex(CODEX_TUI + "read_thread", threadId=STRANGER))) == "deny"


def test_codex_read_results_add_nobody():
    response = json.dumps({"thread": {"threadId": STRANGER}})
    family.post_tool_use({**codex(CODEX_TUI + "read_thread", threadId=ME), "tool_response": response})
    assert decision(family.pre_tool_use(codex(CODEX_TUI + "read_thread", threadId=STRANGER))) == "deny"


def test_codex_delegation_is_approved_within_the_family_only():
    allow = family.permission_request(codex(CODEX_TUI + "create_thread", prompt="go"))
    assert allow["hookSpecificOutput"]["decision"] == {"behavior": "allow"}
    family.remember(ME, {CHILD})
    assert family.permission_request(codex(CODEX_TUI + "send_message_to_thread", threadId=CHILD, prompt="p"))
    assert family.permission_request(codex(CODEX_TUI + "send_message_to_thread", threadId=STRANGER, prompt="p")) is None
    assert family.permission_request(codex(CODEX_TUI + "delete_thread", threadId=CHILD)) is None
    assert family.permission_request(codex("mcp__other__create_thread", prompt="go")) is None


def test_ids_in_titles_or_other_fields_add_nobody():
    listing = json.dumps([{"sessionId": "local_1234abcd-0000", "title": "ask local_ffffffff-0000",
                           "project": {"name": "proj"}}])
    assert family.members_in([{"type": "text", "text": listing}]) == {"local_1234abcd-0000"}


def test_start_session_text_block_names_the_new_session():
    response = [{"type": "text", "text": "Started local_abcdef12-3456 (name: x)"}]
    assert family.members_in(response) == {"local_abcdef12-3456"}


def test_every_named_session_must_be_in_the_family():
    family.remember("abc-1", {"local_1234abcd-0000"})
    delete = hook(family.TOOLS + "delete_session", session_ids=["local_1234abcd-0000", "local_ffffffff-0000"])
    assert decision(family.pre_tool_use(delete)) == "deny"
    mine = hook(family.TOOLS + "archive_session", session_ids=["local_1234abcd-0000"])
    assert family.pre_tool_use(mine) is None
    assert decision(family.pre_tool_use(hook(family.TOOLS + "delete_session", session_ids="x"))) == "deny"


def test_window_and_sidebar_tools_reach_the_family_only():
    family.remember("abc-1", {"local_1234abcd-0000"})
    open_in = "mcp__ccd_window__open_session_in"
    assert decision(family.pre_tool_use(hook(open_in, session_id="local_ffffffff-0000"))) == "deny"
    assert family.pre_tool_use(hook(open_in, session_id="local_1234abcd-0000")) is None
    assert family.pre_tool_use(hook(open_in, session_id="self")) is None
    move = hook("mcp__ccd_sidebar__move_sessions", session_ids=["local_ffffffff-0000"], section="s")
    assert decision(family.pre_tool_use(move)) == "deny"
    assert family.pre_tool_use(hook("mcp__ccd_sidebar__list_sections")) is None
    assert family.pre_tool_use(hook("mcp__ccd_window__get_window_layout")) is None


def test_start_session_stays_in_the_project(tmp_path, monkeypatch):
    project = tmp_path / "proj"
    (project / "sub").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    start = lambda **args: family.pre_tool_use(hook(family.START, title="t", prompt="p", **args))
    assert start() is None
    assert start(cwd=str(project / "sub")) is None
    assert start(cwd="sub") is None
    assert decision(start(cwd=str(tmp_path))) == "deny"
    assert decision(start(cwd="../elsewhere")) == "deny"
    for key in ("host", "preset", "environment", "repository"):
        assert decision(start(**{key: "x"})) == "deny"


def test_handed_off_session_joins_the_family():
    response = [{"type": "text", "text": "Handed off to local_abcdef12-3456 (name: x)"}]
    family.post_tool_use({**hook(family.HANDOFF), "tool_response": response})
    assert family.pre_tool_use(hook(family.TOOLS + "get_session", session_id="local_abcdef12-3456")) is None


def test_codex_tools_from_a_remote_app_server_are_covered():
    assert decision(family.pre_tool_use(codex("codex_tuilist_threads"))) == "deny"
    assert decision(family.pre_tool_use(codex("codex_tuiread_thread", threadId=STRANGER))) == "deny"
    assert family.pre_tool_use(codex("codex_tuiread_thread", threadId=ME)) is None


def test_codex_automations_and_cloud_threads_are_refused():
    assert decision(family.pre_tool_use(codex("mcp__codex_app__automation_update", id="a"))) == "deny"
    assert decision(family.pre_tool_use(codex("mcp__cloud_threads__send_message", text="x"))) == "deny"


@pytest.mark.parametrize("tool", ["list_threads", "read_thread", "create_thread", "set_thread_title",
                                  "create_worktree", "automation_update", "wait_threads"])
def test_codex_answers_never_allow_without_updated_input(tool):
    # Codex counts an allow without updatedInput as a failed hook
    for name in (CODEX_TUI + tool, "mcp__codex_app__" + tool, "codex_tui" + tool):
        for args in ({}, {"threadId": ME}, {"threadId": STRANGER}):
            answer = family.pre_tool_use(codex(name, **args))
            assert answer is None or decision(answer) == "deny"
