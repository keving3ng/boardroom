# Workbench sync

Boardroom pulls from Workbench on a schedule. Workbench never writes into Boardroom. The only thing Boardroom sends back is an ask resolution when an ask is decided in Boardroom. It reads Workbench's open asks only before resending a refused one.

## Configuration

| Variable | Meaning | Default |
| --- | --- | --- |
| `WORKBENCH_URL` | Base URL of the Workbench API. Sync is off when unset. | unset |
| `WORKBENCH_TOKEN_FILE` | File holding the bearer token (from the vault). Never logged. | unset |
| `WORKBENCH_SYNC_TOKEN` | The token itself, used when no file is set. Never logged. | unset |
| `BOARDROOM_SYNC_INTERVAL` | Seconds between sync runs, at a fixed rate. | `300` |

## Workbench's contract

Source: Workbench `docs/agents.md` and `workbench/routes.py`, `workbench/sync_feed.py` at Workbench commit 1a48280 (release 1ca6c4e). Before BOARDROOM-14 Boardroom called `/api/v1/sync/<resource>` and `/api/v1/events`, which Workbench never served (both 404).

Read, one feed for everything:

```
GET /api/boardroom/sync?limit=N[&cursor=<cursor>]
Authorization: Bearer <token with boardroom_sync>
-> 200 {"tasks": [...], "events": [...], "runs": [...], "cursor": "<opaque>", "more": false}
```

- `tasks`: tasks changed after the cursor, by `updated_at` then `id`. `events`: new task events by integer `id` (`dispatch` events are the usage record). `runs`: new agent runs (run metrics) by `recorded_at`, `agent`, `run_key`. Times are Unix seconds.
- Omit `cursor` on the first pull; store the returned one and send it back next time. An idle pull returns the same cursor. `more` is true when any stream had rows left over; `limit` is 1 to 1000 per stream.
- Workbench keeps no raw MCP call log and no daily auth counts, so `mcp_calls` and `auth_daily` stay empty in Boardroom.

How Boardroom stores the feed in `workbench_records` (`resource`, `id`, `updated_at`):

| Feed stream | Resource | id | updated_at |
| --- | --- | --- | --- |
| `tasks` | `tasks` | task id | `updated_at` |
| `events` | `task_events` (and `usage` when `kind` is `dispatch`) | event id | `created_at` |
| `runs` | `run_metrics` | `<agent>:<run_key>` | `recorded_at` |

Times are stored as fixed-format UTC text (`2026-12-19T06:00:00.000000Z`) so they sort as text. Listing orders integer ids by number and text ids as text (BOARDROOM-11/12).

Write back:

```
POST /api/boardroom/asks/<workbench_ask_id>/resolve
Authorization: Bearer <token with boardroom_approve>
{"version": <workbench_ask_version>, "outcome": "approved" | "rejected", "approver": "<approver's Telegram id>", "telegram_user_id": "<the same id>"}
-> 200
```

- The version is the Workbench ask's version, given as `workbench_ask_version` when the ask is created in Boardroom (default 1). A stale version is a 409 in Workbench.
- `approver` is stored by Workbench only as the caller reports it (BENCH-308).
- With a token, Workbench accepts a resolution only when `telegram_user_id` matches its `WORKBENCH_KEVIN_TELEGRAM_ID`; without it the answer is 403. `approver` does not replace it.
- A 4xx answer other than 401, 408 and 429 is a refusal. A refusal that stands gives the outbox row `failed_at` and `last_error`, logs a line with the ask id, and is never sent again. `GET /asks/{id}` then shows `delivery` with `state` `refused`, `error` and `refused_at`, and `GET /sync/status` counts it in `outbox_failed`. The Telegram message is not edited.
- One automatic resend (BOARDROOM-23): after a 404 or 409, `delivery.state` is `resend_pending`, and on a later run Boardroom reads `GET /api/boardroom/asks`. It posts the identical request once more only if the same ask id is listed with the same version (Workbench never edits an ask's text or options), the approver has not since answered the other way in Boardroom, and no resend was tried before. Otherwise the refusal stands. So a superseded, withdrawn, expired or already answered ask is never resent, and neither is a question Workbench does not list (it lists one at a time). If the list cannot be read for a transient reason it is read again next run. If the one resend fails for any reason, it stands. 400, 403 and other refusals are never resent. Refusals recorded before this rule stay as they are.
- Before every send, first or repeated, Boardroom checks that the approver has not answered the other way for the same Workbench ask id, on any message. If they have, the earlier answer is never sent, also after a restart: its row gets `failed_at` and `GET /asks/{id}` shows `delivery.state` `refused`. A press made while a request is already on its way cannot recall it.
- A send is claimed in the database before the request, so two processes on one database (a deploy overlap) do not post the same row twice. A claim left by a process that stopped mid-request is retried after five minutes.
- A 401 (the token was not accepted), 408, 429, 5xx, timeout or connection error is retried on the next run.

## How it runs

- The feed cursor lives in `sync_feed`. Records land in `workbench_records` keyed by `(resource, id)`; a newer version replaces an older one, an older one replayed later does not.
- Each page's records and the returned cursor commit in one transaction, so a crash re-fetches a page rather than skipping it. A page with a record missing its id or time stores nothing and keeps the cursor.
- A failed pull does not stop the outbox from being sent; each run is logged in `sync_runs`.
- `queue_ask_resolved` puts a resolution in `workbench_outbox`, in the same transaction as the decision; every run posts pending events and keeps the ones that hit a transient error for the next run.
- Workbench requests run without holding the database lock, so a slow Workbench never stalls the Boardroom API; the lock is taken only to read a cursor and to store a page.
- A decision made in Telegram or on `POST /asks/{ask_id}/resolve` queues a resolution when the ask has a `workbench_ask_id`, which happens only after the message showed Workbench's own question (see [telegram-asks.md](telegram-asks.md)).
- `GET /sync/status` shows the feed cursor, the last run and how many events are waiting to be sent. `GET /workbench/{resource}` lists synced records. Both need a Boardroom token.
