"""ccremote command line.

  ccremote serve   [--title T] [--session ID] [--exec CMD] [--duration S] [--keep]
  ccremote env     [--machine-name N] [--dir D] [--exec CMD] [--duration S] [--keep]
  ccremote list    [--all] [--dups] [--json]
  ccremote archive ID...
  ccremote send    ID TEXT [--json]

Phone messages are answered by CMD (message on stdin, reply = stdout) or echoed.
`send` posts TEXT on the phone's lane (silent unless --json); Claude Code takes it as
from another session unless --platform names a person's app (android, ios, …).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import socket
import subprocess
import sys
from typing import Any

import httpx

from . import _api
from ._auth import from_file
from ._environment import Environment
from ._session import attach, list_sessions, open_session, web_url
from ._worker import Handler, SessionEnded


def make_handler(cmd: str | None, session_id: str, as_json: bool) -> Handler:
    def handle(text: str, payload: dict[str, Any]) -> str:
        if as_json:
            print(json.dumps({"event": "user", "session_id": session_id, "text": text}),
                  flush=True)
        else:
            print(f"📱 {text}", flush=True)
        if cmd is None:
            return f"echo: {text}"
        p = subprocess.run(cmd, shell=True, input=text, capture_output=True, text=True,
                           check=False, env={**os.environ, "CCREMOTE_SESSION": session_id}, timeout=600)
        out = p.stdout.strip()
        if p.returncode != 0:
            out = f"{out}\n⚠️ exit {p.returncode}: {p.stderr.strip()}".strip()
        return out or "(no output)"

    return handle


def _emit(as_json: bool, obj: dict[str, Any], human: str) -> None:
    print(json.dumps(obj) if as_json else human, flush=True)


def cmd_serve(a: argparse.Namespace, http: httpx.Client) -> int:
    creds = from_file()
    cwd = os.path.abspath(a.cwd)
    holder: dict[str, str] = {}

    def handler(text: str, payload: dict[str, Any]) -> str | None:
        return make_handler(a.exec, holder["sid"], a.json)(text, payload)

    if a.session:
        w = attach(http, creds, a.session, handler=handler, cwd=cwd)
    else:
        w = open_session(http, creds, a.title, cwd, handler=handler)
    holder["sid"] = w.session_id
    w.start()
    _emit(a.json, {"event": "online", "session_id": w.session_id, "url": web_url(w.session_id)},
          f"🟢 {a.title} → {web_url(w.session_id)}")
    try:
        w.wait(a.duration)
    except SessionEnded:
        _emit(a.json, {"event": "ended", "session_id": w.session_id}, "🛑 archived from phone")
        return 0
    except KeyboardInterrupt:
        pass
    finally:
        w.close()
        if not a.keep and not isinstance(w.error, SessionEnded):
            _api.archive_session(http, creds(), w.session_id)
    _emit(a.json, {"event": "offline", "session_id": w.session_id, "archived": not a.keep},
          "⚪ offline" + ("" if a.keep else ", archived"))
    return 0


def cmd_env(a: argparse.Namespace, http: httpx.Client) -> int:
    env = Environment(http, from_file(), a.machine_name, os.path.abspath(a.dir),
                      max_sessions=a.max_sessions,
                      make_worker_kw=lambda sid: {"handler": make_handler(a.exec, sid, a.json)})
    env_id = env.register()
    _emit(a.json, {"event": "registered", "environment_id": env_id},
          f"🟢 environment {a.machine_name} ({env_id}) — start a session on it from the app")
    try:
        env.run(a.duration)
    except KeyboardInterrupt:
        pass
    finally:
        env.close(deregister=not a.keep)
    _emit(a.json, {"event": "closed", "environment_id": env_id, "deregistered": not a.keep},
          "⚪ " + ("offline" if a.keep else "deregistered"))
    return 0


def repo_of(row: dict[str, Any]) -> str:
    """`owner/name` of the session's git repo (REMOTE_CONTROL_API.md §2.4), "" outside one."""
    for o in (row.get("config") or {}).get("outcomes") or []:
        if isinstance(o, dict) and (o.get("git_info") or {}).get("repo"):
            return str(o["git_info"]["repo"])
    return ""


