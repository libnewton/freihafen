import json
import os

from freihafen import paths, sessions


def test_session_id_is_validated():
    assert sessions.session_id({"session_id": "abc-1_2"}) == "abc-1_2"
    assert sessions.session_id({"session_id": "../x"}) is None
    assert sessions.session_id({}) is None



def test_live_sessions_drop_dead_and_reused_pids(tmp_path):
    me = [os.getpid(), sessions.proc_stat(os.getpid())[2]]
    (tmp_path / "live").write_text(json.dumps({"process": me}))
    (tmp_path / "reused").write_text(json.dumps({"process": [os.getpid(), "1"]}))
    (tmp_path / "unknown").write_text(json.dumps({"process": None}))
    assert sessions.live_sessions(tmp_path) == 2
    assert sorted(p.name for p in tmp_path.iterdir()) == ["live", "unknown"]


def test_agent_pids_reads_every_project(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    me = [os.getpid(), sessions.proc_stat(os.getpid())[2]]
    marker = paths.state_dir() / "engines/abc/sessions/s1"
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"process": me}))
    assert sessions.agent_pids() == {os.getpid()}
