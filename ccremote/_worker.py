"""A CCR v2 worker: the stateful side of REMOTE_CONTROL_API.md §2.3–§5.

`Worker` owns one session's worker credentials and runs
- a heartbeat thread (advised interval, beats early on `heartbeat_probe`),
- the SSE read loop with resume from the last sequence number,
- delivery acks (received → processing → processed),
- automatic answers to the phone's control requests,
- a handler thread that turns each user message into a reply,
- a watchdog thread that reconnects the SSE stream when no frame (data
  or keepalive) has arrived for `sse_stall_timeout_s` seconds.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from . import _api, _messages
from ._api import ApiError, Json

log = logging.getLogger("ccremote")

Handler = Callable[[str, Json], "str | None"]
"""(user text, raw payload) -> reply text or None."""

ControlHandler = Callable[[Json], "Json | None"]
"""control `request` -> response dict, or None for the default."""


class EpochSuperseded(Exception):
    """409 on a /worker call: another worker owns the session now (§7)."""


class SessionEnded(Exception):
    """The phone archived the session (`end_session`)."""


@dataclass
class Token:
    jwt: str
    epoch: int
    expires_at: float  # time.time(); inf when unknown


Refresher = Callable[[], Token]


class Worker:
    def __init__(
        self,
        http: httpx.Client,
        session_id: str,
        api_base_url: str,
        token: Token,
        refresh: Refresher | None = None,
        handler: Handler | None = None,
        on_control: ControlHandler | None = None,
        cwd: str = "",
        model: str = "ccremote",
        tools: list[str] | None = None,
        refresh_margin_s: float = 300.0,
        reconnect_delay_s: float = 1.0,
    ) -> None:
        self.http = http
        self.session_id = session_id
        self.base = _api.session_base(api_base_url, session_id)
        self.token = token
        self.refresh = refresh
        self.handler = handler
        self.on_control = on_control
        self.cwd = cwd
        self.model = model
        self.tools = tools
        self.refresh_margin_s = refresh_margin_s
        self.reconnect_delay_s = reconnect_delay_s
        self.last_seq = 0
        self.heartbeat_interval_s = 20.0
        self.stopped = threading.Event()
        self.interrupted = threading.Event()
        self.error: BaseException | None = None
        self._beat_now = threading.Event()
        self._lock = threading.Lock()
        self._seen: set[str] = set()
        self._inbox: queue.Queue[Json | None] = queue.Queue()
        self._pending: dict[str, tuple[threading.Event, list[Json]]] = {}
        self._question: tuple[threading.Event, list[str]] | None = None
        self._threads: list[threading.Thread] = []
        self._last_frame_at: float = time.monotonic()
        self._sse_stall_timeout_s: float = 90.0

    # --- wire helpers -------------------------------------------------------

    def _do(self, fn: Callable[..., Any], *args: Any, **kw: Any) -> Any:
        """Call a worker endpoint with the current token; refresh once on 401."""
        for attempt in (0, 1):
            tok = self.token
            try:
                return fn(self.http, self.base, tok.jwt, *args, **kw)
            except ApiError as e:
                if e.status == 409:
                    self._fail(EpochSuperseded(str(e)))
                    raise EpochSuperseded(str(e)) from e
                if e.status == 401 and attempt == 0 and self.refresh:
                    self._refresh()
                    continue
                raise
        raise AssertionError("unreachable")

    def _refresh(self) -> None:
        assert self.refresh is not None
        with self._lock:
            self.token = self.refresh()
        log.info("worker token refreshed, epoch=%s", self.token.epoch)
        # A new epoch is a new worker registration: re-announce state.
        self.put_state(worker_status="idle")

    def update_token(self, jwt: str, epoch: int | None = None,
                     expires_at: float = float("inf")) -> None:
        """Environment mode: a repeat work item carries a fresh ingress token."""
        with self._lock:
            self.token = Token(jwt, self.token.epoch if epoch is None else epoch, expires_at)

    def _fail(self, exc: BaseException) -> None:
        if self.error is None:
            self.error = exc
        self.stopped.set()

    # --- §2.3 state -----------------------------------------------------------

    def put_state(self, **fields: Any) -> None:
        self._do(lambda h, s, j, **f: _api.put_worker(h, s, j, self.token.epoch, **f), **fields)

    def set_status(self, status: str, details: Json | None = None) -> None:
        """idle | running | requires_action (§2.3)."""
        self.put_state(worker_status=status, requires_action_details=details)

    def beat(self) -> None:
        sec = self._do(lambda h, s, j: _api.heartbeat(h, s, j, self.session_id, self.token.epoch))
        self.heartbeat_interval_s = float(sec)

    # --- §3 outbound ----------------------------------------------------------

    def send(self, *payloads: Json, ephemeral: bool = False) -> Json:
        return self._do(  # type: ignore[no-any-return]
            lambda h, s, j: _api.post_events(h, s, j, self.token.epoch, list(payloads), ephemeral))

    def say(self, text: str) -> None:
        """Post an assistant message followed by an end-of-turn result."""
        self.send(_messages.assistant_text(text, self.session_id, self.model),
                  _messages.result(self.session_id, text))

    def post_text(self, text: str) -> None:
        """Post an assistant message mid-turn (no end-of-turn result)."""
        self.send(_messages.assistant_text(text, self.session_id, self.model))

    def post_tool_use(self, name: str, tool_input: Json, tool_use_id: str | None = None) -> str:
        """Show a tool call on the phone; returns its id for `post_tool_result`."""
        tuid = tool_use_id or _messages.new_tool_use_id()
        self.send(_messages.tool_use(tuid, name, tool_input, self.session_id, self.model))
        return tuid

    def post_tool_result(self, tool_use_id: str, content: str, is_error: bool = False) -> None:
        self.send(_messages.tool_result(tool_use_id, content, self.session_id, is_error))

    def ask(self, question: str, timeout: float | None = None) -> str:
        """Post *question* and return the text of the next phone message.

        Meant for a handler that needs an answer mid-turn: that message answers
        the question instead of queueing as a new turn."""
        waiter: tuple[threading.Event, list[str]] = (threading.Event(), [])
        self._question = waiter
        try:
            self.post_text(question)
            self.set_status("requires_action", {"tool_name": "AskUserQuestion",
                                                "action_description": question})
            if not waiter[0].wait(timeout):
                raise TimeoutError("no answer to question")
            return waiter[1][0]
        finally:
            self._question = None
            self.set_status("running")

    def ack(self, event_id: str, status: str) -> None:
        self._do(lambda h, s, j: _api.post_delivery(h, s, j, self.token.epoch,
                                                    [(event_id, status)]))

    def ask_permission(self, tool_name: str, tool_input: Json, description: str,
                       timeout: float | None = None, tool_use_id: str | None = None) -> Json:
        """Prompt on the phone (§5); returns the phone's `response` dict
        ({"behavior": "allow", ...} or {"behavior": "deny", ...}).
        Pass the `tool_use_id` of a `post_tool_use` to attach the prompt to it."""
        rid, tuid = _messages.new_uuid(), tool_use_id or _messages.new_tool_use_id()
        waiter: tuple[threading.Event, list[Json]] = (threading.Event(), [])
        self._pending[rid] = waiter
        self.send(_messages.can_use_tool(rid, tool_name, tool_input, tuid))
        self.set_status("requires_action", {"tool_name": tool_name,
                                            "action_description": description,
                                            "request_id": rid, "tool_use_id": tuid})
        try:
            if not waiter[0].wait(timeout):
                raise TimeoutError(f"no answer to permission request {rid}")
            return waiter[1][0]
        finally:
            self._pending.pop(rid, None)
            self.set_status("running")

    # --- lifecycle --------------------------------------------------------------

    def start(self) -> None:
        """Go online: PUT /worker idle, first heartbeat, start background threads."""
        self.put_state(worker_status="idle", external_metadata={
            "pending_action": None, "pending_actions": None, "task_summary": None})
        self.beat()
        if self.cwd:
            self.send(_messages.system_init(self.session_id, self.cwd, self.model, self.tools))
        for target in (self._heartbeat_loop, self._sse_loop, self._handler_loop,
                       self._sse_watchdog_loop):
            t = threading.Thread(target=target, daemon=True, name=target.__name__)
            t.start()
            self._threads.append(t)

    def wait(self, timeout: float | None = None) -> None:
        """Block until stopped (or timeout); re-raise a fatal background error."""
        self.stopped.wait(timeout)
        if self.error is not None:
            raise self.error

    def close(self) -> None:
        """Stop threads and tell the server we are gone (connection_status)."""
        self.stopped.set()
        self._inbox.put(None)
        self._beat_now.set()
        try:
            self.put_state(connection_status="disconnected")
        except (ApiError, EpochSuperseded, httpx.HTTPError) as e:
            log.debug("disconnect notice failed: %s", e)

    # --- background loops ---------------------------------------------------------

    def _heartbeat_loop(self) -> None:
        while not self.stopped.is_set():
            self._beat_now.wait(self.heartbeat_interval_s)
            self._beat_now.clear()
            if self.stopped.is_set():
                return
            try:
                if self.refresh and time.time() > self.token.expires_at - self.refresh_margin_s:
                    self._refresh()
                self.beat()
            except EpochSuperseded:
                return
            except (ApiError, httpx.HTTPError) as e:
                log.warning("heartbeat failed: %s", e)

    def _sse_loop(self) -> None:
        delay = self.reconnect_delay_s
        while not self.stopped.is_set():
            try:
                for ev in _api.stream_events(self.http, self.base, self.token.jwt, self.last_seq):
                    self._last_frame_at = time.monotonic()
                    delay = self.reconnect_delay_s
                    if self.stopped.is_set():
                        return
                    if not ev.comment:
                        self._on_frame(ev.event, ev.id, ev.data)
            except (EpochSuperseded, SessionEnded):
                return
            except ApiError as e:
                if e.status == 409:
                    self._fail(EpochSuperseded(str(e)))
                    return
                if e.status == 401 and self.refresh:
                    self._refresh()
                    continue
                if e.status in (401, 403, 404, 410):
                    self._fail(e)
                    return
                log.warning("SSE error: %s", e)
            except httpx.HTTPError as e:
                log.info("SSE dropped: %s", e)
            if self.stopped.wait(delay):
                return
            delay = min(delay * 2, 30.0)

    def _sse_watchdog_loop(self) -> None:
        """Reconnect the SSE stream when no frame (data or keepalive) has
        arrived for `_sse_stall_timeout_s` seconds. This catches dead TCP
        connections that the kernel believes are alive."""
        while not self.stopped.is_set():
            time.sleep(5.0)
            if self.stopped.is_set():
                return
            if time.monotonic() - self._last_frame_at > self._sse_stall_timeout_s:
                log.warning("SSE stalled for %.0fs; forcing reconnect",
                            time.monotonic() - self._last_frame_at)
                self._drop_sse_socket()
                self._last_frame_at = time.monotonic()

    def _drop_sse_socket(self) -> None:
        """Close the transport socket backing the current SSE connection."""
        try:
            transport = getattr(self.http, "_transport", None)
            if transport is not None and hasattr(transport, "_pool"):
                pool = transport._pool  # type: ignore[union-attr]
                for conn in list(pool._connections):  # type: ignore[attr-defined]
                    try:
                        conn.close()
                    except Exception:
                        pass
        except Exception:
            log.debug("failed to drop SSE socket", exc_info=True)

    def _on_frame(self, event: str | None, ident: str | None, data: str) -> None:
        if event == "ephemeral_event":
            if json.loads(data).get("event_type") == "heartbeat_probe":
                self._beat_now.set()
            return
        if event != "client_event":
            return
        if ident and ident.isdigit():
            self.last_seq = max(self.last_seq, int(ident))
        frame = json.loads(data)
        eid, payload = frame["event_id"], frame.get("payload") or {}
        if eid in self._seen:  # redelivery after reconnect
            return
        self._seen.add(eid)
        self.ack(eid, "received")
        kind = payload.get("type")
        question = self._question
        if kind == "user" and question is not None and not question[0].is_set():
            question[1].append(_messages.user_text(payload))
            question[0].set()
            self.ack(eid, "processed")
        elif kind == "user":
            self._inbox.put(frame)
        elif kind == "control_request" and frame.get("source") != "worker":
            self._on_control_request(payload)
            self.ack(eid, "processed")
        elif kind == "control_response":
            resp = payload.get("response", {})
            waiter = self._pending.get(resp.get("request_id", ""))
            if waiter:
                waiter[1].append(resp.get("response", {}))
                waiter[0].set()
            self.ack(eid, "processed")
        else:
            self.ack(eid, "processed")

    def _on_control_request(self, payload: Json) -> None:
        req, rid = payload.get("request", {}), payload.get("request_id", "")
        subtype = req.get("subtype")
        if subtype == "end_session":
            self.send(_messages.control_response(rid))
            self._fail(SessionEnded(req.get("reason", "end_session")))
            self.stopped.set()
            return
        if subtype == "interrupt":
            self.interrupted.set()
        resp = self.on_control(req) if self.on_control else None
        self.send(_messages.control_response(rid, resp or {}))

    def _handler_loop(self) -> None:
        while True:
            frame = self._inbox.get()
            if frame is None or self.stopped.is_set():
                return
            eid, payload = frame["event_id"], frame["payload"]
            self.interrupted.clear()
            try:
                self.ack(eid, "processing")
                self.set_status("running")
                reply = self.handler(_messages.user_text(payload), payload) if self.handler else None
                if reply is not None and not self.interrupted.is_set():
                    self.say(reply)
                else:
                    self.send(_messages.result(self.session_id))
                self.ack(eid, "processed")
                self.set_status("idle")
            except EpochSuperseded:
                return
            except Exception as e:  # handler bugs must not kill the session
                log.exception("handler failed")
                try:
                    self.say(f"⚠️ handler error: {e}")
                    self.set_status("idle")
                except (ApiError, httpx.HTTPError):
                    pass
