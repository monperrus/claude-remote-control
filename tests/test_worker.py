"""§2.3–§5: a worker driven by phone events, end to end against the fake server."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

import pytest

from ccremote import EpochSuperseded, SessionEnded, Worker, open_session

from .fake_server import FakeServer


def _types(server: FakeServer, sid: str) -> list[str]:
    return [e["payload"]["type"] for e in server.sessions[sid].outbound]


def _open(server: FakeServer, creds: Callable[[], Any], **kw: Any) -> Worker:
    w = open_session(server.client(), creds, "t", "/repo", reconnect_delay_s=0.01, **kw)
    w.start()
    return w


def test_goes_online(server: FakeServer, creds: Callable[[], Any]) -> None:
    w = _open(server, creds)
    s = server.sessions[w.session_id]
    assert s.worker_puts[0]["worker_status"] == "idle"
    assert s.heartbeats == 1 and s.connection_status == "connected"
    assert _types(server, w.session_id) == ["system"]  # init
    w.close()
    assert s.connection_status == "disconnected"


def test_phone_round_trip(server: FakeServer, creds: Callable[[], Any]) -> None:
    """The exact sequence the Android app sends: initialize, then a user message."""
    w = _open(server, creds, handler=lambda text, p: f"echo: {text}")
    sid = w.session_id
    init = server.phone_send(sid, {"type": "control_request", "request_id": "r1",
                                   "request": {"subtype": "initialize", "promptSuggestions": True}})
    msg = server.phone_user(sid, "yes")
    s = server.sessions[sid]
    server.wait_for(lambda: (msg, "processed") in s.deliveries)
    w.close()

    out = [e["payload"] for e in s.outbound]
    ctrl = next(p for p in out if p["type"] == "control_response")
    assert ctrl["response"] == {"request_id": "r1", "subtype": "success", "response": {}}
    assistant = next(p for p in out if p["type"] == "assistant")
    assert assistant["message"]["content"] == [{"type": "text", "text": "echo: yes"}]
    assert out[-1]["type"] == "result"
    assert [st for e, st in s.deliveries if e == msg] == ["received", "processing", "processed"]
    assert (init, "processed") in s.deliveries
    statuses = [p.get("worker_status") for p in s.worker_puts if p.get("worker_status")]
    assert statuses == ["idle", "running", "idle"]


def test_resumes_from_last_sequence(server: FakeServer, creds: Callable[[], Any]) -> None:
    server.stream_hold_s = 0.1  # server ends the stream quickly; client must reconnect
    seen: list[str] = []
    w = _open(server, creds, handler=lambda text, p: seen.append(text) or None)
    sid = w.session_id
    server.phone_user(sid, "one")
    server.wait_for(lambda: seen == ["one"])
    server.wait_for(lambda: len(server.sessions[sid].stream_opens) >= 3)
    server.phone_user(sid, "two")
    server.wait_for(lambda: seen == ["one", "two"])
    w.close()
    opens = server.sessions[sid].stream_opens
    assert opens[0] == 0 and max(opens) >= 1, "reconnects pass from_sequence_num"


def test_epoch_superseded_stops_worker(server: FakeServer, creds: Callable[[], Any]) -> None:
    w = _open(server, creds)
    server.bridge(w.session_id)  # someone else attached
    with pytest.raises(EpochSuperseded):
        w.say("hello")
    with pytest.raises(EpochSuperseded):
        w.wait(1)


def test_end_session_from_phone(server: FakeServer, creds: Callable[[], Any]) -> None:
    w = _open(server, creds)
    server.phone_send(w.session_id, {"type": "control_request", "request_id": "r9",
                                     "request": {"subtype": "end_session", "reason": "archived"}})
    with pytest.raises(SessionEnded):
        w.wait(3)


def test_permission_prompt(server: FakeServer, creds: Callable[[], Any]) -> None:
    w = _open(server, creds)
    sid = w.session_id
    answer: list[Any] = []
    t = threading.Thread(target=lambda: answer.append(
        w.ask_permission("Bash", {"command": "make"}, "Run make", timeout=3)))
    t.start()
    s = server.sessions[sid]
    server.wait_for(lambda: any(p.get("worker_status") == "requires_action"
                                for p in s.worker_puts))
    req = next(e["payload"] for e in s.outbound if e["payload"]["type"] == "control_request")
    assert req["request"]["subtype"] == "can_use_tool"
    details = next(p for p in s.worker_puts if p.get("worker_status") == "requires_action")
    assert details["requires_action_details"]["request_id"] == req["request_id"]
    server.phone_send(sid, {"type": "control_response", "response": {
        "subtype": "success", "request_id": req["request_id"],
        "response": {"behavior": "allow", "updatedInput": {"command": "make"}}}})
    t.join(3)
    w.close()
    assert answer == [{"behavior": "allow", "updatedInput": {"command": "make"}}]


def test_worker_echo_ignored(server: FakeServer, creds: Callable[[], Any]) -> None:
    """control_requests with source=worker are our own echoes (§4)."""
    w = _open(server, creds)
    server.phone_send(w.session_id, {"type": "control_request", "request_id": "x",
                                     "request": {"subtype": "interrupt"}}, source="worker")
    eid = server.phone_user(w.session_id, "after")
    server.wait_for(lambda: (eid, "processed") in server.sessions[w.session_id].deliveries)
    w.close()
    assert "control_response" not in _types(server, w.session_id)


def test_handler_error_is_reported(server: FakeServer, creds: Callable[[], Any]) -> None:
    def boom(text: str, p: Any) -> str:
        raise RuntimeError("nope")

    w = _open(server, creds, handler=boom)
    server.phone_user(w.session_id, "x")
    s = server.sessions[w.session_id]
    server.wait_for(lambda: any("nope" in str(e["payload"].get("message", "")) for e in s.outbound))
    w.close()
    assert not w.stopped.is_set() or w.error is None


def test_heartbeat_probe_beats_now(server: FakeServer, creds: Callable[[], Any]) -> None:
    w = _open(server, creds)
    s = server.sessions[w.session_id]
    server.ephemeral(w.session_id, "heartbeat_probe")
    server.wait_for(lambda: s.heartbeats >= 2)
    w.close()


def test_rebridges_before_jwt_expiry(server: FakeServer, creds: Callable[[], Any]) -> None:
    """Refresh = a new /bridge call: new JWT, new epoch, state re-announced (§2.2)."""
    w = _open(server, creds, refresh_margin_s=10**9)  # always "about to expire"
    s = server.sessions[w.session_id]
    epoch0 = w.token.epoch
    server.ephemeral(w.session_id, "heartbeat_probe")  # wakes the heartbeat loop
    server.wait_for(lambda: w.token.epoch > epoch0)
    w.close()
    assert s.epoch == w.token.epoch and s.worker_puts[-1]["connection_status"] == "disconnected"
