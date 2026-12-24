"""One server process can hold many sessions: OpenCode 2's service and Codex Desktop's app-server."""
import base64
import http.server
import json
import os
import threading

import pytest

import agent_exporter as ae
from test_agent_exporter import NOW, FakeProc, make_args


@pytest.fixture
def opencode(tmp_path):
    """A fake OpenCode 2 service. Set .active, .sessions, .permissions, .forms; .status breaks it."""
    class State:
        active, sessions, permissions, forms, status = {}, [], {}, {}, 200

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            want = "Basic " + base64.b64encode(b"opencode:pw").decode()
            code = State.status if self.headers.get("Authorization") == want else 401
            if path == "/api/session/active":
                data = State.active
            elif path == "/api/session":
                data = State.sessions
            else:
                sid, kind = path.split("/")[3:5]
                data = (State.permissions if kind == "permission" else State.forms).get(sid, [])
            self.send_response(code)
            self.end_headers()
            self.wfile.write(json.dumps({"data": data}).encode())

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    State.file = tmp_path / "service.json"
    State.file.write_text(json.dumps({"url": f"http://127.0.0.1:{srv.server_port}", "pid": 50, "password": "pw"}))
    yield State
    srv.shutdown()
    srv.server_close()


def oc(sid, title="t", idle_for=None, parent=None, **time_):
    t = {"created": (NOW - 9000) * 1000, "busy": (NOW - 600) * 1000, "updated": NOW * 1000, **time_}
    if idle_for is not None:
        t["idle"] = (NOW - idle_for) * 1000
    return {"id": sid, "title": title, "time": t, "location": {"directory": "/w"},
            **({"parentID": parent} if parent else {})}


def snap_of(tmp_path, opencode=None, **kw):
    if opencode:
        kw["opencode_service"] = str(opencode.file)
    return ae.snapshot(make_args(tmp_path, **kw), NOW, {})[0]


def test_opencode_service_sessions_count_one_by_one(tmp_path, opencode):
    fp = FakeProc(tmp_path / "proc")
    fp.add(50, ["/home/u/.opencode/bin/opencode", "serve", "--service"], rss_mb=400)
    fp.add(51, ["opencode", "run", "--title", "fix"], rss_mb=90)  # a client of session ses_a
    opencode.active = {"ses_a": {"type": "running"}, "ses_b": {"type": "running"}, "ses_kid": {"type": "running"}}
    opencode.sessions = [
        oc("ses_a", "fix #12: a/b test"), oc("ses_b"), oc("ses_kid", parent="ses_a"),
        oc("ses_done", "done one", idle_for=300),
        oc("ses_old", idle_for=3 * 86400), oc("ses_arch", idle_for=60, archived=NOW * 1000)]
    snap = snap_of(tmp_path, opencode)
    assert snap["status"] == {"working": 2, "needs_you": 0, "your_turn": 1, "stale": 0}
    assert snap["working_by_agent"]["opencode"] == 2
    assert snap["agents"]["opencode"]["memory_bytes"] == 490 * 1024 * 1024
    assert [(s["name"], s["seconds"]) for s in snap["your_turn"]] == [("done-one", 300)]
    assert "fix-12-a-b-test" in [s["name"] for s in snap["sessions"]]


def test_opencode_waiting_for_a_permission_or_a_form_needs_you(tmp_path, opencode):
    FakeProc(tmp_path / "proc").add(50, ["opencode", "serve"])
    opencode.active = {s: {"type": "running"} for s in ("ses_a", "ses_b", "ses_kid")}
    opencode.sessions = [oc("ses_a", "A"), oc("ses_b", "B"), oc("ses_kid", parent="ses_b")]
    opencode.forms = {"ses_a": [{"id": "f"}]}
    opencode.permissions = {"ses_kid": [{"id": "p"}]}  # a subagent's request blocks its main session
    snap = snap_of(tmp_path, opencode)
    assert {(s["name"], s["reason"]) for s in snap["needs_you"]} == {("A", "form"), ("B", "permission")}
    assert snap["status"]["working"] == 0


@pytest.mark.parametrize("breakage", ["error", "other-pid", "no-file"])
def test_unreadable_opencode_service_falls_back_to_processes(tmp_path, opencode, breakage):
    FakeProc(tmp_path / "proc").add(50, ["opencode", "serve"])
    if breakage == "error":
        opencode.status = 500
    elif breakage == "other-pid":
        opencode.file.write_text(opencode.file.read_text().replace('"pid": 50', '"pid": 999'))
    else:
        opencode.file.unlink()
    snap = snap_of(tmp_path, opencode)
    assert sum(snap["status"].values()) == 1


def rollout(home, name, events, *, source="vscode", age=0.0, cwd="/w/repo"):
    d = home / "sessions" / "2026" / "12" / "18"
    d.mkdir(parents=True, exist_ok=True)
    lines = [{"type": "session_meta", "payload": {"id": name, "source": source, "cwd": cwd}}]
    lines += [{"type": "event_msg", "payload": {"type": e}} for e in events]
    f = d / f"rollout-{name}.jsonl"
    f.write_text("".join(json.dumps(x) + "\n" for x in lines))
    os.utime(f, (NOW - age, NOW - age))
    return f


