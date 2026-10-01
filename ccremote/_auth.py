"""Credentials for Remote Control (REMOTE_CONTROL_API.md §1).

The OAuth access token and the trusted-device token come from Claude Code's
credentials file. They are re-read on every call: Claude Code refreshes the
OAuth token in place, and refreshing it ourselves would rotate the refresh
token and log Claude Code out.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

DEFAULT_CREDENTIALS = Path.home() / ".claude" / ".credentials.json"


@dataclass(frozen=True)
class Credentials:
    access_token: str
    trusted_device_token: str | None = None


CredentialsSource = Callable[[], Credentials]


def from_file(path: Path | None = None) -> CredentialsSource:
    """Read Claude Code's credentials file anew on every call."""
    p = path or Path(os.environ.get("CCREMOTE_CREDENTIALS", DEFAULT_CREDENTIALS))

    def load() -> Credentials:
        data = json.loads(p.read_text())
        return Credentials(
            access_token=data["claudeAiOauth"]["accessToken"],
            trusted_device_token=data.get("trustedDeviceToken"),
        )

    return load
