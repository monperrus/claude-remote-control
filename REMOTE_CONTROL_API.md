# Claude Code Remote Control API

Reverse-engineered from Claude Code **2.1.286** (`bin/claude.exe`, Bun bundle) and
verified live against `api.anthropic.com` on 2026-10-01. Undocumented and
unsupported; field names and gates may change with any release.

Remote Control lets a process on your machine show up as a session in the
Claude app / claude.ai/code, push transcript events to it, and receive the
messages you type on your phone. There are two ways in:

- **Env-less session ("v2", what `/remote-control` in a REPL uses)** — you create
  the session yourself and attach as its *worker*. Simplest. ✅ verified live.
- **Environment ("bridge", what `claude remote-control` uses)** — you register
  your machine as an *environment*; the phone starts sessions on it and you
  pick them up by long-polling for *work*. Needed if you want the phone to
  start new sessions on your machine.

Both end in the same place: a **CCR v2 worker** talking to
`{api_base_url}/v1/code/sessions/{cse_id}/worker/*`.

## 1. Auth & common headers

| Credential | Where from | Used for |
|---|---|---|
| OAuth access token | `~/.claude/.credentials.json` → `claudeAiOauth.accessToken` (claude.ai login, scope `user:sessions:claude_code`) | session create, `/bridge`, environment register, archive |
| Trusted-device token | same file → `trustedDeviceToken`, when present | header `X-Trusted-Device-Token`; required on sessions with `security_tier: "elevated"` (archive, events, client lane). On 2026-11-12 a Pro account's sessions were `standard` (all of this worked without the token), a Team account's `elevated` (even `/bridge` → 403 `untrusted_device`). `claude auth login` stores no token; `/login` in the REPL enrolls the device (`POST /api/auth/trusted_devices`) and stores it |
| `worker_jwt` / `session_ingress_token` (`sk-ant-si-…`) | `/bridge` response, or decoded work secret | every `/worker/*` call |
| `environment_secret` | environment register response | `work/poll` |

Headers on every call:

```
Authorization: Bearer <token>
Content-Type: application/json
anthropic-version: 2023-06-01
User-Agent: claude-cli/2.1.286 (external, cli)      # any UA works
```

Environment endpoints additionally send
`anthropic-beta: environments-2025-11-01` and `x-environment-runner-version: <cc version>`.
Legacy `/v1/sessions/session_*` endpoints need `anthropic-beta: ccr-byoc-2025-07-29`
and `x-organization-uuid`.

IDs: the same session is `cse_XXXX` on `/v1/code/sessions` and `session_XXXX`
on legacy `/v1/sessions` (swap the prefix). Base URL `https://api.anthropic.com`.

## 2. Appear in the session list (env-less, recommended)

### 2.1 Create the session

```
POST /v1/code/sessions          (OAuth token)
{
  "title": "my thing",
  "bridge": {},                         // marks it as a Remote Control session
  "config": { "cwd": "/path", "model": "claude-opus-5-5" },   // model optional
  "tags": ["..."],                      // optional
  "session_grouping_id": "..."          // optional (Project)
}
→ 200 { "session": { "id": "cse_01…", "environment_kind": "bridge",
        "session_url": "https://claude.ai/code/cshk_…", "status": "active",
        "connection_status": "disconnected", "worker_status": "WORKER_STATUS_UNSPECIFIED", … } }
```

The session is now in the list on phone/web, shown as disconnected.
Optional `config.sources` / `outcomes` carry git repo + branch context.

### 2.2 Get worker credentials

```
POST /v1/code/sessions/{cse_id}/bridge   (OAuth token, + X-Trusted-Device-Token if you have it)
{}
→ 200 { "worker_jwt": "sk-ant-si-…", "expires_in": 46800,
        "api_base_url": "https://api.anthropic.com", "worker_epoch": "1" }
```

- `worker_epoch` arrives as a string; parse to int. Every `/worker*` write must
  carry it. Calling `/bridge` again **bumps the epoch** and supersedes the
  previous worker (old one gets `409`).
