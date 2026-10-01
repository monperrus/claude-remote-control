from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from ccremote import Credentials
from ccremote.testing import OAUTH, TRUSTED, FakeServer


@pytest.fixture
def server() -> FakeServer:
    return FakeServer()


@pytest.fixture
def creds() -> Iterator[object]:
    yield lambda: Credentials(OAUTH, TRUSTED)


@pytest.fixture
def creds_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    p = tmp_path / "credentials.json"
    p.write_text(json.dumps({"claudeAiOauth": {"accessToken": OAUTH},
                             "trustedDeviceToken": TRUSTED}))
    monkeypatch.setenv("CCREMOTE_CREDENTIALS", str(p))
    return p
