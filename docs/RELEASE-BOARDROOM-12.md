# Release readiness: BOARDROOM-12

Compares this branch with the live skeleton release 7a40010b (BENCH-220, commit `605d1ca`). Nothing here was run against a live host or the live database.

## What changes

The live release is a skeleton: `/healthz`, `/readyz` and a database holding one table, `schema_info`, with version `1`. This version adds, from BOARDROOM-1 to BOARDROOM-12:

- Decisions, OKRs with targets and daily values (`/decisions`, `/okrs`, `/okrs/<id>/values`), all behind Boardroom-minted tokens (`/whoami`; foreign tokens are refused).
- The OKR chart page at `/okr` and its data at `/okr/data`.
- Scheduled Workbench sync (`/sync/status`, `/workbench/<resource>`) and decisions on asks (`/asks`) sent back to Workbench. Off unless a Workbench URL is configured.
- Scheduled OKR collectors with heartbeats and alerts (`/collectors/status`, `/alerts`, `/metrics`, `/restarts`).
- The Telegram bot for Boardroom topics and approver presses (`/telegram/status`). Off unless a bot token file is configured. On its first start, asks that already exist go into one summary message, edited in place; only later asks are sent one by one.
- BOARDROOM-7: process-review series and their baselines (`GET /process/baselines`), and a new write route, `POST /process/audit-findings` (needs `boardroom_write`), which stores Bullpen's audit findings. Boardroom's own fetch of that Bullpen feed is off unless `BOARDROOM_BULLPEN_URL` is set. `BOARDROOM_BULLPEN_TOKEN_FILE` only adds a token to the fetch; it does not turn it on.
- BOARDROOM-11: integer Workbench ids are compared by number in the sync cursor.
- BOARDROOM-12: `/workbench/<resource>` lists integer ids by number. A `workbench_id` SQLite collation, registered on the connection, orders them, with the limit applied in SQL. The collation is not stored in the database file.

`Dockerfile` and `keg.json` are unchanged.

## Known limits of asks in this release

- **The web does not decide asks.** `POST /asks/<id>/resolve` answers 409 for every ask, changes nothing and says to answer in Telegram. There is no ask page. The follow-up is the P1 Workbench ticket BOARDROOM-13, "Web decision route for Boardroom asks".
- **A deleted summary is not sent again.** The asks in the first-start summary never get messages of their own. If someone deletes the summary in Telegram, its open asks cannot be decided anywhere until BOARDROOM-13 is done; create them again to get new messages. Asks created after the first start each have their own message, and only that message decides them; if it is deleted, the same limit applies to that ask.
- **A second summary can be sent, rarely.** This happens if Telegram delivers the summary but its reply is lost, or if Boardroom stops before recording it.

## Does the live database hold data?

**Unverified.** The live database was not queried. Reading the repo only: 7a40010b has no route that writes, and its `open_store` creates only `schema_info`. So the live file should hold just `schema_info` with version `1`, unless something other than the app wrote to it.

## What the new version does to the database

It migrates the database itself at start, with no manual step. All changes add to the database; nothing is dropped or rewritten:

- New tables: `decisions`, `okrs`, `okr_values`, `participants`, `tokens`, `workbench_records`, `sync_cursors`, `sync_runs`, `workbench_outbox`, `metric_values`, `collector_jobs`, `collector_runs`, `alerts`, `service_restarts`, `asks`, `ask_presses`, `telegram_topics`, `telegram_state`, `audit_findings`, `audit_finding_reports`, `audit_finding_evidence` and `audit_intakes`.
- `schema_info.version` goes from `1` to `4`.

Tested locally: a database built with 7a40010b's `store.py` was opened by this version on 127.0.0.1. `/healthz`, `/readyz` and `/okr` all returned 200, and the version became `4`.

## Backup: not needed

No separate backup is needed before the deploy. The database upgrade has been accepted with its known risk: nothing backs this database up today, and rolling back means starting empty.

Running 7a40010b again on a database this version has opened fails readiness. Its `/readyz` requires version `1`, and its `INSERT OR IGNORE` leaves the `4` in place. Tested locally: `/healthz` returned 200 and `/readyz` returned 503.

## Rollback

Redeploy 7a40010b (commit `605d1ca`) with a new, empty database file.

What is lost: everything written after the deploy, which is minted tokens, decisions, OKRs and their values, synced Workbench records, sync cursors, the outbox, collector history, audit findings, asks and Telegram state.