- Refresh: call `/bridge` again before `expires_in` runs out (CC refreshes
  `token_refresh_buffer_ms` early), adopt the new JWT + epoch.
- 403 with `error.resource: "untrusted_device"` → send the trusted-device token.

Session base for everything below: `S = {api_base_url}/v1/code/sessions/{cse_id}`.

### 2.3 Go online

```
PUT  S/worker            (worker_jwt)
{ "worker_status": "idle", "worker_epoch": 1,
  "external_metadata": { "pending_action": null, "pending_actions": null, "task_summary": null } }
→ 200 {}

POST S/worker/heartbeat  (worker_jwt)
{ "session_id": "cse_…", "worker_epoch": 1 }
→ 200 { "heartbeat_interval_seconds": 20 }
```

Keep heartbeating at the advised interval (default 20 s) and keep the SSE
stream (§4) open: the session then reads `connection_status: "connected"`.
`GET S/worker` returns current `{worker: {worker_status, worker_epoch, external_metadata, internal_metadata}}`
(useful to restore state after a restart).

Worker status values for `PUT S/worker`: `idle` | `running` | `requires_action`.
With `requires_action` also send
`requires_action_details: {tool_name, action_description, request_id, tool_use_id, display_tool_name?, raw_command?}` —
this is what makes the phone show "needs your approval".
Other `PUT S/worker` fields: `external_metadata` (merged), `internal_metadata`,
`connection_status: "disconnected"` (sent on clean shutdown).

### 2.4 Rename / archive

```
PUT  /v1/code/sessions/{cse_id}           { "title": "new title" }   (OAuth)
POST /v1/code/sessions/{cse_id}/archive   {}   (OAuth [+ X-Trusted-Device-Token if elevated]; 409 = already archived)
POST /v1/code/sessions/{cse_id}/unarchive {}   (reattach to an old session)
GET  /v1/code/sessions/{cse_id}           → { "response_shape": {…session…} }
GET  /v1/code/sessions?limit=100[&cursor=]  → { "data": [session…], "next_cursor": … }
GET  /v1/code/sessions/{cse_id}/events?limit=20&sort_order=asc|desc[&cursor=]
     (OAuth [+ X-Trusted-Device-Token if elevated, else 403]) → { "data": [ {event_type, payload, …} ] }
```

The events endpoint returns the whole transcript: both directions, including the
control requests and responses.

The list returns archived sessions too: filter on `status != "archived"` for what the
phone shows. `connection_status` is not a liveness signal on an archived session. It
keeps the last value its worker set, and a worker that died without the clean-shutdown
`PUT S/worker {connection_status: "disconnected"}` leaves `"connected"` behind. Observed
on one account (2026-12-12): 324 of 419 archived sessions read `"connected"`.
Each row names its project and machine, which tells sessions on the same work apart
when titles differ. The repo is `config.outcomes[].git_info.repo` (`owner/name`), absent
outside a git repo. The machine is a `machine-id:<uuid>` entry in `tags`, absent on
older sessions.

## 3. Push messages (worker → phone)

```
POST S/worker/events     (worker_jwt)
{ "worker_epoch": 1,
  "events": [ { "payload": <SDK message>, "ephemeral": false } ] }
→ 200 { "has_subscribers": false,
        "results": [ { "event_id": "…", "sequence_num": "1", "duplicate": false } ] }
```

- `payload` is a Claude Agent SDK **stream-json output message** (what
  `claude -p --output-format stream-json` prints), plus a `uuid` (required;
  server dedupes on it → `duplicate: true`). Batches of up to 100 events / 10 MB.
- `has_subscribers` tells you whether a phone/web client is currently watching.
- `ephemeral: true` events (partial `stream_event` deltas, `keep_alive`) are
  shown live but not persisted.

Minimal assistant message (verified rendering):

