# `galene.session-turn/1` — native session-turn protocol (normative)

Status: version 1, introduced with Core 2.0.7. Source of truth for the payload
schemas: `backend/models/sessions/turns/` (`request.py`, `events.py`,
`result.py`, `errors.py`); the only producer of the wire is
`backend/core/turns/native/renderer.py`. Where this document and the models
disagree, the models win and this document is a bug.

The key words MUST, MUST NOT, SHOULD and MAY are used as in RFC 2119.

## 1. Routes

| Method | Path | Permission | Purpose |
|---|---|---|---|
| POST | `/sessions/{session_id}/turns` | `response.create` | Create a turn (new user input, client-tool results, or retry of the failed user turn). SSE when `stream: true`. |
| POST | `/sessions/{session_id}/turns/{turn_id}/cancel` | `response.create` | Cancel one turn (stop fence). Does not pause the goal. |
| GET | `/sessions/{session_id}/turns/{turn_id}` | `session.goal.get` | Status and `TurnResult` of a turn. |
| GET | `/sessions/{session_id}/execution/stream` | `session.goal.get` | Attach to / resume the active turn or `?turn_id=`. |
| POST | `/sessions/{session_id}/execution/stop` | unchanged | Session stop and goal pause. |

The caller is the session owner, or presents `X-Galene-Session-Execution-Assertion`
(action `manage` for create/cancel, `read` for GET/stream). Anyone else, including a
caller whose assertion is invalid, gets 404 `SESSION_NOT_FOUND` with the same body as
an unknown id (`{"detail": "Session not found"}` on `execution/stop`): these routes
never reveal that another user's session exists. Only the owner sees 403 `FORBIDDEN`
for an invalid assertion. `turn_id` is Core's response UUID without prefix.

## 2. Request `SessionTurnRequest`

Unknown fields are rejected (400 `INVALID_REQUEST`). Field names are snake_case.

| Field | Type | Rule |
|---|---|---|
| `input` | list of items, default `[]` | Empty **only** with `retry_failed_turn: true`; at most one `message`; `tool_result.call_id` values unique. |
| `retry_failed_turn` | bool, default false | With `true`, `input` MUST be empty. Re-runs the session's failed user turn in place: the message armed by `POST /sessions/{id}/regenerate`, else the session's last message when it is a user message whose turn failed. With neither, 400 `INVALID_REQUEST` and nothing is stored (also when another turn consumed the failed message before the retry started). |
| `model` | string or null | Override (session continuation model > personal-agent override > this field). |
| `instructions` | string or null | Appended to the agent prompt. |
| `reasoning` | `{effort: off\|minimal\|low\|medium\|high\|xhigh\|max}` or null | Validated against the model. |
| `temperature`, `top_p`, `max_output_tokens` | number / number 0..1 / int | As for `/v1/chat`. |
| `max_total_output_tokens` | int 1..65536 or null | Output budget across the rounds of the turn. |
| `client_tools` | list of `{name, description?, parameters?}` | Advertised, never executed by Core. Names unique, not starting with `_galene_`. |
| `tool_choice` | `"auto"` \| `"none"` | `none` strips agent tools, skills and file search. |
| `attachment_ids` | list of strings | Session attachments for this turn. |
| `selected_skills` | list of `{skill_id, name, args?}` | Skills to preload. |
| `text_projection` | `"pending"` or null | Defers the memory summary. |
| `metadata` | map string→string | At most 16 keys, key 1..64 characters, value at most 512. Opaque; echoed in `TurnResult.metadata`. |
| `stream` | bool, default false | SSE when true. |

Input items (discriminated on `type`):

* `{"type":"message","role":"user","content": "text" | [{"type":"text","text":"..."}]}`
* `{"type":"tool_result","call_id":"...","output":"...","status"?: "completed"|"skipped"}`

Headers: `Idempotency-Key`, `X-Galene-Session-Execution-Assertion`,
`X-Galene-Inherited-Lease-Capability`, `X-Galene-Application-Scope`,
`X-Galene-Trace-Id` / `-Parent-Span-Id` / `-Correlation-Id`, optional
`X-Galene-Protocol-Version: 1`.

## 3. Responses

