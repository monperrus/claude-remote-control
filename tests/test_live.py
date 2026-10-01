"""Live checks against api.anthropic.com (`pytest -m live`); uses your claude.ai login.

Creates one short-lived session and one environment, and removes both.
"""

from __future__ import annotations

import os
import threading

import httpx
import pytest

import ccremote
from ccremote import _api

pytestmark = pytest.mark.live


@pytest.fixture
def http() -> httpx.Client:
    return httpx.Client(timeout=20)


def test_session_round_trip(http: httpx.Client) -> None:
    creds = ccremote.from_file()
    w = ccremote.open_session(http, creds, "ccremote live test", os.getcwd())
    try:
        w.start()
        w.say("ccremote live test")
        s = _api.get_session(http, creds(), w.session_id)
        assert s["environment_kind"] == "bridge" and s["worker_status"] == "idle"
        assert w.session_id in {r["id"] for r in _api.list_sessions(http, creds())}
        types = [e["payload"]["type"] for e in _api.list_events(http, creds(), w.session_id)]
        assert types[:3] == ["system", "assistant", "result"]
    finally:
        w.close()
        _api.archive_session(http, creds(), w.session_id)
    assert _api.get_session(http, creds(), w.session_id)["status"] == "archived"


def test_send_as_the_phone(http: httpx.Client) -> None:
    creds = ccremote.from_file()
    got = threading.Event()

    def handler(text: str, _payload: object) -> str:
        got.set()
        return "re: " + text

    w = ccremote.open_session(http, creds, "ccremote live send", os.getcwd(), handler=handler)
    try:
        w.start()
        r = _api.send_user_message(http, creds(), w.session_id, "ping")
        assert r["event_id"] and not r["duplicate"]
        assert got.wait(20)
    finally:
        w.close()
        _api.archive_session(http, creds(), w.session_id)
    with pytest.raises(_api.ApiError) as err:
        _api.send_user_message(http, creds(), w.session_id, "late")
    assert err.value.status == 409


def test_environment_register_poll_deregister(http: httpx.Client) -> None:
    env = ccremote.Environment(http, ccremote.from_file(), "ccremote-live-test", os.getcwd())
    env.register()
    try:
        assert env.env_id
        env.poll_once()
    finally:
        env.close()
