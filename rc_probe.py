"""Live probe of the env-less Remote Control (CCR v2) protocol.

Usage: python3 rc_probe.py [LISTEN_SECONDS] [--keep]
See REMOTE_CONTROL_API.md.
"""
from __future__ import annotations

import json
import sys
import threading
import time
import uuid

import httpx

BASE = "https://api.anthropic.com"
creds = json.load(open("/home/martin/.claude/.credentials.json"))
TOKEN = creds["claudeAiOauth"]["accessToken"]
TDT = creds.get("trustedDeviceToken")


def h(tok: str, extra: dict | None = None) -> dict:
    d = {
        "Authorization": f"Bearer {tok}",
        "Content-Type": "application/json",
        "anthropic-version": "2023-06-01",
        "User-Agent": "claude-cli/2.1.286 (external, cli)",
    }
    d.update(extra or {})
    return d


def show(label, r):
    body = r.text[:600]
    for k in ("worker_jwt",):
        try:
            j = r.json()
            if k in j:
                j[k] = j[k][:12] + "...(redacted)"
            body = json.dumps(j)[:900]
        except Exception:
            pass
    print(f"== {label}: {r.status_code} {body}")


c = httpx.Client(timeout=20)
r = c.post(f"{BASE}/v1/code/sessions", headers=h(TOKEN),
           json={"title": "rc-probe (safe to delete)", "bridge": {},
                 "config": {"cwd": "/tmp/rc-probe"}})
show("create", r)
sid = r.json()["session"]["id"]
print("session web id:", "session_" + sid[4:])

extra = {"X-Trusted-Device-Token": TDT} if TDT else {}
r = c.post(f"{BASE}/v1/code/sessions/{sid}/bridge", headers=h(TOKEN, extra), json={})
show("bridge", r)
b = r.json()
jwt, epoch, api = b["worker_jwt"], int(b["worker_epoch"]), b["api_base_url"]
S = f"{api.rstrip('/')}/v1/code/sessions/{sid}"
print("session base:", S, "epoch", epoch, "expires_in", b["expires_in"])

r = c.get(f"{S}/worker", headers=h(jwt)); show("GET worker", r)
r = c.put(f"{S}/worker", headers=h(jwt), json={
    "worker_status": "idle", "worker_epoch": epoch,
    "external_metadata": {"pending_action": None, "pending_actions": None, "task_summary": None}})
show("PUT worker", r)
r = c.post(f"{S}/worker/heartbeat", headers=h(jwt), json={"session_id": sid, "worker_epoch": epoch})
show("heartbeat", r)

events = [{"payload": {"type": "assistant", "uuid": str(uuid.uuid4()), "session_id": sid,
                       "parent_tool_use_id": None,
                       "message": {"id": "msg_" + uuid.uuid4().hex[:24], "type": "message",
                                   "role": "assistant", "model": "external",
                                   "content": [{"type": "text", "text": "Hello from rc-probe. Reply to me from the phone."}],
                                   "stop_reason": "end_turn", "stop_sequence": None,
                                   "usage": {"input_tokens": 0, "output_tokens": 0}}}}]
r = c.post(f"{S}/worker/events", headers=h(jwt), json={"worker_epoch": epoch, "events": events})
show("POST events", r)

wait = int(sys.argv[1]) if len(sys.argv) > 1 else 15
stop = time.time() + wait


def beat():
    while time.time() < stop:
        time.sleep(15)
        rr = c.post(f"{S}/worker/heartbeat", headers=h(jwt), json={"session_id": sid, "worker_epoch": epoch})
        print("   heartbeat", rr.status_code, rr.text[:200], flush=True)


threading.Thread(target=beat, daemon=True).start()
print(f"== SSE for {wait}s", flush=True)
try:
    with httpx.stream("GET", f"{S}/worker/events/stream", headers={**h(jwt), "Accept": "text/event-stream"},
                      timeout=httpx.Timeout(10, read=wait)) as s:
        print("   SSE status", s.status_code, dict((k, v) for k, v in s.headers.items() if k.lower().startswith(("x-", "content-type"))))
        for line in s.iter_lines():
            if line:
                print("   SSE>", line[:4000], flush=True)
                if line.startswith("data:"):
                    try:
                        ev = json.loads(line[5:])
                        if "event_id" in ev:
                            rr = c.post(f"{S}/worker/events/delivery", headers=h(jwt), json={
                                "worker_epoch": epoch, "updates": [{"event_id": ev["event_id"], "status": "processed"}]})
                            print("   delivery", rr.status_code, rr.text[:200])
                    except Exception as e:
                        print("   parse err", e)
            if time.time() > stop:
                break
except httpx.ReadTimeout:
    print("   SSE read timeout")

r = c.get(f"{BASE}/v1/code/sessions/{sid}", headers=h(TOKEN)); show("GET session", r)
r = c.put(f"{S}/worker", headers=h(jwt), json={"worker_epoch": epoch, "connection_status": "disconnected"})
show("PUT worker disconnected", r)
if "--keep" not in sys.argv:
    r = c.post(f"{BASE}/v1/code/sessions/{sid}/archive", headers=h(TOKEN, extra), json={}); show("archive", r)