| Case | Status | Body |
|---|---|---|
| `stream: false`, turn ended | 200 | `TurnResult` |
| Goal paused, tool answer queued | 202 | `{"object":"session.turn","id","session_id","status":"queued","queued_reason":"goal_paused"}` (no stream is opened, also with `stream: true`) |
| `stream: true` | 200 `text/event-stream` | headers `X-Galene-Turn-Id`, `X-Galene-Protocol-Version: 1`, `X-Galene-Trace-Id`, `Cache-Control: no-cache`, `X-Accel-Buffering: no` |
| Failure before admission | 4xx/5xx | error envelope (§6) |
| Cancel accepted | 202 | `{"object":"session.turn","id","status":"cancelling"}`; already terminal → 200 with the current status; unknown → 404 `TURN_NOT_FOUND`. 202 means the stop is stored and the turn's run was asked to stop; the outcome is the turn's `done` (or `GET .../turns/{turn_id}`): `cancelled` with the text streamed until the cancel reached the run (no `token` or `reasoning` frame of the cut model call follows that point, so the frames before `done` hold exactly that text), or, when the model call had already returned by then, the whole answer (`cancelled` while the answer is being stored, `completed` once it is stored) |

## 4. `TurnResult` (`object: "session.turn"`)

The non-stream body, `done.turn` and the body of `GET .../turns/{turn_id}`.

| Field | Meaning |
|---|---|
| `id`, `session_id` | Turn and session ids. |
| `status` | `queued`, `in_progress`, `completed`, `requires_action`, `incomplete`, `cancelled`, `failed`. `done` carries only `completed`, `requires_action`, `incomplete`, `cancelled`. |
| `model`, `created_at`, `completed_at` | `provider:model`; unix seconds (`completed_at` may be null). |
| `output_text` | Final assistant text. |
| `output` | Items in order: `message {id, round, phase: commentary\|final_answer, text}`, `reasoning {id, round, text}`, `tool_call {item_id, call_id, name, arguments, executor: server\|client, status: pending\|success\|error\|cancelled, output, duration_ms, subagent, delegation}`. Built-in searches are internal and not listed. |
| `pending_tool_calls` | `[{item_id, call_id, name, arguments}]`, only with `requires_action`. |
| `stop_reason`, `incomplete_details` | `incomplete_details.reason ∈ max_output_tokens \| output_budget_exhausted \| context_length \| context_window_too_small \| tool_failure \| max_tool_turns`, plus `required_tokens`/`available_tokens` when known. |
| `usage` | `{input_tokens, output_tokens, total_tokens, cached_input_tokens, cache_write_tokens, reasoning_tokens}` (0 when unknown). |
| `session_message_id` | Id of the assistant message stored for the turn. |
| `citations`, `delegation_provenance`, `tool_execution_results` | As stored by the engine. |
| `error` | `{code, message}` or null. |
| `metadata` | Echo of the request metadata. |
| `result_detail` | `full`, or `summary` when `GET` rebuilt the result from the transcript after the workflow history expired. `done` and non-stream bodies are always `full`. |