def test_codex_app_server_threads_count_one_by_one(tmp_path):
    home = tmp_path / "codex-app"
    FakeProc(tmp_path / "proc").add(60, ["/x/bin/codex", "-c", "a=b", "app-server"], env={"CODEX_HOME": str(home)})
    rollout(home, "busy", ["task_started", "task_complete", "task_started", "token_count"], age=100, cwd="/w/busy")
    rollout(home, "done", ["task_started", "task_complete"], age=500, cwd="/w/done")
    rollout(home, "stopped", ["task_started", "turn_aborted"], age=700, cwd="/w/stopped")
    rollout(home, "hung", ["task_started"], age=7200, cwd="/w/hung")
    rollout(home, "old", ["task_started", "task_complete"], age=3 * 86400)
    rollout(home, "kid", ["task_started"], source={"subagent": {}})
    snap = snap_of(tmp_path)
    assert snap["status"] == {"working": 1, "needs_you": 0, "your_turn": 3, "stale": 0}
    assert snap["working_by_agent"]["codex"] == 1
    assert [s["name"] for s in snap["your_turn"]] == ["hung", "stopped", "done"]


def test_codex_turn_marker_far_from_the_end_still_counts_as_working(tmp_path):
    home = tmp_path / "codex-app"
    FakeProc(tmp_path / "proc").add(60, ["codex", "app-server"], env={"CODEX_HOME": str(home)})
    f = rollout(home, "long", ["task_complete", "task_started"])
    with open(f, "a") as out:
        out.write((json.dumps({"type": "response_item", "payload": {"text": "x" * 1000}}) + "\n") * 600)
    os.utime(f, (NOW - 5, NOW - 5))
    assert snap_of(tmp_path)["status"]["working"] == 1


@pytest.mark.parametrize("argv", [["codex", "-c", "x=y", "exec", "do it"], ["opencode", "run", "do it"]])
def test_a_one_shot_run_works_until_it_exits(tmp_path, argv):
    """It waits on the model without using CPU, and it can never be your turn."""
    FakeProc(tmp_path / "proc").add(70, argv, age=900)
    assert snap_of(tmp_path)["status"] == {"working": 1, "needs_you": 0, "your_turn": 0, "stale": 0}


def test_working_series_by_agent(tmp_path):
    FakeProc(tmp_path / "proc").add(70, ["codex", "exec", "x"])
    text = ae.render_prom(snap_of(tmp_path, agents=("claude", "codex", "opencode")))
    assert 'agent_working_sessions{agent="codex"} 1\n' in text
    assert 'agent_working_sessions{agent="claude"} 0\n' in text
    assert 'agent_working_sessions{agent="opencode"} 0\n' in text


@pytest.mark.parametrize("uids", ["{other} {me} {me} {me}", "{other} {other} {other} {other}", None])
def test_another_users_codex_home_is_never_read(tmp_path, uids):
    """With --all-users as root, that user picks CODEX_HOME, so it could point at any file.
    A setuid program that user started has our effective uid and still carries their real one."""
    home = tmp_path / "codex-app"
    FakeProc(tmp_path / "proc").add(60, ["codex", "app-server"], env={"CODEX_HOME": str(home)})
    rollout(home, "done", ["task_complete"], age=100, cwd="/w/secret")
    status = tmp_path / "proc" / "60" / "status"
    if uids:
        status.write_text("Uid:\t" + uids.format(me=os.getuid(), other=os.getuid() + 1).replace(" ", "\t") + "\n")
    else:
        status.unlink()
    snap = snap_of(tmp_path, all_users=True)
    assert sum(snap["status"].values()) == 1  # the process still counts
    assert "secret" not in ae.render_prom(snap)


def test_bad_codex_files_neither_break_the_run_nor_the_output(tmp_path):
    home = tmp_path / "codex-app"
    FakeProc(tmp_path / "proc").add(60, ["codex", "app-server"], env={"CODEX_HOME": str(home)})
    rollout(home, 'a"} 1\nx', ["task_complete"], age=100, cwd=None).rename(home / "sessions" / "evil.jsonl")
    rollout(home, "good", ["task_complete"], age=100, cwd="/w/good")
    (home / "sessions" / "deep.jsonl").write_text("[" * 200_000)
    os.utime(home / "sessions" / "deep.jsonl", (NOW - 9, NOW - 9))
    assert [s["name"] for s in snap_of(tmp_path)["your_turn"]] == ["good"]


def test_opencode_session_with_a_bad_id_is_skipped(tmp_path, opencode):
    FakeProc(tmp_path / "proc").add(50, ["opencode", "serve"])
    opencode.sessions = [oc('x"} 1\ny', "", idle_for=60), oc("ses_ok", "fine", idle_for=60)]
    assert [s["name"] for s in snap_of(tmp_path, opencode)["your_turn"]] == ["fine"]


def test_root_never_reads_codex_session_files(tmp_path, monkeypatch):
    """A root process can still carry a CODEX_HOME that another user chose, through sudo for example."""
    home = tmp_path / "codex-app"
    FakeProc(tmp_path / "proc").add(60, ["codex", "app-server"], env={"CODEX_HOME": str(home)})
    (tmp_path / "proc" / "60" / "status").write_text("Uid:\t0\t0\t0\t0\n")
    rollout(home, "done", ["task_complete"], age=100, cwd="/w/secret")
    monkeypatch.setattr(ae.os, "getuid", lambda: 0)
    monkeypatch.setattr(ae.os, "geteuid", lambda: 0)
    snap = snap_of(tmp_path, all_users=True)
    assert sum(snap["status"].values()) == 1  # the process still counts
    assert "secret" not in ae.render_prom(snap)
