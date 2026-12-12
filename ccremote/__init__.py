"""ccremote — reference implementation of the Claude Code Remote Control API.

Every module maps to a section of REMOTE_CONTROL_API.md:
`_api` (endpoints), `_sse` (stream framing), `_messages` (payloads),
`_worker` (worker loop), `_session` (env-less), `_environment` (environment mode).
"""

from __future__ import annotations

from ._api import ApiError, WorkerCredentials
from ._auth import Credentials, CredentialsSource, from_file
from ._environment import Environment
from ._session import archive, attach, list_sessions, open_session, web_url
from ._worker import EpochSuperseded, SessionEnded, Token, Worker

__all__ = [
    "ApiError", "Credentials", "CredentialsSource", "Environment", "EpochSuperseded",
    "SessionEnded", "Token", "Worker", "WorkerCredentials", "archive", "attach", "from_file",
    "list_sessions", "open_session", "web_url",
]
