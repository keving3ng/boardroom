# Release readiness: BOARDROOM-12

Compares this branch with the live skeleton release 7a40010b (BENCH-220, commit `605d1ca`). Nothing here was run against a live host or the live database.

## What changes

The live release is a skeleton: `/healthz`, `/readyz` and a database holding one table, `schema_info`, with version `1`. This version adds, from BOARDROOM-1 to BOARDROOM-12:

- Decisions, OKRs with targets and daily values (`/decisions`, `/okrs`, `/okrs/<id>/values`), all behind Boardroom-minted tokens (`/whoami`; foreign tokens are refused).
- The OKR chart page at `/okr` and its data at `/okr/data`.
- Scheduled Workbench sync (`/sync/status`, `/workbench/<resource>`) and asks resolved back to Workbench (`/asks`, `/asks/<id>/resolve`). Off unless a Workbench URL is configured.
- Scheduled OKR collectors with heartbeats and alerts (`/collectors/status`, `/alerts`, `/metrics`, `/restarts`).
- The Telegram bot for Boardroom topics and approver presses (`/telegram/status`). Off unless a bot token file is configured.
- BOARDROOM-11: integer Workbench ids are compared by number in the sync cursor.
- BOARDROOM-12: `/workbench/<resource>` lists integer ids by number. A `workbench_id` SQLite collation, registered on the connection, orders them, with the limit applied in SQL. The collation is not stored in the database file.

`Dockerfile` and `keg.json` are unchanged.

## Does the live database hold data?

**Unverified.** The live database was not queried. Reading the repo only: 7a40010b has no route that writes, and its `open_store` creates only `schema_info`. So the live file should hold just `schema_info` with version `1`, unless something other than the app wrote to it.

## What the new version does to the database

It migrates the database itself at start, with no manual step. All changes add to the database; nothing is dropped or rewritten:

- New tables: `decisions`, `okrs`, `okr_values`, `participants`, `tokens`, `workbench_records`, `sync_cursors`, `sync_runs`, `workbench_outbox`, `metric_values`, `collector_jobs`, `collector_runs`, `alerts`, `service_restarts`, `asks`, `ask_presses`, `telegram_topics` and `telegram_state`.
- `schema_info.version` goes from `1` to `4`.

Tested locally: a database built with 7a40010b's `store.py` was opened by this version on 127.0.0.1. `/healthz`, `/readyz` and `/okr` all returned 200, and the version became `4`.

## Backup: needed

Take a backup of the database file before the deploy. The rollback below depends on it.

Running 7a40010b again on a database this version has opened fails readiness. Its `/readyz` requires version `1`, and its `INSERT OR IGNORE` leaves the `4` in place. Tested locally: `/healthz` returned 200 and `/readyz` returned 503.

## Rollback

1. Redeploy 7a40010b (commit `605d1ca`).
2. Restore the database file from the pre-deploy backup.

What is lost: everything written after the deploy, which is minted tokens, decisions, OKRs and their values, synced Workbench records, sync cursors, the outbox, collector history, asks and Telegram state.

Without a backup, the only other way to make 7a40010b ready again is to set `schema_info.version` back to `1` by hand. That is a manual edit of the live database, so it is not the planned route.
