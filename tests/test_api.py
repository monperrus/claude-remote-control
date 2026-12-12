"""§1–§2, §6 wire contract of single endpoints."""

from __future__ import annotations

import base64
import json

import pytest

import ccremote
from ccremote import Credentials, _api
from ccremote.testing import OAUTH, TRUSTED, FakeServer


def test_create_and_bridge(server: FakeServer) -> None:
    http, c = server.client(), Credentials(OAUTH, TRUSTED)
    s = _api.create_session(http, c, "t", "/tmp")
    assert s["id"].startswith("cse_") and s["connection_status"] == "disconnected"
    w1 = _api.bridge(http, c, s["id"])
    w2 = _api.bridge(http, c, s["id"])
    assert isinstance(w1.worker_epoch, int)  # sent as a string on the wire
    assert w2.worker_epoch == w1.worker_epoch + 1, "every /bridge call bumps the epoch"
    req = server.requests[0]
    assert req.headers["anthropic-version"] == "2023-06-01"
    assert req.headers["authorization"] == f"Bearer {OAUTH}"


def test_stale_epoch_gets_409(server: FakeServer) -> None:
    http, c = server.client(), Credentials(OAUTH, TRUSTED)
    sid = _api.create_session(http, c, "t", "/tmp")["id"]
    w = _api.bridge(http, c, sid)
    base = _api.session_base(w.api_base_url, sid)
    _api.put_worker(http, base, w.worker_jwt, w.worker_epoch, worker_status="idle")
    with pytest.raises(_api.ApiError) as e:
        _api.put_worker(http, base, w.worker_jwt, w.worker_epoch + 7, worker_status="idle")
    assert e.value.status == 409 and e.value.reason == "epoch_conflict"


def test_archive_needs_trusted_device_token(server: FakeServer) -> None:
    http = server.client()
    sid = _api.create_session(http, Credentials(OAUTH), "t", "/tmp")["id"]
    with pytest.raises(_api.ApiError) as e:
        _api.archive_session(http, Credentials(OAUTH), sid)
    assert e.value.status == 403 and e.value.reason == "untrusted_device"
    _api.archive_session(http, Credentials(OAUTH, TRUSTED), sid)
    _api.archive_session(http, Credentials(OAUTH, TRUSTED), sid)  # 409 = already archived: ok


def test_list_sessions(server: FakeServer) -> None:
    http, c = server.client(), Credentials(OAUTH, TRUSTED)
    sid = _api.create_session(http, c, "listed", "/tmp")["id"]
    assert [r["id"] for r in _api.list_sessions(http, c)] == [sid]


def test_list_sessions_follows_every_page(server: FakeServer) -> None:
    """Known positive: past the 1000 rows a fixed 10-page cap returned, silently."""
    http, c = server.client(), Credentials(OAUTH, TRUSTED)
    for i in range(1001):
        server.add_session(f"s{i}")
    assert len(_api.list_sessions(http, c)) == 1001
    assert len(_api.list_sessions(http, c, limit=1000)) == 1001  # boundary: one row on page 2
    assert len(_api.list_sessions(http, c, max_pages=2)) == 200  # an explicit cap still cuts


def test_public_list_sessions_takes_credentials_or_a_source(server: FakeServer) -> None:
    http, c = server.client(), Credentials(OAUTH, TRUSTED)
    live, gone = server.add_session("live"), server.add_session("gone")
    server.sessions[gone].status = "archived"
    assert [r["id"] for r in ccremote.list_sessions(http, c)] == [live]
    assert [r["id"] for r in ccremote.list_sessions(http, lambda: c)] == [live]
    assert {r["id"] for r in ccremote.list_sessions(http, c, archived=True)} == {live, gone}


def test_decode_work_secret() -> None:
    raw = {"version": 1, "session_ingress_token": "tok", "api_base_url": "https://x"}
    enc = base64.urlsafe_b64encode(json.dumps(raw).encode()).decode().rstrip("=")
    assert _api.decode_work_secret(enc)["session_ingress_token"] == "tok"
    bad = base64.urlsafe_b64encode(json.dumps({"version": 2}).encode()).decode()
    with pytest.raises(ValueError, match="version"):
        _api.decode_work_secret(bad)


def test_events_lists_both_directions(server: FakeServer) -> None:
    http, c = server.client(), Credentials(OAUTH, TRUSTED)
    sid = server.add_session("cc", status_bucket="blocked")
    assert _api.list_sessions(http, c)[0]["status_bucket"] == "blocked"
    server.worker_send(sid, {"type": "assistant", "message": {"content": []}})
    _api.send_user_message(http, c, sid, "hi")
    _api.send_control_request(http, c, sid, {"subtype": "interrupt"})
    asc = _api.list_events(http, c, sid)
    assert [(e["source"], e["event_type"]) for e in asc] == [
        ("worker", "assistant"), ("client", "user"), ("client", "control_request")]
    assert asc[2]["payload"]["request"] == {"subtype": "interrupt"}
    desc = _api.list_events(http, c, sid, limit=1, order="desc")
    assert [e["sequence_num"] for e in desc] == ["3"]
    page, cur = _api.events_page(http, c, sid, limit=2, order="desc")
    assert ([e["sequence_num"] for e in page], cur) == (["3", "2"], "2")
    page, cur = _api.events_page(http, c, sid, limit=2, order="desc", cursor=cur)
    assert ([e["sequence_num"] for e in page], cur) == (["1"], None)
    page, cur = _api.events_page(http, c, sid, limit=1, cursor="1")
    assert ([e["sequence_num"] for e in page], cur) == (["2"], "2")
    with pytest.raises(_api.ApiError) as e:
        _api.list_events(http, Credentials(OAUTH), sid)
    assert e.value.status == 403


def test_control_response_answers_a_permission_request(server: FakeServer) -> None:
    http, c = server.client(), Credentials(OAUTH, TRUSTED)
    sid = server.add_session("cc")
    _api.send_control_response(http, c, sid, "req-1", {"behavior": "allow", "updatedInput": {}})
    (ev,) = _api.list_events(http, c, sid)
    assert (ev["source"], ev["event_type"]) == ("client", "control_response")
    assert ev["payload"]["response"] == {"subtype": "success", "request_id": "req-1",
                                         "response": {"behavior": "allow", "updatedInput": {}}}


def test_client_platform_comes_from_the_header_only(server: FakeServer) -> None:
    http, c = server.client(), Credentials(OAUTH, TRUSTED)
    sid = server.add_session("cc")
    _api.send_user_message(http, c, sid, "plain")
    _api.send_user_message(http, c, sid, "typed", client_platform="web_claude_ai")
    plain, typed = _api.list_events(http, c, sid)
    assert "client_platform" not in plain["payload"]
    assert typed["payload"]["client_platform"] == "web_claude_ai"
