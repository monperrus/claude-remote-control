"""§4 stream framing."""

from __future__ import annotations

from ccremote._sse import SseEvent, parse_sse


def test_event_before_id_as_sent_by_server() -> None:
    lines = [":keepalive", "", "event: client_event", "id: 2", 'data: {"a":1}', ""]
    assert list(parse_sse(lines)) == [
        SseEvent(None, "keepalive", comment=True),
        SseEvent("client_event", '{"a":1}', "2"),
    ]


def test_multiline_data_and_trailing_frame_without_blank() -> None:
    out = list(parse_sse(["data: a", "data: b", "", "event: x", "data:c"]))
    assert out == [SseEvent(None, "a\nb"), SseEvent("x", "c")]


def test_crlf_and_unknown_fields_ignored() -> None:
    assert list(parse_sse(["retry: 5\r", "event: e\r", "data: d\r", "\r"])) == [SseEvent("e", "d")]
