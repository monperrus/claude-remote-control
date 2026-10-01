"""§6 environment mode against the fake server."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ccremote import Environment
from ccremote.testing import FakeServer


def test_environment_lifecycle(server: FakeServer, creds: Callable[[], Any]) -> None:
    env = Environment(server.client(), creds, "laptop", "/repo", poll_interval_s=0.01,
                      make_worker_kw=lambda sid: {"handler": lambda t, p: t.upper(),
                                                  "reconnect_delay_s": 0.01})
    env_id = env.register()
    assert server.envs[env_id]["body"]["machine_name"] == "laptop"
    assert env.poll_once() is None  # no work

    hc = server.add_work("cse_hc", kind="healthcheck")
    assert env.poll_once() is None and hc in server.acked

    wid = server.add_work("cse_phone")
    w = env.poll_once()
    assert w is not None and wid in server.acked
    s = server.sessions["cse_phone"]
    assert s.epoch == 1, "POST /worker/register gave the epoch"
    eid = server.phone_user("cse_phone", "hi")
    server.wait_for(lambda: (eid, "processed") in s.deliveries)
    assert any(e["payload"].get("message", {}).get("content") == [{"type": "text", "text": "HI"}]
               for e in s.outbound)

    server.add_work("cse_phone", token="fresh-token")  # repeat work = token refresh
    assert env.poll_once() is None and w.token.jwt == "fresh-token"

    env.close()
    assert env_id not in server.envs and server.stopped_work


def test_reregisters_in_place_on_404(server: FakeServer, creds: Callable[[], Any]) -> None:
    env = Environment(server.client(), creds, "laptop", "/repo")
    env_id = env.register()
    del server.envs[env_id]  # server forgot us
    assert env.poll_once() is None
    assert env.env_id == env_id and env_id in server.envs


def test_offline_instead_of_deregister(server: FakeServer, creds: Callable[[], Any]) -> None:
    env = Environment(server.client(), creds, "laptop", "/repo")
    env_id = env.register()
    env.close(deregister=False)
    assert server.envs[env_id]["online"] is False
