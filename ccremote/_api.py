"""One function per Remote Control endpoint (REMOTE_CONTROL_API.md §2–§6).

Stateless on purpose: each function is the wire contract of one endpoint and
nothing else. `_worker.py` adds the loops and retries on top.
"""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import httpx

from ._auth import Credentials
from ._sse import SseEvent, parse_sse

BASE_URL = "https://api.anthropic.com"
ANTHROPIC_VERSION = "2023-06-01"
ENVIRONMENTS_BETA = "environments-2025-11-01"
USER_AGENT = "ccremote/0.1 (reference client)"

Json = dict[str, Any]


class ApiError(Exception):
    """Non-2xx answer. `reason` is `error.type` / `error.resource` when present."""

    def __init__(self, method: str, url: str, status: int, body: Any) -> None:
        self.status = status
        self.body = body
        err = body.get("error") if isinstance(body, dict) else None
        self.reason = None
        if isinstance(err, dict):
            self.reason = err.get("resource") or err.get("reason") or err.get("type")
        super().__init__(f"{method} {url} -> {status}: {json.dumps(body)[:300]}")


def headers(token: str, **extra: str) -> dict[str, str]:
    """Common headers (§1)."""
    h = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "anthropic-version": ANTHROPIC_VERSION,
        "User-Agent": USER_AGENT,
    }
    h.update(extra)
    return h


def _oauth_headers(creds: Credentials, trusted: bool = False) -> dict[str, str]:
    h = headers(creds.access_token)
    if trusted and creds.trusted_device_token:
        h["X-Trusted-Device-Token"] = creds.trusted_device_token
    return h


def _call(
    http: httpx.Client, method: str, url: str, hdrs: dict[str, str], body: Any = None,
    params: dict[str, Any] | None = None, ok: tuple[int, ...] = (200, 201, 204),
) -> Any:
    r = http.request(method, url, headers=hdrs, json=body, params=params)
    try:
        data = r.json() if r.content else None
    except ValueError:
        data = r.text
    if r.status_code not in ok:
        raise ApiError(method, url, r.status_code, data)
    return data


# --- §2 sessions (OAuth) ---------------------------------------------------

def create_session(
    http: httpx.Client, creds: Credentials, title: str, cwd: str,
    model: str | None = None, tags: list[str] | None = None, base: str = BASE_URL,
) -> Json:
    """POST /v1/code/sessions → the session object (id `cse_…`)."""
    config: Json = {"cwd": cwd}
    if model:
        config["model"] = model
    body: Json = {"title": title, "bridge": {}, "config": config}
    if tags:
        body["tags"] = tags
    data: Json = _call(http, "POST", f"{base}/v1/code/sessions", _oauth_headers(creds), body)
    return data["session"]  # type: ignore[no-any-return]


@dataclass(frozen=True)
class WorkerCredentials:
    """Answer of POST /v1/code/sessions/{id}/bridge (§2.2)."""

    worker_jwt: str
    worker_epoch: int
    api_base_url: str
    expires_in: int


def bridge(http: httpx.Client, creds: Credentials, session_id: str,
           base: str = BASE_URL) -> WorkerCredentials:
    """POST /v1/code/sessions/{id}/bridge. Each call bumps the epoch."""
    d = _call(http, "POST", f"{base}/v1/code/sessions/{session_id}/bridge",
              _oauth_headers(creds, trusted=True), {})
    return WorkerCredentials(d["worker_jwt"], int(d["worker_epoch"]), d["api_base_url"],
                             int(d["expires_in"]))


def get_session(http: httpx.Client, creds: Credentials, session_id: str,
                base: str = BASE_URL) -> Json:
    d = _call(http, "GET", f"{base}/v1/code/sessions/{session_id}", _oauth_headers(creds))
    return d.get("response_shape") or d.get("session") or d  # type: ignore[no-any-return]