def machine_of(row: dict[str, Any]) -> str:
    """The `machine-id:` tag's value, "" on sessions that predate it."""
    return next((t.removeprefix("machine-id:") for t in row.get("tags") or []
                 if isinstance(t, str) and t.startswith("machine-id:")), "")


def duplicates(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sessions sharing a repo and a machine with another one: two agents on one project,
    whatever their titles say. Rows with an unknown repo or machine are never duplicates."""
    key = [(repo_of(r), machine_of(r)) for r in rows]
    seen: dict[tuple[str, str], int] = {}
    for k in key:
        seen[k] = seen.get(k, 0) + 1
    out = [(k, r) for k, r in zip(key, rows, strict=True) if all(k) and seen[k] > 1]
    return [r for _, r in sorted(out, key=lambda kr: kr[0])]


def cmd_list(a: argparse.Namespace, http: httpx.Client) -> int:
    rows = [r for r in list_sessions(http, from_file())
            if a.all or r.get("environment_kind") == "bridge"]
    if a.dups:
        rows = duplicates(rows)
    if a.json:
        if rows or not a.dups:
            print(json.dumps(rows, indent=1))
        return 0
    for r in rows:
        dot = "🟢" if r.get("connection_status") == "connected" else "⚪"
        where = " ".join(x for x in (repo_of(r), machine_of(r)[:8]) if x)
        print(f"{dot} {r['id']}  {r.get('worker_status', ''):<12} {r.get('title', '')}"
              + (f"  ({where})" if where else ""))
    return 0


def cmd_archive(a: argparse.Namespace, http: httpx.Client) -> int:
    creds = from_file()
    for sid in a.ids:
        _api.archive_session(http, creds(), sid)
        if a.json:
            print(json.dumps({"event": "archived", "session_id": sid}))
    return 0


def cmd_send(a: argparse.Namespace, http: httpx.Client) -> int:
    r = _api.send_user_message(http, from_file()(), a.id, a.text, client_platform=a.platform)
    if a.json:
        print(json.dumps({"event": "sent", "session_id": a.id, **r}))
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ccremote", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--json", action="store_true", help="JSON lines on stdout")

    s = sub.add_parser("serve", help="put a session on the phone and answer it")
    s.add_argument("--title", default=f"ccremote@{socket.gethostname()}")
    s.add_argument("--session", help="reattach to an existing cse_… session")
    s.add_argument("--cwd", default=".")
    s.add_argument("--exec", help="shell command: message on stdin, reply on stdout")
    s.add_argument("--duration", type=float, help="seconds before going offline")
    s.add_argument("--keep", action="store_true", help="don't archive on exit")
    common(s)

    e = sub.add_parser("env", help="register this machine; the phone starts sessions on it")
    e.add_argument("--machine-name", default=socket.gethostname())
    e.add_argument("--dir", default=".")
    e.add_argument("--max-sessions", type=int, default=1)
    e.add_argument("--exec")
    e.add_argument("--duration", type=float)
    e.add_argument("--keep", action="store_true", help="mark offline instead of deregistering")
    common(e)

    li = sub.add_parser("list", help="list Remote Control sessions")
    li.add_argument("--all", action="store_true", help="include cloud sessions")
    li.add_argument("--dups", action="store_true",
                    help="only sessions sharing a repo and machine with another (silent if none)")
    common(li)

    ar = sub.add_parser("archive", help="archive sessions")
    ar.add_argument("ids", nargs="+")
    common(ar)

    se = sub.add_parser("send", help="post a message on the phone's lane")
    se.add_argument("id", help="cse_… session")
    se.add_argument("text")
    se.add_argument("--platform", choices=_api.HUMAN_PLATFORMS,
                    help="anthropic-client-platform: Claude Code takes the text as typed "
                         "by you in that app (default: none, a message from another session)")
    common(se)
    return p


def make_client() -> httpx.Client:
    return httpx.Client(timeout=20)


def main(argv: list[str] | None = None) -> int:
    a = parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO if a.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(message)s")
    with make_client() as http:
        try:
            return {"serve": cmd_serve, "env": cmd_env, "list": cmd_list,
                    "archive": cmd_archive, "send": cmd_send}[a.cmd](a, http)
        except _api.ApiError as err:
            print(f"❌ {err}", file=sys.stderr)
            return 1


if __name__ == "__main__":
    sys.exit(main())
