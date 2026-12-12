"""Env-less Remote Control session (REMOTE_CONTROL_API.md §2): create, attach, list, archive."""

from __future__ import annotations

import time
from typing import Any

import httpx

from . import _api
from ._auth import Credentials, CredentialsSource
from ._worker import Token, Worker


def list_sessions(http: httpx.Client, creds: Credentials | CredentialsSource,
                  archived: bool = False, base: str = _api.BASE_URL) -> list[dict[str, Any]]:
    """Every session of the account, as the phone lists them: archived ones only with
    `archived=True`. `creds` is a Credentials or a source of them (`from_file()`)."""
    rows = _api.list_sessions(http, creds if isinstance(creds, Credentials) else creds(), base=base)
    return rows if archived else [r for r in rows if r.get("status") != "archived"]


def web_url(session_id: str) -> str:
    """claude.ai link; the web uses the `session_` spelling of `cse_` ids."""
    return "https://claude.ai/code/session_" + session_id.removeprefix("cse_")


def attach(http: httpx.Client, creds: CredentialsSource, session_id: str,
           base: str = _api.BASE_URL, **worker_kw: Any) -> Worker:
    """POST …/bridge and wrap the answer in a Worker that re-bridges before expiry."""
    first = _api.bridge(http, creds(), session_id, base)

    def refresh() -> Token:
        c = _api.bridge(http, creds(), session_id, base)
        return Token(c.worker_jwt, c.worker_epoch, time.time() + c.expires_in)

    tok = Token(first.worker_jwt, first.worker_epoch, time.time() + first.expires_in)
    return Worker(http, session_id, first.api_base_url, tok, refresh=refresh, **worker_kw)


def open_session(http: httpx.Client, creds: CredentialsSource, title: str, cwd: str,
                 base: str = _api.BASE_URL, **worker_kw: Any) -> Worker:
    """Create a session listed on the phone and attach as its worker (not started)."""
    s = _api.create_session(http, creds(), title, cwd, base=base)
    return attach(http, creds, s["id"], base, cwd=cwd, **worker_kw)


def archive(http: httpx.Client, creds: CredentialsSource, session_id: str,
            base: str = _api.BASE_URL) -> None:
    """Archive a session: it leaves the phone's list (409 already archived = ok)."""
    _api.archive_session(http, creds(), session_id, base)