def list_sessions(http: httpx.Client, creds: Credentials, limit: int = 100,
                  max_pages: int | None = None, base: str = BASE_URL) -> list[Json]:
    """GET /v1/code/sessions?limit=&cursor= → {data: [...], next_cursor}, every page
    (archived sessions included). `max_pages` stops early: the list is then cut short."""
    out: list[Json] = []
    cursor: str | None = None
    pages = 0
    while max_pages is None or pages < max_pages:
        pages += 1
        params: Json = {"limit": limit}
        if cursor:
            params["cursor"] = cursor
        d = _call(http, "GET", f"{base}/v1/code/sessions", _oauth_headers(creds), params=params)
        out.extend(d.get("data", []))
        cursor = d.get("next_cursor")
        if not cursor:
            break
    return out


def list_events(http: httpx.Client, creds: Credentials, session_id: str, limit: int = 100,
                order: str = "asc", base: str = BASE_URL) -> list[Json]:
    """GET …/events: the transcript, both directions (elevated sessions need the trusted-device token)."""
    return events_page(http, creds, session_id, limit, order, base=base)[0]


def events_page(http: httpx.Client, creds: Credentials, session_id: str, limit: int = 100,
                order: str = "asc", cursor: str | None = None,
                base: str = BASE_URL) -> tuple[list[Json], str | None]:
    """One page of GET …/events and the cursor of the next one (None after the last):
    pass it back to read on, in the same *order*."""
    params: Json = {"limit": limit, "sort_order": order}
    if cursor:
        params["cursor"] = cursor
    d = _call(http, "GET", f"{base}/v1/code/sessions/{session_id}/events",
              _oauth_headers(creds, trusted=True), params=params)
    return d.get("data", []), d.get("next_cursor") or None


HUMAN_PLATFORMS = ("ios", "android", "web_claude_ai", "desktop_app")


def _post_client_event(http: httpx.Client, creds: Credentials, session_id: str,
                       event_type: str, payload: Json, client_platform: str | None,
                       base: str) -> Json:
    hdrs = _oauth_headers(creds, trusted=True)
    if client_platform:
        hdrs["anthropic-client-platform"] = client_platform
    d = _call(http, "POST", f"{base}/v1/code/sessions/{session_id}/events", hdrs,
              {"events": [{"event_type": event_type, "payload": payload}]})
    return d["results"][0]  # type: ignore[no-any-return]


def send_user_message(http: httpx.Client, creds: Credentials, session_id: str, text: str,
                      base: str = BASE_URL, client_platform: str | None = None) -> Json:
    """POST …/events as the phone: the worker gets *text* as a `source: client` user
    message. Elevated sessions need the trusted-device token (403 without); 409 once archived.
    Returns the result entry ({event_id, sequence_num, duplicate}).

    *client_platform* is sent as the `anthropic-client-platform` header; the server
    stamps it on the payload. Claude Code treats the message as typed by a person only
    when it is one of HUMAN_PLATFORMS; otherwise (and when absent) it is wrapped as a
    message from another Claude session."""
    payload = {"type": "user", "uuid": str(uuid.uuid4()),
               "message": {"role": "user", "content": text}}
    return _post_client_event(http, creds, session_id, "user", payload, client_platform, base)


def send_control_request(http: httpx.Client, creds: Credentials, session_id: str,
                         request: Json, base: str = BASE_URL,
                         client_platform: str | None = None) -> Json:
    """POST …/events as the phone: a `control_request` (e.g. {"subtype": "interrupt"})
    on the client lane. Same auth and errors as `send_user_message`."""
    rid = str(uuid.uuid4())
    payload = {"type": "control_request", "request_id": rid, "uuid": rid, "request": request}
    return _post_client_event(http, creds, session_id, "control_request", payload,
                              client_platform, base)


def send_control_response(http: httpx.Client, creds: Credentials, session_id: str,
                          request_id: str, response: Json, base: str = BASE_URL,
                          client_platform: str | None = None) -> Json:
    """POST …/events as the phone: answer a worker `control_request` (e.g. `can_use_tool`)
    with `subtype: success` and *response*, e.g. {"behavior": "allow", "updatedInput": …}."""
    payload = {"type": "control_response", "uuid": str(uuid.uuid4()),
               "response": {"subtype": "success", "request_id": request_id,
                            "response": response}}
    return _post_client_event(http, creds, session_id, "control_response", payload,
                              client_platform, base)


