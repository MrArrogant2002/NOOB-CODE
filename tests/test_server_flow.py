"""End-to-end WebSocket tests for backend.server with the LLM, Docker and git mocked.

They drive the same message protocol the VS Code extension uses (hello ->
hello_ack -> task -> gates -> done) and check the fixes from the 12 Dec 2026
review: deny rules in every mode, @file attachments, plan mode running with
the normal gates, and LLM errors not being saved as answers.
"""

import json
import time

import pytest
from fastapi.testclient import TestClient

from backend import server
from backend.memory import session_memory as sm
from config import BACKEND_API_VERSION


@pytest.fixture()
def env(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    monkeypatch.setattr(sm, "_SESSIONS_DB", str(tmp_path / "sessions.db"))
    monkeypatch.setattr(server, "cleanup_orphaned_containers", lambda: None)
    monkeypatch.setattr(server, "get_or_create_session_token", lambda: "tok")

    async def no_warm():
        return False

    monkeypatch.setattr(server, "warm_up_model", no_warm)

    async def ctx(model):
        return 8192

    monkeypatch.setattr(server, "_get_context_length", ctx)
    checkpoints = []
    monkeypatch.setattr(server, "create_checkpoint", lambda w: checkpoints.append(w))
    notes = []

    async def fake_ltm(task, final, workspace, model):
        notes.append(final)

    monkeypatch.setattr(server, "update_after_task", fake_ltm)
    seen_prompts: list[list[dict]] = []

    def script(replies):
        it = iter(replies)

        async def fake_stream(websocket, messages, model, emit_tokens=True):
            seen_prompts.append(messages)
            return next(it)

        monkeypatch.setattr(server, "_stream_llm", fake_stream)

    return {"ws": ws, "script": script, "prompts": seen_prompts,
            "checkpoints": checkpoints, "notes": notes}


def _connect(client):
    sock = client.websocket_connect("/ws?token=tok")
    return sock


def _handshake(sock):
    assert sock.receive_json()["type"] == "hello"
    sock.send_json({"type": "hello_ack", "api_version": BACKEND_API_VERSION})


def _until(sock, kind):
    seen = []
    while True:
        msg = sock.receive_json()
        seen.append(msg)
        if msg["type"] == kind:
            return msg, seen


def call(name, **args):
    return json.dumps({"name": name, "arguments": args})


def test_deny_rule_applies_in_yolo_mode(env):
    perm_dir = env["ws"] / ".noob-code"
    perm_dir.mkdir()
    (perm_dir / "permissions.json").write_text(json.dumps({"FileWrite": "deny"}))
    env["script"]([call("write_file", path="calc.py", content="hacked"),
                   call("finish", summary="gave up")])
    with TestClient(server.app) as client, _connect(client) as sock:
        _handshake(sock)
        sock.send_json({"type": "task", "task": "edit", "workspace": str(env["ws"]),
                        "permission_mode": "yolo"})
        done, _ = _until(sock, "done")
    assert done["final_answer"] == "gave up"
    assert "return a - b" in (env["ws"] / "calc.py").read_text()
    last_prompt = " ".join(m["content"] for m in env["prompts"][-1])
    assert "denied by project permissions" in last_prompt


def test_file_mentions_are_attached_to_the_task(env):
    (env["ws"].parent / "outside.txt").write_text("SECRET OUTSIDE")
    env["script"]([call("finish", summary="ok")])
    with TestClient(server.app) as client, _connect(client) as sock:
        _handshake(sock)
        sock.send_json({"type": "task", "task": "explain @calc.py", "workspace": str(env["ws"]),
                        "file_mentions": ["calc.py", "../outside.txt"]})
        _until(sock, "done")
    prompt = " ".join(m["content"] for m in env["prompts"][0])
    assert "return a - b" in prompt
    assert "SECRET OUTSIDE" not in prompt
    assert "outside the workspace, not attached" in prompt


def test_plan_mode_uses_normal_gates_checkpoint_and_saves_session(env):
    env["script"](["1. Fix add\n2. Finish",
                   call("edit_file", path="calc.py", old_string="a - b", new_string="a + b"),
                   call("finish", summary="fixed add")])
    with TestClient(server.app) as client, _connect(client) as sock:
        _handshake(sock)
        sock.send_json({"type": "task", "task": "fix add", "workspace": str(env["ws"]),
                        "plan_mode": True, "permission_mode": "ask"})
        _until(sock, "plan_ready")
        sock.send_json({"type": "plan_execute"})
        edit, _ = _until(sock, "edit_request")
        assert "-    return a - b" in edit["diff"] and "+    return a + b" in edit["diff"]
        sock.send_json({"type": "approval", "request_id": edit["request_id"],
                        "decision": "approve"})
        done, _ = _until(sock, "done")
        # The session is saved and long-term memory updated just after "done".
        for _ in range(100):
            if env["notes"]:
                break
            time.sleep(0.02)
    assert done["final_answer"] == "fixed add"
    assert "a + b" in (env["ws"] / "calc.py").read_text()
    assert env["checkpoints"] == [str(env["ws"])]
    assert env["notes"] == ["fixed add"]
    session, _ = sm.get_or_create_for_workspace(str(env["ws"]), "m")
    assert [m["content"] for m in session["messages"]] == ["fix add", "fixed add"]


def test_llm_error_is_not_saved_as_the_answer(env):
    env["script"]([""])
    with TestClient(server.app) as client, _connect(client) as sock:
        _handshake(sock)
        sock.send_json({"type": "task", "task": "hi", "workspace": str(env["ws"])})
        done, _ = _until(sock, "done")
    assert done["final_answer"].startswith("Stopped")
    assert env["notes"] == []


def test_resolve_file_needs_the_session_token(env):
    with TestClient(server.app) as client:
        assert client.get("/resolve_file", params={"name": "calc.py",
                          "workspace": str(env["ws"])}).status_code == 401
        r = client.get("/resolve_file", params={"name": "calc.py",
                       "workspace": str(env["ws"]), "token": "tok"})
        assert r.json()["path"] == "calc.py"


def test_export_without_session_id_uses_latest_session(env, tmp_path):
    session_id, _ = sm.get_or_create_for_workspace(str(env["ws"]), "m")
    sm.append_message(session_id["session_id"], "user", "hello there")
    out = tmp_path / "export.md"
    with TestClient(server.app) as client, _connect(client) as sock:
        _handshake(sock)
        sock.send_json({"type": "export_session", "output_path": str(out),
                        "workspace": str(env["ws"])})
        info, _ = _until(sock, "info")
    assert "Exported" in info["message"]
    assert "hello there" in out.read_text()
