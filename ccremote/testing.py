"""In-memory Remote Control server: the contract of REMOTE_CONTROL_API.md as code.

Behaviour mirrored from the live API (2026-10-01): epochs bump on /bridge,
stale epochs get 409, archive needs the trusted-device token, SSE frames are
`event:` / `id:` / `data:` with string sequence numbers.

Public so that code built on ccremote can test against it:
`FakeServer().client()` is an `httpx.Client` to pass wherever ccremote takes one.
"""

from __future__ import annotations

import base64
import json
import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

OAUTH = "oauth-token"
TRUSTED = "trusted-device"


@dataclass
class Session:
    id: str
    title: str
    epoch: int = 0
    jwt: str = ""
    valid_jwts: set[str] = field(default_factory=set)  # tokens stay valid; the epoch decides
    status: str = "active"
    connection_status: str = "disconnected"
    worker: dict[str, Any] = field(default_factory=dict)
    worker_puts: list[dict[str, Any]] = field(default_factory=list)
    outbound: list[dict[str, Any]] = field(default_factory=list)
    deliveries: list[tuple[str, str]] = field(default_factory=list)
    inbound: list[dict[str, Any]] = field(default_factory=list)
    heartbeats: int = 0
    stream_opens: list[int] = field(default_factory=list)
    log: list[dict[str, Any]] = field(default_factory=list)  # GET …/events, both directions
    extra: dict[str, Any] = field(default_factory=dict)  # merged into the listed session