```json
{ "type": "assistant", "uuid": "<uuid4>", "session_id": "cse_…", "parent_tool_use_id": null,
  "message": { "id": "msg_…", "type": "message", "role": "assistant", "model": "…",
    "content": [ { "type": "text", "text": "Hello from my machine" } ],
    "stop_reason": "end_turn", "stop_sequence": null,
    "usage": { "input_tokens": 0, "output_tokens": 0 } } }
```

Other payload types CC sends: `system` (`subtype: "init"` with model/tools/cwd;
`task_started`/`task_notification`/…), `user` (echo of prompts and
`tool_result`s), `result` (`subtype: "success"`, end of turn), `stream_event`
(ephemeral token deltas), `control_request` (see §5), `keep_alive`.

Related lanes (same body shape): `POST S/worker/internal-events` (CC's private
transcript copy, not shown to the user), `POST S/worker/diagnostics`.

## 4. Receive messages (phone → worker)

```
GET S/worker/events/stream   (worker_jwt)
Accept: text/event-stream
[Last-Event-ID: <seq>]          // resume
?from_sequence_num=<seq>        // resume (CC sends both)
```

Response headers include `x-ccr-session-writers: v=1; owner_account_only=true`.
Frames:

Real frames received from the Android app (2026-10-01, ✅ verified), in arrival order
when the phone opens the session and you type "yes":

```
:keepalive

event: client_event
id: 2
data: {"event_id":"3f7d…","sequence_num":"2","event_type":"control_request","source":"client",
       "payload":{"type":"control_request","request_id":"2823…","uuid":"3f7d…",
                  "request":{"subtype":"initialize","promptSuggestions":true}},
       "created_at":"2026-10-01T05:32:20.733265Z",
       "device_attestation_status":"DEVICE_ATTESTATION_STATUS_VERIFIED",
       "device_attestation_credential_tagged_id":"tdcred_…"}

event: client_event
id: 3
data: {"event_id":"f294…","sequence_num":"3","event_type":"user","source":"client",
       "payload":{"type":"user","uuid":"f294…",
                  "message":{"role":"user","content":"yes"},
                  "client_platform":"android","priority":"later",
                  "server_received_wall_ms":1790832745023,"trace_context":"00-…"},
       "created_at":"…", "device_attestation_status":"…", …}

event: client_event
id: 4
data: {…"event_type":"control_request","payload":{"type":"control_request",
       "request":{"subtype":"mcp_set_servers","servers":{"Claude_Code_Remote":{"headers":{…},"tools":[…]}}}}}

event: ephemeral_event
data: {"event_type":"heartbeat_probe" | "owner_present", …}
```

- Only `event: client_event` carries messages; `payload` is an SDK
  **stream-json input message**: `user` (string or content blocks, may include
  images) or `control_request` / `control_response` (§5).
- `sequence_num` is a **string**; `payload.uuid == event_id` for client events.
- The user's text is `payload.message.content`. Ignore the extra keys
  (`client_platform`, `priority`, `trace_context`, `server_received_wall_ms`).
- The phone sends `initialize` (and `mcp_set_servers`) each time it opens the session.
  Answer each with a `control_response` (§5), or the app may wait on it.
- Track the highest `id` and reconnect with it after drops; the stream ends
  periodically by design — just reconnect (CC backs off with jitter).
- Ignore `control_request`s with `source: "worker"` (your own echoes).
- A `heartbeat_probe` ephemeral means "beat now": send `/worker/heartbeat` immediately.

Acknowledge delivery (drives the read/delivered ticks on the phone):

```
POST S/worker/events/delivery   (worker_jwt)
{ "worker_epoch": 1, "updates": [ { "event_id": "…", "status": "received" } ] }
```

Statuses in order: `received` → `processing` (turn started) → `processed`.
Unacked user events are redelivered after reconnect.

### 4.1 Send as the phone (client lane)

What the app does when you type: any process holding the claude.ai login can
do the same, which makes scripted end-to-end tests possible without a phone.
✅ verified live 2026-10-01.