`requires_action` rule: the turn's output function calls whose name is a client
tool or a client-executed tool, plus the call ids of pending personal-resource
operations (the coordinator's rule). The client answers with a new turn whose
`input` holds one `tool_result` per pending call.

## 5. Event stream

### 5.1 Framing

```
id: <cursor>
event: <type>
data: <compact JSON object with "type" equal to <type>>

```

UTF-8, JSON without ASCII escaping, one `data:` line per frame. A
`: keep-alive` comment is written after 15 s without an event. Clients MUST
ignore comments, unknown event types and unknown fields.

Cursor: `<offset>.<k>` where `<offset>` is the turn's Workflow Stream offset
and `<k>` the index of the frame rendered from that item; `p.<n>` for prelude
frames written before the workflow exists. Cursors are opaque to clients and
strictly increasing within a stream.

**Exactly one terminal event** (`done` or `error`) ends every stream, also when
Core fails internally after the first byte. A stream that ends without a
terminal was cut by the network: reattach (§5.3).

### 5.2 Catalogue

| # | Event | Payload (besides `type`) |
|---|---|---|
| 1 | `meta` | `protocol:"galene.session-turn", protocol_version:1, turn_id, session_id, model, created_at, resumed, resume:{after, replay_from, gap}\|null, idempotent_replay`. First event of every stream; `created_at` is the turn's. |
| 2 | `status` | `state: queued\|preparing\|running\|retrying, attempt?, reason?` |
| 3 | `token` | `round, delta, source: model\|delegate` (`delegate` = parent text released at completion after an `Agent` delegation) |
| 4 | `thinking_token` | `round, delta` |
| 5 | `tool_call_start` | `round, item_id, name, executor: server\|client, subagent\|null` |
| 6 | `tool_call_delta` | `item_id, delta` |
| 7 | `tool_call_end` | `item_id, call_id, name, arguments, executor, subagent\|null` |
| 8 | `tool_progress` | `item_id, call_id, kind, state, budget_ms?, started_at?, timestamp?, subagent\|null` |
| 9 | `tool_result` | `item_id, call_id, name, arguments, status: success\|error\|cancelled, output, duration_ms?, truncated, delegation?, subagent\|null` |
| 10 | `round_end` | `round, stop_reason, has_tool_calls, usage` |
| 11 | `context_usage` | `usage:{input_tokens, output_tokens, total_tokens}, estimated, estimate?` |
| 12 | `citations` | `citations:[{chunk_id, document_id, document_title, filename, attachment_id, page, content, connector_name, metadata}]`, right before `done` when non-empty |
| 13 | `done` (terminal) | `turn: TurnResult` |
| 14 | `error` (terminal) | `error: <error object §6>, turn_id?` |

`status{state: retrying}` means the model call of the current round starts
again from scratch (a retried or failed-over call): the round's `token` and
`thinking_token` deltas streamed before it are superseded, and `done.turn`
holds only the new call's output. Each tool call the dead attempt had streamed
(started, or ended but not run) is closed right after the `status` frame by
`tool_result{status: "cancelled", output: "Not executed: the model call was
retried."}`; the new attempt's server calls get new `item_id`s, also when the
provider reuses the dead call's `call_id`. A client call keeps `item_id =
call_id` (D9): when the retry reuses the dead client call's `call_id`, the same
`item_id` gets the `cancelled` `tool_result` and then the retry's
`tool_call_end`. A failed model call ends the stream with
`error` only when the turn really ends in error; when the call is retried the
stream continues with `status{state: retrying}`.

Subagent object: `{run_id, subagent_name, depth, agent_name, is_builtin,
parent_item_id, parent_call_id}`; `parent_item_id` is the `item_id` the parent
call was streamed with (null if the parent was not streamed), `parent_call_id`
its real call id.

Tool identity:

* `item_id` keys a call on every streamed event. Server calls announced while
  the model streams them have `item_id = "tc_" + sha1(turn_id, scope, round,
  content index)[:24]` (plus the attempt number for a call of a retried model
  call); server calls first seen when they end or run get
  `"tc_" + sha1(turn_id, "call", call_id)[:24]` (plus the attempt number when a
  retry reuses a cancelled call's `call_id`); client calls use their `call_id`.
* `call_id` is the real id from `tool_call_end` on, and the key to answer a
  client call.
* Every `tool_result` follows a `tool_call_end` of the same `item_id` and carries
  the call's `arguments`, except calls cut off by the output limit, which end
  with `tool_result{truncated:true, status:"error"}` without `tool_call_end`,
  and calls of a retried model attempt that had not ended, which end with
  `tool_result{status:"cancelled"}` and the arguments streamed so far.
* Client-tool calls are not streamed while the model writes them; they appear
  at `tool_call_end` with `executor:"client"`.
* Built-in internal calls (file search, web search) never appear.

### 5.3 Resume

`GET /sessions/{id}/execution/stream?turn_id=<uuid>[&after=<cursor>]`, or the
`Last-Event-ID` header (which wins over `after`). Core re-projects the retained
log silently and writes only frames after the cursor, preceded by a fresh
`meta` with `resumed:true` and `resume:{after, replay_from, gap}`.
`replay_from` is the oldest retained offset. `gap:true` means events after the
cursor (or, without a cursor, events of the turn) are no longer retained, or
the retained log does not start where Core can rebuild the live stream (a log
cut inside a round, or a run that continued after an `Agent` delegation, whose
held parent text is gone): round numbers, the `item_id` of calls and parent
text may then differ from the ones seen earlier; the client SHOULD rebuild its
view from `done.turn`, which is always complete. With `gap:false` the frames
after the cursor are the live ones, with the same ids, round numbers and
`item_id`s, except in `done.turn`: after a rollover it lacks the reasoning of
the rounds before the retained base, a server call announced before that base
has `item_id` `"tc_" + sha1(turn_id, "call", call_id)[:24]` there (match by
`call_id`), and `completed_at` is the render time. Once the turn's workflow has closed none
of its events is retained: an attach then answers `meta` with `gap:true` and
`replay_from:null`, followed by `done` only, whose id is after the cursor.
A stream (the POST stream or a resume) whose workflow closes before it read the
last frames, or before its first read, reads them from the closed run and then
ends with the run's own `done`; only when that read fails does it end with `done`
before them, and `done.turn` holds them. 409
`NO_ACTIVE_TURN` (message `No active session response`) when nothing is active;
404 when the session has no execution.

A disconnect never cancels a turn; use the cancel route.

### 5.4 After `done`

Once `done` (or the non-stream `TurnResult`) is delivered, the turn is over
for every route, even while Core is still finalizing it: `GET
.../turns/{turn_id}` answers its terminal status, `execution/stream` without
`turn_id` answers 409 `NO_ACTIVE_TURN` (unless a newer turn has started), the
cancel route answers 200 with the status, and a `tool_result` that answers
none of the turn's `pending_tool_calls` is rejected with 409
`TOOL_RESULT_REJECTED`. A new turn posted at once is accepted and starts as
soon as the finalization ends (normally well under a second).

## 6. Errors

Envelope: `{"error": {"code", "message", "retryable", "user_message_accepted"?,
"incompatible_connectors"?, "retry_after_ms"?, "details"?}}` for HTTP errors; the
same object is the `error` field of the `error` event.

| Code | HTTP | Code | HTTP |
|---|---|---|---|
| `INVALID_REQUEST` | 400 | `IDEMPOTENCY_CONFLICT` | 409 |
| `PROTOCOL_VERSION_UNSUPPORTED` | 400 (`details.supported`) | `TOOL_RESULT_REJECTED` | 409 |
| `CONTEXT_LENGTH_EXCEEDED` | 400 | `SESSION_AGENT_UNAVAILABLE` | 409 |
| `SESSION_NOT_FOUND` | 404 | `AGENT_MODEL_UNAVAILABLE` | 409 |
| `TURN_NOT_FOUND` | 404 | `MODEL_TOOLS_UNSUPPORTED` | 422 |
| `FORBIDDEN` | 403 | `RATE_LIMITED` | 429 (+`Retry-After`) |
| `SESSION_AGENT_INACCESSIBLE` | 403 | `UPSTREAM_ERROR` | 502 |
| `AGENT_CONNECTOR_ACCESS_DENIED` | 403 | `MODEL_NOT_READY` | 503 |
| `LICENSE_INFERENCE_DISABLED` | 403 | `SERVICE_UNAVAILABLE` | 503 (+`Retry-After`) |
| `APPLICATION_CORE_INCOMPATIBLE` | 403 | `SESSION_EXECUTION_FAILED` | 500 |
| `SESSION_BUSY` | 409 | `INTERNAL_ERROR` | 500 |
| `WORKSPACE_BUSY` | 409 | | |
| `NO_ACTIVE_TURN` | 409 | | |

The list is closed. Messages are Core's own sentences; model-provider text is
never relayed. A missing permission (`response.create`, `session.goal.get`) on
the turn routes is `FORBIDDEN` with the message `Permission required: <name>`.
Authentication failures (401: no or invalid credential) are answered by the
platform authentication layer before the protocol, with its own body
`{"detail", "code"}`. `retryable` is true for `SESSION_BUSY`, `WORKSPACE_BUSY`,
`RATE_LIMITED`, `UPSTREAM_ERROR`, `MODEL_NOT_READY`, `SERVICE_UNAVAILABLE`.

## 7. Versioning

Identity `galene.session-turn`, version `1` (`meta.protocol_version`, header
`X-Galene-Protocol-Version: 1`). A request header naming an unsupported version
gets 400 `PROTOCOL_VERSION_UNSUPPORTED` with `details.supported: [1]`; absent
means latest. New optional fields and new event types are additive and do not
change the version; a breaking change publishes version 2 next to version 1 for
at least one Core major.

### 7.1 Application manifest declaration

An application that takes part in session execution (its manifest has a
`session_execution` block, for example Selys) MUST declare the turn protocol it
speaks in that block:

```json
"session_execution": {
  "component": "backend",
  "protocol_version": 2,
  "turn_protocol": "galene.session-turn/1"
}
```

Core keeps the set of turn protocols it supports next to its platform version
(`SUPPORTED_TURN_PROTOCOLS` in `backend/core/platform_version.py`; Core 2.0.7
supports `galene.session-turn/1` only). A version whose `session_execution`
block has no `turn_protocol`, a null one or one Core does not support is a
valid manifest but is incompatible with that Core, exactly like a
`requires_core` mismatch (rule in
`backend/core/application_services/compatibility.py`): the catalogue lists it
with `compatible: false` and the reason "Application does not declare a
session turn protocol supported by this Core (supported:
galene.session-turn/1)"; import, install and deployment update are refused
(422 on the API, `core_incompatible` for a catalogue import job); a deployed
installation is refused by the controller (503) and by the service
token and scope-proof endpoints (403 `application_core_incompatible`). An
application without a `session_execution` block is not affected. Such an
application SHOULD also declare `requires_core: ">=2.0.7rc2,<3.0"` (or later),
so older Cores refuse it by version.
