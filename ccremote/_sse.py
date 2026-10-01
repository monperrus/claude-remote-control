"""Server-sent events parser for /worker/events/stream (REMOTE_CONTROL_API.md §4).

Field order inside a frame is not fixed (the server sends `event:` before `id:`),
comments (`:keepalive`) are surfaced so callers can track liveness.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass


@dataclass(frozen=True)
class SseEvent:
    event: str | None
    data: str
    id: str | None = None
    comment: bool = False


def parse_sse(lines: Iterable[str]) -> Iterator[SseEvent]:
    event: str | None = None
    ident: str | None = None
    data: list[str] = []
    for raw in lines:
        line = raw.rstrip("\r\n")
        if line == "":
            if data or event:
                yield SseEvent(event, "\n".join(data), ident)
            event, ident, data = None, None, []
            continue
        if line.startswith(":"):
            yield SseEvent(None, line[1:].strip(), comment=True)
            continue
        field, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field == "event":
            event = value
        elif field == "data":
            data.append(value)
        elif field == "id":
            ident = value
    if data or event:
        yield SseEvent(event, "\n".join(data), ident)