def update_session(http: httpx.Client, creds: Credentials, session_id: str, fields: Json,
                   base: str = BASE_URL) -> None:
    """PUT /v1/code/sessions/{id}, e.g. {"title": "..."}."""
    _call(http, "PUT", f"{base}/v1/code/sessions/{session_id}", _oauth_headers(creds), fields)


def archive_session(http: httpx.Client, creds: Credentials, session_id: str,
                    base: str = BASE_URL) -> None:
    """POST …/archive; elevated sessions need the trusted-device token. 409 = already archived."""
    _call(http, "POST", f"{base}/v1/code/sessions/{session_id}/archive",
          _oauth_headers(creds, trusted=True), {}, ok=(200, 204, 409))


def unarchive_session(http: httpx.Client, creds: Credentials, session_id: str,
                      base: str = BASE_URL) -> None:
    _call(http, "POST", f"{base}/v1/code/sessions/{session_id}/unarchive",
          _oauth_headers(creds, trusted=True), {})


# --- §2.3–§5 worker (worker JWT) -------------------------------------------

def session_base(api_base_url: str, session_id: str) -> str:
    return f"{api_base_url.rstrip('/')}/v1/code/sessions/{session_id}"


def get_worker(http: httpx.Client, s: str, jwt: str) -> Json:
    return _call(http, "GET", f"{s}/worker", headers(jwt))["worker"]  # type: ignore[no-any-return]


def put_worker(http: httpx.Client, s: str, jwt: str, epoch: int, **fields: Any) -> None:
    """PUT /worker: worker_status, requires_action_details, external_metadata,
    internal_metadata, connection_status."""
    _call(http, "PUT", f"{s}/worker", headers(jwt), {"worker_epoch": epoch, **fields})


def heartbeat(http: httpx.Client, s: str, jwt: str, session_id: str, epoch: int) -> int:
    """POST /worker/heartbeat → advised interval in seconds."""
    d = _call(http, "POST", f"{s}/worker/heartbeat", headers(jwt),
              {"session_id": session_id, "worker_epoch": epoch})
    return int((d or {}).get("heartbeat_interval_seconds", 20))


def post_events(http: httpx.Client, s: str, jwt: str, epoch: int,
                payloads: list[Json], ephemeral: bool = False) -> Json:
    """POST /worker/events. Every payload must carry a `uuid`."""
    events = [{"payload": p, **({"ephemeral": True} if ephemeral else {})} for p in payloads]
    return _call(http, "POST", f"{s}/worker/events", headers(jwt),  # type: ignore[no-any-return]
                 {"worker_epoch": epoch, "events": events})


def post_delivery(http: httpx.Client, s: str, jwt: str, epoch: int,
                  updates: list[tuple[str, str]]) -> None:
    """POST /worker/events/delivery; status ∈ received | processing | processed."""
    _call(http, "POST", f"{s}/worker/events/delivery", headers(jwt),
          {"worker_epoch": epoch,
           "updates": [{"event_id": e, "status": st} for e, st in updates]})


def stream_events(http: httpx.Client, s: str, jwt: str, from_seq: int = 0,
                  read_timeout: float = 30.0) -> Iterator[SseEvent]:
    """GET /worker/events/stream (SSE). Yields frames until the server closes.

    `read_timeout` is the maximum idle time between bytes on the wire. The
    server sends keepalive comments more often than this, so a timeout means
    the connection is dead (e.g. half-open TCP) even when the kernel still
    believes it is up.
    """
    h = headers(jwt, Accept="text/event-stream")
    params = {}
    if from_seq:
        h["Last-Event-ID"] = str(from_seq)
        params["from_sequence_num"] = str(from_seq)
    url = f"{s}/worker/events/stream"
    timeout = httpx.Timeout(10.0, read=read_timeout)
    with http.stream("GET", url, headers=h, params=params, timeout=timeout) as r:
        if r.status_code != 200:
            r.read()
            raise ApiError("GET", url, r.status_code, r.text)
        yield from parse_sse(r.iter_lines())


