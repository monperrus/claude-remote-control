"""Environment mode (REMOTE_CONTROL_API.md §6): the phone starts sessions on this machine.

Register → long-poll for work → for each `session` work item decode the secret,
ack, register as worker and run a `Worker` with the session ingress token.
A repeat work item for a running session only refreshes its token.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

import httpx

from . import _api
from ._auth import CredentialsSource
from ._worker import Token, Worker

log = logging.getLogger("ccremote")


class Environment:
    def __init__(self, http: httpx.Client, creds: CredentialsSource, machine_name: str,
                 directory: str, max_sessions: int = 1, base: str = _api.BASE_URL,
                 poll_interval_s: float = 2.0,
                 make_worker_kw: Callable[[str], dict[str, Any]] = lambda sid: {}) -> None:
        self.http, self.creds, self.base = http, creds, base
        self.machine_name, self.directory, self.max_sessions = machine_name, directory, max_sessions
        self.poll_interval_s = poll_interval_s
        self.make_worker_kw = make_worker_kw
        self.env_id = ""
        self.secret = ""
        self.workers: dict[str, Worker] = {}
        self.work_ids: dict[str, str] = {}
        self.stopped = threading.Event()

    def register(self) -> str:
        d = _api.register_environment(self.http, self.creds(), self.machine_name, self.directory,
                                      max_sessions=self.max_sessions,
                                      environment_id=self.env_id or None, base=self.base)
        self.env_id, self.secret = d["environment_id"], d["environment_secret"]
        return self.env_id

    def poll_once(self) -> Worker | None:
        """One poll; returns the Worker started for a new session, if any."""
        self._reap()
        try:
            item = _api.poll_work(self.http, self.env_id, self.secret,
                                  poll_interval_ms=int(self.poll_interval_s * 1000), base=self.base)
        except _api.ApiError as e:
            if e.status in (401, 404):  # credential expired / env gone: re-register in place
                log.warning("poll %s; re-registering %s", e.status, self.env_id)
                self.register()
                return None
            raise
        if item is None:
            return None
        return self._handle(item)

    def _handle(self, item: _api.Json) -> Worker | None:
        work_id, data = item["id"], item.get("data") or {}
        if data.get("mode") is not None:  # tool-host work: not supported here
            _api.stop_work(self.http, self.env_id, work_id, self.secret, base=self.base)
            return None
        secret = _api.decode_work_secret(item["secret"])
        token = secret["session_ingress_token"]
        _api.ack_work(self.http, self.env_id, work_id, token, base=self.base)
        if data.get("type") != "session":  # healthcheck & unknown: ack only
            return None
        sid = data["id"]
        if sid in self.workers:
            self.workers[sid].update_token(token)
            self.work_ids[sid] = work_id
            return None
        if len(self.workers) >= self.max_sessions:
            _api.stop_work(self.http, self.env_id, work_id, token, base=self.base)
            return None
        base = _api.session_base(secret["api_base_url"], sid)
        epoch = _api.register_worker(self.http, base, token)
        w = Worker(self.http, sid, secret["api_base_url"], Token(token, epoch, float("inf")),
                   cwd=self.directory, **self.make_worker_kw(sid))
        w.start()
        self.workers[sid], self.work_ids[sid] = w, work_id
        return w

    def _reap(self) -> None:
        for sid, w in list(self.workers.items()):
            if w.stopped.is_set():
                del self.workers[sid]
                work_id = self.work_ids.pop(sid, None)
                if work_id:
                    try:
                        _api.stop_work(self.http, self.env_id, work_id, w.token.jwt,
                                       base=self.base)
                    except (_api.ApiError, httpx.HTTPError) as e:
                        log.debug("stop_work %s: %s", work_id, e)

    def run(self, duration_s: float | None = None) -> None:
        if duration_s is not None:
            timer = threading.Timer(duration_s, self.stopped.set)
            timer.daemon = True
            timer.start()
        while not self.stopped.is_set():
            got = self.poll_once()
            if got is None:
                self.stopped.wait(self.poll_interval_s)

    def close(self, deregister: bool = True) -> None:
        self.stopped.set()
        for w in self.workers.values():
            w.close()
        self._reap_all()
        if not self.env_id:
            return
        if deregister:
            _api.deregister_environment(self.http, self.creds(), self.env_id, base=self.base)
        else:
            _api.mark_environment_offline(self.http, self.env_id, self.secret, base=self.base)

    def _reap_all(self) -> None:
        for w in self.workers.values():
            w.stopped.set()
        self._reap()
