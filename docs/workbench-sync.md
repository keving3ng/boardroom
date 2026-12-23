# Workbench sync

Boardroom pulls from Workbench on a schedule. Workbench never writes into Boardroom. The only thing Boardroom sends back is an `ask_resolved` event when an ask is resolved in Boardroom.

## Configuration

| Variable | Meaning | Default |
| --- | --- | --- |
| `WORKBENCH_URL` | Base URL of the Workbench API. Sync is off when unset. | unset |
| `WORKBENCH_TOKEN_FILE` | File holding the bearer token (from the vault). Never logged. | unset |
| `BOARDROOM_SYNC_INTERVAL` | Seconds between sync runs, at a fixed rate. | `300` |

## What Boardroom expects from Workbench

Read, one endpoint per resource: `tasks`, `usage`, `task_events`, `run_metrics`, `mcp_calls` (the raw MCP call log), `auth_daily` (daily authenticated and unauthenticated request counts, used by the OKR collectors).

```
GET /api/v1/sync/<resource>?limit=N[&updated_after=<updated_at>&after_id=<id>]
Authorization: Bearer <token>
-> 200 {"items": [{"id": ..., "updated_at": "2026-12-19T06:00:00Z", ...}, ...]}
```

- Items are ordered by `(updated_at, id)` ascending and only those strictly after the given pair are returned (keyset paging), so records sharing one `updated_at` are never skipped.
- Id order: integer ids (for example `task_events` id `12493`) compare as numbers, so `9` comes before `10`. Text ids (for example `BENCH-220`) compare as text, so `BENCH-220` comes before `BENCH-30`. Boardroom stores ids and the cursor's `after_id` as text and reads an id made only of digits, with an optional leading `-`, as an integer, so Workbench must not send digit-only text ids that it orders as text. Integer ids sort before text ids if a resource ever mixes them. (BOARDROOM-11: comparing integer ids as text stopped the sync when ids sharing one `updated_at` crossed a digit boundary.)
- `updated_at` is UTC ISO-8601 in one fixed format so it sorts as text.
- Every item has an `id` and an `updated_at`. A page with an item missing either is rejected and the cursor stays put.

Write back:

```
POST /api/v1/events
{"type": "ask_resolved", "ask_id": ..., "resolution": ..., "resolved_by": ..., "resolved_at": ...}
-> 2xx
```

## How it runs

- Each resource keeps a cursor `(updated_at, last_id)` in `sync_cursors`. Records land in `workbench_records` keyed by `(resource, id)`; a newer version replaces an older one.
- Each page's records and the cursor advance commit in one transaction, so a crash re-fetches a page rather than skipping it.
- One failing resource does not stop the others; each run is logged in `sync_runs`.
- `queue_ask_resolved` puts an event in `workbench_outbox`, in the same transaction as the decision; every run posts pending events and keeps failed ones for the next run.
- Workbench requests run without holding the database lock, so a slow Workbench never stalls the Boardroom API; the lock is taken only to read a cursor and to store a page.
- A decision made in Telegram queues an `ask_resolved` event when the ask has a `workbench_ask_id`. `POST /asks/{ask_id}/resolve` queues nothing: it answers 409.
- `GET /sync/status` shows the cursors, the last run and how many events are waiting to be sent. `GET /workbench/{resource}` lists synced records. Both need a Boardroom token.
- The Workbench contract above is assumed: the design doc lives in Workbench and was not available here. Adjust `boardroom/workbench.py` if Workbench's read API differs.
