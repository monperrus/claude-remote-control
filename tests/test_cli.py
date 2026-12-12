"""CLI against the fake server."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from ccremote import _cli
from ccremote.testing import FakeServer


@pytest.fixture
def cli(server: FakeServer, creds_file: Path, monkeypatch: pytest.MonkeyPatch) -> FakeServer:
    monkeypatch.setattr(_cli, "make_client", server.client)
    return server


def test_serve_exec_json(cli: FakeServer, capsys: pytest.CaptureFixture[str]) -> None:
    def phone() -> None:
        cli.wait_for(lambda: bool(cli.sessions))
        cli.phone_user(next(iter(cli.sessions)), "a b c")

    threading.Thread(target=phone).start()
    assert _cli.main(["serve", "--exec", "wc -w", "--duration", "1", "--json"]) == 0
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [e["event"] for e in events] == ["online", "user", "offline"]
    assert events[0]["url"].startswith("https://claude.ai/code/session_")
    s = next(iter(cli.sessions.values()))
    assert s.status == "archived"
    texts = [e["payload"]["message"]["content"][0]["text"] for e in s.outbound
             if e["payload"]["type"] == "assistant"]
    assert texts == ["3"]


def test_send_reaches_the_worker(cli: FakeServer, capsys: pytest.CaptureFixture[str]) -> None:
    def phone() -> None:
        cli.wait_for(lambda: bool(cli.sessions))
        sid = next(iter(cli.sessions))
        cli.wait_for(lambda: cli.sessions[sid].connection_status == "connected")
        assert _cli.main(["send", sid, "one two"]) == 0
        assert _cli.main(["send", sid, "x", "--json", "--platform", "android"]) == 0

    t = threading.Thread(target=phone)
    t.start()
    assert _cli.main(["serve", "--exec", "wc -w", "--duration", "1.5", "--keep"]) == 0
    t.join()
    sent = [json.loads(line) for line in capsys.readouterr().out.splitlines()
            if line.startswith("{")]
    assert [e["event"] for e in sent] == ["sent"]
    assert sent[0]["event_id"] and not sent[0]["duplicate"]
    s = next(iter(cli.sessions.values()))
    assert [e["source"] for e in s.inbound if e.get("event_type") == "user"] == ["client"] * 2
    assert [e["payload"].get("client_platform") for e in s.inbound
            if e.get("event_type") == "user"] == [None, "android"]
    texts = [e["payload"]["message"]["content"][0]["text"] for e in s.outbound
             if e["payload"]["type"] == "assistant"]
    assert texts == ["2", "1"]
    s.status = "archived"
    assert _cli.main(["send", s.id, "late"]) == 1


def test_serve_keep(cli: FakeServer) -> None:
    assert _cli.main(["serve", "--duration", "0.2", "--keep"]) == 0
    assert next(iter(cli.sessions.values())).status == "active"


def test_list_and_archive(cli: FakeServer, capsys: pytest.CaptureFixture[str]) -> None:
    _cli.main(["serve", "--duration", "0.1", "--keep", "--title", "kept"])
    capsys.readouterr()
    assert _cli.main(["list", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [r["title"] for r in rows] == ["kept"]
    assert _cli.main(["archive", rows[0]["id"]]) == 0
    _cli.main(["list"])
    assert capsys.readouterr().out == ""


def _on(repo: str, machine: str) -> dict:
    return {"config": {"outcomes": [{"type": "git_repository", "git_info": {"repo": repo}}]},
            "tags": ["remote-control-repl", f"machine-id:{machine}"]}


def test_list_dups(cli: FakeServer, capsys: pytest.CaptureFixture[str]) -> None:
    """Known positive: proj and proj-0430, one repo on one machine, different titles."""
    cli.add_session("solo", **_on("me/solo", "aaaa1111-1"))
    assert _cli.main(["list", "--dups"]) == 0 and capsys.readouterr().out == ""  # none: silent
    assert _cli.main(["list", "--dups", "--json"]) == 0 and capsys.readouterr().out == ""
    a = cli.add_session("proj", **_on("me/proj", "aaaa1111-1"))
    b = cli.add_session("proj-0430", **_on("me/proj", "aaaa1111-1"))
    cli.add_session("proj", **_on("me/proj", "bbbb2222-2"))  # same repo, other host: not a dup
    cli.add_session("x", **_on("me/solo", ""))  # unknown machine: never a dup
    cli.add_session("y", tags=["machine-id:aaaa1111-1"])  # no repo: never a dup
    assert _cli.main(["list", "--dups", "--json"]) == 0
    assert [r["id"] for r in json.loads(capsys.readouterr().out)] == [a, b]
    _cli.main(["list"])
    out = capsys.readouterr().out
    assert "proj-0430  (me/proj aaaa1111)" in out and out.count("\n") == 6


def test_env_cli(cli: FakeServer, capsys: pytest.CaptureFixture[str]) -> None:
    t0 = time.time()
    assert _cli.main(["env", "--duration", "0.3", "--json"]) == 0
    assert time.time() - t0 < 5
    events = [json.loads(x)["event"] for x in capsys.readouterr().out.splitlines()]
    assert events == ["registered", "closed"] and not cli.envs


def test_api_error_exit_code(cli: FakeServer, capsys: pytest.CaptureFixture[str]) -> None:
    assert _cli.main(["archive", "cse_missing"]) == 1
    assert "404" in capsys.readouterr().err