```
POST /v1/code/sessions/{cse_id}/events   (OAuth [+ X-Trusted-Device-Token if elevated])
{ "events": [ { "event_type": "user",
                "payload": { "type": "user", "uuid": "<uuid4>",
                             "message": { "role": "user", "content": "hello" } } } ] }
→ 200 { "attestation_feedback": null,
        "results": [ { "event_id": "…", "sequence_num": "7", "duplicate": false } ] }
```

- The worker receives it on its stream as a `client_event` with
  `source: "client"`, exactly like a phone message.
- `event_type` is required (400 `events[0]: event_type is required`), and the
  bare payload is refused (400 `message: Extra inputs are not permitted`).
- No trusted-device token on an elevated session (Team plans) → 403 `elevated session requires a trusted
  device`, also on `/bridge`. A `standard` session (Pro plan) needs none (✅ 2026-11-12).
- Archived session → 409 `session_not_active`.
- Control requests use the same lane: `event_type: "control_request"`, payload
  `{type: "control_request", request_id, uuid, request: {subtype: "interrupt"}}`;
  the worker gets it as a `client_event` with `source: "client"`
  (✅ verified live 2026-11-10, `_api.send_control_request`).
- **Who typed it.** The server drops any `client_platform` in the payload and stamps
  the `anthropic-client-platform` request header instead. Claude Code (2.1.322) treats a
  user message as typed by a person only when that value is `ios`, `android`,
  `web_claude_ai` or `desktop_app`. With no header or another value it wraps the text as
  "Another Claude session sent a message" and treats it as a peer request, which cannot
  approve a pending permission prompt (✅ verified live 2026-11-10).

## 5. Control messages (both directions)

Same envelope as the SDK control protocol.

Phone → worker (`payload.type == "control_request"`):

```json
{ "type": "control_request", "request_id": "…",
  "request": { "subtype": "interrupt" } }
```

Seen from the phone in practice: `initialize`, `mcp_set_servers` (✅ verified).
Handled by CC per the code: `interrupt`, `set_permission_mode`, `set_model`,
`end_session` (archived from the phone, so stop), plus many UI/file subtypes
(`get_status`, `read_file`, `file_suggestions`, `get_workspace_diff`,
`rewind_conversation`, …). Answers to `can_use_tool` come back as `control_response`.
A minimal client can answer every unknown subtype with `subtype: "success"`
and an empty `response` (or `error`).
Reply by posting to `/worker/events`:

```json
{ "type": "control_response",
  "response": { "subtype": "success", "request_id": "…", "response": {} } }
```

(`subtype: "error"`, `error: "…"` for failures.)

Worker → phone permission prompt: post a `control_request`
`{subtype: "can_use_tool", tool_name, input, tool_use_id, …}` event **and**
`PUT S/worker {worker_status: "requires_action", requires_action_details: …}`.
The phone answers with a `control_response` (client lane, §4.1):

```json
{ "type": "control_response", "uuid": "<uuid4>",
  "response": { "subtype": "success", "request_id": "<the can_use_tool request_id>",
    "response": { "behavior": "allow", "toolUseID": "<tool_use_id>", "tool_name": "Bash",
                  "updatedInput": { "command": "ls -la" } } } }
```

(✅ seen from the Android app.) Deny is `{behavior: "deny", message, toolUseID, tool_name}`;
Claude gets *message* as the reason.
`AskUserQuestion` comes as a `can_use_tool` with `requires_user_interaction: true`;
answer it with `allow` and `updatedInput` = the input plus
`answers: {<question text>: <chosen label or free text>}`.
(✅ allow, deny and AskUserQuestion verified live 2026-11-10 against Claude Code 2.1.322,
with `anthropic-client-platform: web_claude_ai`; see ccremote-tui.)
When the prompt is answered in the terminal instead, the worker posts its own
`control_response` for that `request_id` and a `control_cancel_request`, so a client
knows the prompt is gone. A worker you write yourself puts its status back to `running`
after the answer.

