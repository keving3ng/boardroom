# Boardroom

Decision log, OKRs and high-level reporting for the keglab software factory. Workbench keeps engineering tasks and velocity.

This repository is public. It must never contain secrets, tokens, internal hostnames, IP addresses or personal identifiers. Configuration comes from environment variables and the vault.

## API

Every route except the health checks, the `/okr` and `/models` page shells and `GET /model-settings` needs `Authorization: Bearer <token>` with a token Boardroom minted itself. Tokens from any other issuer, including Workbench tokens, get 401. Reads need any live token; `POST` routes need the `boardroom_write` capability (403 otherwise). `boardroom_approve` is the capability for approvals; asks can be decided only by `kevin` with it. Each write records the participant that made it (`created_by` / `recorded_by`).

- `GET /healthz`, `GET /readyz`: health checks, no token.
- `GET /okr`: the OKR chart page (no token for the page itself; it asks for one and reads `GET /okr/data`, which needs a token). See [docs/okr-charts.md](docs/okr-charts.md).
- `GET /whoami`: the participant and capabilities of the calling token.
- `GET /decisions`, `POST /decisions` with `title`, `decision`, optional `rationale` and `decided_on` (YYYY-MM-DD, default today).
- `GET /okrs`, `POST /okrs` with `objective`, `key_result`, `target`, `target_date`, optional `unit`, `baseline` and `metric` (a collector series whose daily values are copied into the OKR).
- `GET /okrs/{id}/values`, `POST /okrs/{id}/values` with `day` and `value`: one value per OKR per day; posting the same day again replaces it.
- `GET /sync/status`: the Workbench feed cursor, the last run and how many ask resolutions wait to be sent.
- `GET /workbench/{resource}?limit=N` for `tasks`, `usage`, `task_events`, `run_metrics`, `mcp_calls`, `auth_daily`: synced Workbench records, newest first (default 100, at most 1000).
- `GET /collectors/status`: each OKR collector job's heartbeat, whether it is overdue, its series and open alerts.
- `GET /metrics`, `GET /metrics/{metric}`: the daily series the collectors write, with the counts and rule behind each value.
- `GET /alerts?open=1`: missed-run alerts, a Telegram bot or Workbench sync that stopped working, asks Telegram keeps refusing, and answers Workbench refused or has not received.
- `POST /process/audit-findings` with Bullpen's `/api/audit-findings` view (`{"findings": [...]}`): stores finding ids, states, dates and evidence ids (never titles); posting it again changes nothing. `GET /process/baselines`: each process-review series' 30-day baseline, trend and whether a target can be proposed yet. See [docs/process-okrs.md](docs/process-okrs.md).
- `POST /restarts` with `service`, `started_at`, `start_event`, optional `ready_at` and `end_event`: a runner or controller restart, for the time-to-recover OKR.
- `POST /asks` with `question`, optional `detail`, `topic` (default `Boardroom`) and `workbench_ask_id` (with `workbench_ask_version`, default 1); `GET /asks?status=open`, `GET /asks/{id}`: Ask records. The Boardroom Telegram bot posts each ask into its Boardroom topic with Approve and Reject buttons; only the approver's Telegram id can decide there. See [docs/telegram-asks.md](docs/telegram-asks.md).
- `GET /models`: the model settings page. Anyone can view it. Changing a model needs the owner's key, which the page asks for once, keeps in the browser's local storage and sends only as a Bearer header; "Forget key" removes it. Opened at a `boardroom.` hostname, the page also shows per-model ticket stats, which the browser reads without the key from `/api/model-stats` on the same hostname under `bullpen.`; that host is the only other one its Content-Security-Policy allows.
- `GET /model-settings`: the model chosen for each role, the allowed choices, recent changes with the old and new model, and when each role last changed. No token needed.
- `POST /model-settings` with `role`, `model`, `base_revision`, and `POST /model-settings/undo` with `base_revision`: only the participant `kevin` holding `model_settings`. The owner key is the one whose SHA-256 is in `boardroom/owner_key.sha256`; without that file there is none. A stale `base_revision` answers 409.
- `GET /telegram/status`: whether the bot is on, its topics, asks waiting to be posted, last poll and last error.
- `POST /asks/{ask_id}/resolve` with `resolution` (`approved` or `rejected`): decides an open ask as a press in Telegram does. Only the participant `kevin` holding `boardroom_approve` may (403 otherwise); the owner key does not hold it, so mint one with `python3 -m boardroom.tokens mint kevin boardroom_approve`. 409 when the ask was already decided the other way. See [docs/telegram-asks.md](docs/telegram-asks.md).

Boardroom pulls changed records from Workbench on a schedule; Workbench never writes into Boardroom. See [docs/workbench-sync.md](docs/workbench-sync.md).

Scheduled collector jobs compute the platform OKRs (runner pickup and peak queue time, runner success rate, Actions minutes share, CI time per PR, agent completion rate, auth coverage, time to recover) as daily series, each with a heartbeat and a missed-run alert. See [docs/okr-collectors.md](docs/okr-collectors.md). Agent runs blocked by test policy (carried over from Workbench) are described in [docs/test-policy-blocks.md](docs/test-policy-blocks.md). Process-review series (self-audit finding resolution time and recurrence, and six process baselines) are described in [docs/process-okrs.md](docs/process-okrs.md).

## Participants and tokens

A participant (for example `chief-of-staff` or `bullpen`) is created when its first token is minted. Only a SHA-256 hash of each token is stored; the token is printed once, on mint. Run these where the database is (in the container, `BOARDROOM_DATABASE` is already set):

```
python3 -m boardroom.tokens mint chief-of-staff boardroom_write
python3 -m boardroom.tokens mint bullpen boardroom_write boardroom_approve
python3 -m boardroom.tokens list
python3 -m boardroom.tokens revoke <token id>
```

Put a minted token straight into the vault; never paste it into a ticket, chat or log.

Cut-over from Workbench tokens (done by hand, in this order):

1. Mint `chief-of-staff` (`boardroom_write`) and `bullpen` (`boardroom_write boardroom_approve`) in the live Boardroom and put each token in the vault.
2. Point Chief of Staff and Bullpen at Boardroom with their new tokens and check `GET /whoami` returns their participant. Chief of Staff runs inside Bullpen, so this needs a Bullpen change first: on 2026-12-28 Bullpen only read `/model-settings` here and still sent asks and decisions to Workbench.
3. Only after step 2 works, take the Boardroom capabilities away from their old Workbench tokens. Do not leave Bullpen without a Workbench token: it still needs one for tickets. Boardroom already refuses Workbench tokens on every route except the health checks, the `/okr` and `/models` page shells and `GET /model-settings`.

Run tests with `python3 -m unittest discover -s tests`. Before adding or cutting a test, read [docs/test-value-review.md](docs/test-value-review.md): name the failure it catches, cite existing coverage first, prove a new test red/green. The suite has no size or count cap; do not add one.