# --- §6 environments --------------------------------------------------------

def _env_headers(token: str) -> dict[str, str]:
    return headers(token, **{"anthropic-beta": ENVIRONMENTS_BETA,
                             "x-environment-runner-version": "2.1.286"})


def register_environment(http: httpx.Client, creds: Credentials, machine_name: str,
                         directory: str, branch: str = "", git_repo_url: str | None = None,
                         max_sessions: int = 1, environment_id: str | None = None,
                         base: str = BASE_URL) -> Json:
    """POST /v1/environments/bridge → {environment_id, environment_secret}."""
    body: Json = {"machine_name": machine_name, "directory": directory, "branch": branch,
                  "git_repo_url": git_repo_url, "max_sessions": max_sessions,
                  "metadata": {"worker_type": "ccremote"}}
    if environment_id:
        body["environment_id"] = environment_id
    h = _env_headers(creds.access_token)
    if creds.trusted_device_token:
        h["X-Trusted-Device-Token"] = creds.trusted_device_token
    return _call(http, "POST", f"{base}/v1/environments/bridge", h, body)  # type: ignore[no-any-return]


def poll_work(http: httpx.Client, env_id: str, env_secret: str, reclaim_older_than_ms: int = 5000,
              poll_interval_ms: int = 2000, base: str = BASE_URL) -> Json | None:
    """GET …/work/poll (Bearer environment_secret) → work item or None."""
    d = _call(http, "GET", f"{base}/v1/environments/{env_id}/work/poll", _env_headers(env_secret),
              params={"reclaim_older_than_ms": reclaim_older_than_ms,
                      "poll_interval_ms": poll_interval_ms})
    return d or None


def ack_work(http: httpx.Client, env_id: str, work_id: str, ingress_token: str,
             base: str = BASE_URL) -> None:
    _call(http, "POST", f"{base}/v1/environments/{env_id}/work/{work_id}/ack",
          _env_headers(ingress_token), {})


def heartbeat_work(http: httpx.Client, env_id: str, work_id: str, ingress_token: str,
                   base: str = BASE_URL) -> Json:
    return _call(http, "POST",  # type: ignore[no-any-return]
                 f"{base}/v1/environments/{env_id}/work/{work_id}/heartbeat",
                 _env_headers(ingress_token), {})


def stop_work(http: httpx.Client, env_id: str, work_id: str, token: str, force: bool = False,
              base: str = BASE_URL) -> None:
    _call(http, "POST", f"{base}/v1/environments/{env_id}/work/{work_id}/stop",
          _env_headers(token), {"force": force})


def mark_environment_offline(http: httpx.Client, env_id: str, token: str,
                             base: str = BASE_URL) -> None:
    _call(http, "POST", f"{base}/v1/environments/bridge/{env_id}/offline", _env_headers(token))


def deregister_environment(http: httpx.Client, creds: Credentials, env_id: str,
                           base: str = BASE_URL) -> None:
    _call(http, "DELETE", f"{base}/v1/environments/bridge/{env_id}",
          _env_headers(creds.access_token))


def decode_work_secret(secret: str) -> Json:
    """Work item `secret`: base64url JSON with version 1 and session_ingress_token."""
    pad = "=" * (-len(secret) % 4)
    d: Json = json.loads(base64.urlsafe_b64decode(secret + pad))
    if d.get("version") != 1:
        raise ValueError(f"unsupported work secret version: {d.get('version')!r}")
    if not d.get("session_ingress_token") or "api_base_url" not in d:
        raise ValueError("work secret lacks session_ingress_token / api_base_url")
    return d


def register_worker(http: httpx.Client, s: str, ingress_token: str) -> int:
    """POST {session}/worker/register → worker_epoch (environment mode)."""
    d = _call(http, "POST", f"{s}/worker/register", headers(ingress_token), {})
    return int(d["worker_epoch"])