## 6. Environment mode (phone starts sessions on your machine)

What `claude remote-control` does. Your machine is listed as an environment;
sessions started on it from the phone become work items. ✅ Verified live: register →
empty poll → deregister (`tests/test_live.py`), and a session started from the phone on
the environment, picked up and answered (`ccremote env`, 2026-10-01).

```
POST /v1/environments/bridge          (OAuth; + beta environments-2025-11-01)
{ "machine_name": "laptop", "directory": "/repo", "branch": "main",
  "git_repo_url": "…", "max_sessions": 1,
  "metadata": { "worker_type": "…" },
  "environment_id": "env_…"           // optional: re-register in place
}
→ 200 { "environment_id": "env_…", "environment_secret": "…" }
  409 error_code=… "This folder is already served by another Claude Code on this device"
```

Loop:

```
GET  /v1/environments/{env}/work/poll?reclaim_older_than_ms=5000&poll_interval_ms=2000
     (Bearer environment_secret) → 200 null (no work) | work item
POST /v1/environments/{env}/work/{work_id}/ack        {}            (Bearer session_ingress_token)
POST /v1/environments/{env}/work/{work_id}/heartbeat  {}  → {lease_extended, state}
POST /v1/environments/{env}/work/{work_id}/stop       {"force": bool}
POST /v1/environments/{env}/bridge/reconnect          {"session_id": "…"}   (re-queue after re-register)
POST /v1/environments/bridge/{env}/offline            (on exit, keep env)
DELETE /v1/environments/bridge/{env}                  (deregister)
```

Work item: `{ "id", "state", "secret", "data": { "type": "session" | "healthcheck", "id": "<session id>" } }`.
`secret` is base64url JSON:

```json
{ "version": 1, "session_ingress_token": "sk-ant-si-…", "api_base_url": "https://api.anthropic.com",
  "claude_code_args": {…}, "mcp_config": {…}, "auto_mode_environment": [...], "worktree": false }
```

Then: `POST {api_base_url}/v1/code/sessions/{id}/worker/register {}` (Bearer
`session_ingress_token`) → `{worker_epoch}`, and continue exactly as §2.3–§5
with `session_ingress_token` as the worker token. A repeat work item for a
session you already run just carries a fresh token.

Poll cadence defaults: 2 s idle / partial capacity, 10 min at capacity;
401 → re-register (up to 3×), 404/410 → environment expired, 429 → honour `retry-after`.

## 7. Errors that matter

- `409` on any `/worker*` → epoch superseded (someone called `/bridge` again or
  another worker registered). Reasons: `epoch_conflict`, `superseded_by_worker`,
  `session_not_active` (archived), `epoch_stale`. Stop or re-`/bridge`.
- `401` on worker calls → JWT expired: re-`/bridge` (env-less) or wait for the
  next work item (env mode).
- `403 untrusted_device` → add `X-Trusted-Device-Token`.
- 4xx on `/worker/events` drops the batch (CC drops ephemerals first, retries durable).

## 8. Reference implementation

The `ccremote` package in this repo implements this document, one module per section:
`_api.py` (§2–§6, one function per endpoint), `_sse.py` (§4 framing),
`_messages.py` (§3/§5 payloads), `_worker.py` (§2.3–§5 loops), `_session.py`
(env-less), `_environment.py` (§6). `ccremote/testing.py` is the server side of this
contract as code: the test suite is the executable spec.

```
ccremote serve --exec 'tr a-z A-Z'   # session on the phone, replies in upper case
ccremote env                          # environment mode
pytest -m live                        # check this document against the real API
```

Source map (2.1.286 bundle module → role): bridge API client = environment
register/poll/ack; `CCRClient` = `/worker`, `/worker/events`, delivery,
heartbeat; `SSETransport` = `/worker/events/stream`; code-session helpers =
`POST /v1/code/sessions`, `/bridge`, archive.
