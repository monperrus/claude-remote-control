# ccremote

Reference implementation and executable specification of the **Claude Code
Remote Control API**: put a session on your phone (Claude app / claude.ai/code),
push messages to it, receive what you type on the phone.

- 📄 Spec: [REMOTE_CONTROL_API.md](REMOTE_CONTROL_API.md) (reverse-engineered from Claude Code 2.1.286, verified live)
- 🧪 Executable spec: `ccremote.testing` (in-memory `FakeServer`) encodes the server contract, reusable by downstream tests; `tests/` drives the client against it
- 🐍 Library: `ccremote/` — one module per doc section

Unofficial; the API is undocumented and may change.

## Install

```
pip install -e .            # or: pip install -e '.[dev]'
```

Needs a claude.ai login done by Claude Code (`~/.claude/.credentials.json`;
override with `CCREMOTE_CREDENTIALS`). The file is re-read on every call, never refreshed.

## CLI

```
ccremote serve                          # session on the phone, echoes messages back
ccremote serve --exec 'wc -w'           # message on stdin, stdout is the reply
ccremote serve --session cse_… --keep   # reattach to an existing session, don't archive on exit
ccremote env --exec ./bot.sh            # register this machine; start sessions on it from the app
ccremote list [--all] [--json]          # one line per session: … title  (repo machine)
ccremote list --dups                    # only sessions sharing a repo and machine (silent if none)
ccremote archive cse_…
ccremote send cse_… 'hello'           # post on the phone's lane (silent; --json)
ccremote send cse_… 'hi' --platform android   # … taken as typed by you, not by a peer session
```

`serve`/`env` print one line per event, or JSON lines with `--json`.
Ctrl-C (or `--duration S`) goes offline and archives (`serve`) / deregisters (`env`).

## Library

```python
import httpx, ccremote

with httpx.Client(timeout=20) as http:
    w = ccremote.open_session(http, ccremote.from_file(), "my bot", "/tmp",
                              handler=lambda text, payload: f"you said {text!r}")
    w.start()
    print(ccremote.web_url(w.session_id))
    w.say("hello from my machine")            # push
    ok = w.ask_permission("Bash", {"command": "make"}, "Run make")   # prompt on phone
    w.wait()                                   # until archived from the phone / error
```

Inside a handler, a turn can show its steps before the final reply:

```python
tuid = w.post_tool_use("Bash", {"command": "make"})   # tool call card
w.post_tool_result(tuid, "ok", is_error=False)        # its output
w.post_text("built, now testing")                     # assistant text, turn not over
branch = w.ask("which branch?")                       # next phone message is the answer
```

`Worker(model=…, tools=[…])` sets what `system/init` and assistant messages
report. Downstream tests can run against `ccremote.testing.FakeServer`.

`ccremote.list_sessions(http, creds)` lists the account's sessions as the phone does
(`archived=True` adds archived ones); `creds` is `from_file()` or a `Credentials`.

Module map: `_api` endpoints (§2–§6) · `_sse` stream framing (§4) · `_messages`
SDK payloads (§3, §5) · `_worker` heartbeat/SSE/acks/control loop · `_session`
env-less mode · `_environment` environment mode · `_cli`.

## Development

```
pytest -q --cov=ccremote     # fake-server spec tests
pytest -m live               # against api.anthropic.com with your login (creates + archives a session)
ruff check . && mypy ccremote
```