class FakeServer:
    def __init__(self) -> None:
        self.sessions: dict[str, Session] = {}
        self.lock = threading.Lock()
        self.new_inbound = threading.Condition(self.lock)
        self.envs: dict[str, dict[str, Any]] = {}
        self.work: queue.Queue[dict[str, Any]] = queue.Queue()
        self.acked: list[str] = []
        self.stopped_work: list[str] = []
        self.requests: list[httpx.Request] = []
        self.stream_hold_s = 0.3

    # --- test helpers ------------------------------------------------------

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle), timeout=5)

    def phone_send(self, sid: str, payload: dict[str, Any], event_type: str | None = None,
                   source: str = "client") -> str:
        with self.lock:
            s = self.sessions[sid]
            eid: str = payload.setdefault("uuid", str(uuid.uuid4()))
            seq = len(s.inbound) + len(s.outbound) + 1
            s.inbound.append({"event_id": eid, "sequence_num": str(seq),
                              "event_type": event_type or payload["type"], "source": source,
                              "payload": payload, "created_at": "2026-10-01T00:00:00Z"})
            self._log(s, payload, event_type or payload["type"], source)
            self.new_inbound.notify_all()
        return eid

    @staticmethod
    def _log(s: Session, payload: dict[str, Any], event_type: str, source: str) -> None:
        s.log.append({"event_id": payload.get("uuid", str(uuid.uuid4())),
                      "sequence_num": str(len(s.log) + 1), "event_type": event_type,
                      "source": source, "payload": payload,
                      "created_at": "2026-10-01T00:00:00Z"})

    def add_session(self, title: str, **extra: Any) -> str:
        """A session as some other worker (e.g. Claude Code) created it; *extra* fields
        (external_metadata, status_bucket, …) show up in the session list."""
        sid = "cse_" + uuid.uuid4().hex[:20]
        self.sessions[sid] = Session(sid, title, extra=extra)
        return sid

    def worker_send(self, sid: str, payload: dict[str, Any]) -> None:
        """A worker event (assistant message, result, …) as if posted to /worker/events."""
        with self.lock:
            s = self.sessions[sid]
            payload.setdefault("uuid", str(uuid.uuid4()))
            s.outbound.append({"payload": payload})
            self._log(s, payload, payload["type"], "worker")

    def ephemeral(self, sid: str, event_type: str) -> None:
        """An `ephemeral_event` frame (heartbeat_probe / owner_present): no id, not durable."""
        with self.lock:
            s = self.sessions[sid]
            seq = len(s.inbound) + len(s.outbound) + 1
            s.inbound.append({"_sse_event": "ephemeral_event", "sequence_num": str(seq),
                              "event_type": event_type})
            self.new_inbound.notify_all()

    def phone_user(self, sid: str, text: str) -> str:
        return self.phone_send(sid, {"type": "user", "message": {"role": "user", "content": text},
                                     "client_platform": "android", "priority": "later"})

    def wait_for(self, cond: Any, timeout: float = 5.0) -> None:
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return
            time.sleep(0.02)
        raise AssertionError("condition not met")

    def bridge(self, sid: str) -> None:
        """Simulate another worker taking over (bumps epoch)."""
        with self.lock:
            s = self.sessions[sid]
            s.epoch += 1
            s.jwt = f"sk-ant-si-{sid}-{s.epoch}"
            s.valid_jwts.add(s.jwt)

    def add_work(self, sid: str, kind: str = "session", token: str | None = None) -> str:
        wid = "work_" + uuid.uuid4().hex[:8]
        tok = token or f"ingress-{sid}-{wid}"
        secret = base64.urlsafe_b64encode(json.dumps(
            {"version": 1, "session_ingress_token": tok,
             "api_base_url": "https://api.anthropic.com"}).encode()).decode().rstrip("=")
        with self.lock:
            if sid not in self.sessions:
                self.sessions[sid] = Session(sid, "from phone")
            self.sessions[sid].jwt = tok
            self.sessions[sid].valid_jwts.add(tok)
        self.work.put({"id": wid, "state": "queued", "secret": secret,
                       "data": {"type": kind, "id": sid}})
        return wid

    # --- routing -----------------------------------------------------------------

    def handle(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        path = urlparse(str(req.url)).path
        parts = path.strip("/").split("/")
        body = json.loads(req.content) if req.content else {}
        auth = req.headers.get("authorization", "").removeprefix("Bearer ")
        if req.headers.get("anthropic-version") != "2023-06-01":
            return _err(400, "invalid_request_error")

        if path == "/v1/code/sessions" and req.method == "POST":
            return self._create(auth, body)
        if path == "/v1/code/sessions" and req.method == "GET":
            if auth != OAUTH:
                return _err(401, "authentication_error")
            rows = [self._shape(s) for s in self.sessions.values()]
            q = parse_qs(urlparse(str(req.url)).query)
            limit = int(q.get("limit", ["20"])[0])
            at = int(q["cursor"][0]) if "cursor" in q else 0  # opaque to clients; an offset here
            nxt = str(at + limit) if at + limit < len(rows) else None
            return httpx.Response(200, json={"data": rows[at:at + limit], "next_cursor": nxt})
        if parts[:3] == ["v1", "code", "sessions"] and len(parts) >= 4:
            sid = parts[3]
            if sid not in self.sessions:
                return _err(404, "not_found_error")
            rest = parts[4:]
            return self._session(req, sid, rest, auth, body)
        if parts[:2] == ["v1", "environments"]:
            return self._env(req, parts[2:], auth, body)
        return _err(404, "not_found_error")

    def _create(self, auth: str, body: dict[str, Any]) -> httpx.Response:
        if auth != OAUTH:
            return _err(401, "authentication_error")
        assert body["bridge"] == {} and "cwd" in body["config"]
        sid = "cse_" + uuid.uuid4().hex[:20]
        self.sessions[sid] = Session(sid, body["title"])
        return httpx.Response(200, json={"session": self._shape(self.sessions[sid])})

    def _shape(self, s: Session) -> dict[str, Any]:
        return {"id": s.id, "title": s.title, "status": s.status, "environment_kind": "bridge",
                "connection_status": s.connection_status,
                "worker_status": s.worker.get("worker_status", "WORKER_STATUS_UNSPECIFIED"),
                **s.extra}

    def _session(self, req: httpx.Request, sid: str, rest: list[str], auth: str,
                 body: dict[str, Any]) -> httpx.Response:
        s = self.sessions[sid]
        if rest == []:
            if auth != OAUTH:
                return _err(401, "authentication_error")
            if req.method == "PUT":
                s.title = body.get("title", s.title)
            return httpx.Response(200, json={"response_shape": self._shape(s)})
        if rest == ["bridge"]:
            if auth != OAUTH:
                return _err(401, "authentication_error")
            self.bridge(sid)
            return httpx.Response(200, json={"worker_jwt": s.jwt, "expires_in": 46800,
                                             "api_base_url": "https://api.anthropic.com",
                                             "worker_epoch": str(s.epoch)})
        if rest == ["archive"]:
            if req.headers.get("x-trusted-device-token") != TRUSTED:
                return httpx.Response(403, json={"error": {"type": "permission_error",
                                                           "resource": "untrusted_device"}})
            if s.status == "archived":
                return _err(409, "conflict")
            s.status = "archived"
            return httpx.Response(200, json={"session": self._shape(s)})
        if rest == ["events"] and req.method == "GET":
            if req.headers.get("x-trusted-device-token") != TRUSTED:
                return httpx.Response(403, json={"error": {"type": "permission_error",
                                                           "resource": "untrusted_device"}})
            q = parse_qs(urlparse(str(req.url)).query)
            limit = int(q.get("limit", ["20"])[0])
            desc = q.get("sort_order", ["asc"])[0] == "desc"
            rows = list(reversed(s.log)) if desc else list(s.log)
            if "cursor" in q:  # the server's cursor is the last sequence_num served
                at = int(q["cursor"][0])
                rows = [r for r in rows if (int(r["sequence_num"]) < at if desc
                                            else int(r["sequence_num"]) > at)]
            nxt = rows[limit - 1]["sequence_num"] if len(rows) > limit else None
            return httpx.Response(200, json={"data": rows[:limit], "next_cursor": nxt})
        if rest == ["events"] and req.method == "POST":  # the phone's lane
            if req.headers.get("x-trusted-device-token") != TRUSTED:
                return httpx.Response(403, json={"error": {"type": "permission_error",
                                                           "resource": "untrusted_device"}})
            if s.status == "archived":
                return _err(409, "session_not_active")
            results = []
            platform = req.headers.get("anthropic-client-platform")
            for ev in body["events"]:
                payload = {k: v for k, v in ev["payload"].items() if k != "client_platform"}
                if platform:  # the server stamps the header, never trusts the payload
                    payload["client_platform"] = platform
                eid = self.phone_send(sid, payload, ev["event_type"])
                results.append({"event_id": eid, "sequence_num": str(len(s.inbound)),
                                "duplicate": False})
            return httpx.Response(200, json={"attestation_feedback": None, "results": results})
        if rest[0] != "worker":
            return _err(404, "not_found_error")
        # --- worker lane: Bearer must be the current worker token ---
        if auth not in s.valid_jwts:
            return _err(401, "authentication_error")
        if rest == ["worker", "register"]:
            s.epoch += 1
            return httpx.Response(200, json={"worker_epoch": str(s.epoch)})
        if rest == ["worker", "events", "stream"]:
            return self._stream(req, s)
        if req.method != "GET" and body.get("worker_epoch") != s.epoch:
            return httpx.Response(409, json={"error": {"type": "conflict",
                                                       "reason": "epoch_conflict"}})
        if s.status == "archived" and req.method != "GET":
            return httpx.Response(409, json={"error": {"type": "conflict",
                                                       "reason": "session_not_active"}})
        if rest == ["worker"] and req.method == "GET":
            return httpx.Response(200, json={"worker": {**s.worker, "worker_epoch": str(s.epoch)}})
        if rest == ["worker"] and req.method == "PUT":
            fields = {k: v for k, v in body.items() if k != "worker_epoch"}
            s.worker_puts.append(fields)
            s.worker.update(fields)
            s.connection_status = fields.get("connection_status", "connected")
            return httpx.Response(200, json={})
        if rest == ["worker", "heartbeat"]:
            assert body["session_id"] == sid
            s.heartbeats += 1
            return httpx.Response(200, json={"heartbeat_interval_seconds": 20})
        if rest == ["worker", "events"]:
            results = []
            for ev in body["events"]:
                assert "uuid" in ev["payload"], "every payload needs a uuid"
                dup = any(o["payload"]["uuid"] == ev["payload"]["uuid"] for o in s.outbound)
                if not dup:
                    s.outbound.append(ev)
                    self._log(s, ev["payload"], ev["payload"]["type"], "worker")
                results.append({"event_id": ev["payload"]["uuid"], "duplicate": dup,
                                "sequence_num": str(len(s.outbound))})
            return httpx.Response(200, json={"has_subscribers": True, "results": results})
        if rest == ["worker", "events", "delivery"]:
            for u in body["updates"]:
                assert u["status"] in ("received", "processing", "processed")
                s.deliveries.append((u["event_id"], u["status"]))
            return httpx.Response(200, json={})
        return _err(404, "not_found_error")

    def _stream(self, req: httpx.Request, s: Session) -> httpx.Response:
        q = parse_qs(urlparse(str(req.url)).query)
        start = int(q.get("from_sequence_num", ["0"])[0])
        assert req.headers.get("accept") == "text/event-stream"
        if start:
            assert req.headers.get("last-event-id") == str(start)
        s.stream_opens.append(start)
        hold = self.stream_hold_s

        def gen() -> Any:
            yield b":keepalive\n\n"
            sent = start
            end = time.time() + hold
            while time.time() < end:
                with self.lock:
                    fresh = [f for f in s.inbound if int(f["sequence_num"]) > sent]
                    if not fresh:
                        self.new_inbound.wait(0.05)
                        continue
                for f in fresh:
                    sent = int(f["sequence_num"])
                    if f.get("_sse_event") == "ephemeral_event":
                        yield (f"event: ephemeral_event\n"
                               f"data: {json.dumps({'event_type': f['event_type']})}\n\n").encode()
                        continue
                    yield (f"event: client_event\nid: {f['sequence_num']}\n"
                           f"data: {json.dumps(f)}\n\n").encode()

        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=gen())

    def _env(self, req: httpx.Request, rest: list[str], auth: str,
             body: dict[str, Any]) -> httpx.Response:
        if req.headers.get("anthropic-beta") != "environments-2025-11-01":
            return _err(400, "invalid_request_error")
        if rest == ["bridge"] and req.method == "POST":
            if auth != OAUTH:
                return _err(401, "authentication_error")
            env_id = body.get("environment_id") or "env_" + uuid.uuid4().hex[:8]
            self.envs[env_id] = {"secret": "envsecret-" + env_id, "body": body, "online": True}
            return httpx.Response(200, json={"environment_id": env_id,
                                             "environment_secret": self.envs[env_id]["secret"]})
        if rest[0] == "bridge" and req.method == "DELETE":
            self.envs.pop(rest[1], None)
            return httpx.Response(204)
        if rest[0] == "bridge" and rest[2:] == ["offline"]:
            self.envs[rest[1]]["online"] = False
            return httpx.Response(200, json={})
        env_id = rest[0]
        if env_id not in self.envs:
            return _err(404, "not_found_error")
        if rest[1:] == ["work", "poll"]:
            if auth != self.envs[env_id]["secret"]:
                return _err(401, "authentication_error")
            try:
                return httpx.Response(200, json=self.work.get_nowait())
            except queue.Empty:
                return httpx.Response(200, content=b"null",
                                      headers={"content-type": "application/json"})
        if rest[1] == "work" and rest[3] == "ack":
            self.acked.append(rest[2])
            return httpx.Response(200, json={})
        if rest[1] == "work" and rest[3] == "stop":
            self.stopped_work.append(rest[2])
            return httpx.Response(200, json={})
        return _err(404, "not_found_error")


def _err(status: int, kind: str) -> httpx.Response:
    return httpx.Response(status, json={"type": "error", "error": {"type": kind, "message": kind}})
