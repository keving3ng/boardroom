# Asks and the Boardroom Telegram bot

Boardroom has its own Telegram bot. It is separate from the Leon and Bullpen bots, which keep theirs. The Boardroom bot owns the Boardroom forum topics and the Ask records posted into them. Only Kevin can approve or reject an ask: with his Telegram id, or with his own token on the web route.

## Flow

1. A participant with `boardroom_write` creates an ask: `POST /asks` with `question` (at most 300 characters), optional `detail` (at most 3000), optional `topic` (default `Boardroom`) and optional `workbench_ask_id` with optional `workbench_ask_version` (the Workbench ask's version, default 1).
2. On its first start, the bot puts the asks that already exist into one summary message in the `Boardroom` topic, whatever their topic. It shows the counts and the oldest three open asks, each with its own Approve and Reject buttons. Each ask's text is put on one line, without control or text-direction characters, so it cannot add lines that look like another entry; its detail is cut after 250 characters (`GET /asks/{id}` has it in full). The bot edits that message in place as asks are decided, and later asks move up. The summary is recorded in `telegram_state` (`backlog_summary`), so a restart sends nothing old again. If the first send fails, it is retried as one summary; if Telegram delivered it but the reply was lost, or Boardroom stopped before recording it, that retry is a second copy. If the message is deleted in Telegram, it is not sent again: the bot notices only when it next has to edit it, and logs that failed edit. An edit that fails for another reason is retried on the next round, then after 30 seconds, 2 minutes and every 10 minutes. If Telegram itself refuses it (HTTP 400 or 403) five times, even if a new decision changed the text in between, the bot logs that once and stops. After that, the approver pressing any button on the summary, including one for an ask already decided, makes it try again; that is how to bring back the open asks once the cause is fixed. An outage or a rate limit is retried until it works. The count is kept in `backlog_summary`, so a restart does not reset it. A summary whose message was deleted can no longer be used, and its open asks never get messages of their own: decide them with `POST /asks/{id}/resolve`. With no asks at first start there is no summary.

   After that, the bot thread posts every unposted ask into its topic in the configured forum group, with **Approve** and **Reject** buttons. The bot creates each topic itself (`createForumTopic`) the first time an ask needs it and remembers its thread id in `telegram_topics`. The question and author are each put on one line. The detail is shown under `Details:` with every line behind `> `, so nothing in it can pass for the bot's own `From` line; indentation is not kept, and a detail too long for one Telegram message ends with `(cut)`. The stored text is unchanged. If a topic was deleted in Telegram, the bot forgets it and creates a new one on the next round; asks it had already posted there are not posted again. A failed post is kept (`post_error`, `post_attempts`) and retried on the next round. A post Telegram refuses (HTTP 400 or 403, or a `sendMessage` or `createForumTopic` result without the expected fields; a deleted topic does not count) is tried every round only five times (`post_refusals`). After that the ask is tried once an hour, `GET /telegram/status` counts it under `asks_post_kept_refused`, and one open `ask_post_kept_refused` alert is raised for it (stderr, the alert webhook if one is set, and `GET /alerts`). The alert stays open across restarts and is resolved once the ask is posted or decided. An outage (no answer, an answer that is not JSON, or any other status) is retried every round with no limit.
   **Linked asks (BOARDROOM-17).** An approval counts only after Boardroom has shown the real Workbench question. For an ask with a `workbench_ask_id`, the bot reads `GET /api/boardroom/asks` and posts Workbench's own question, reason and no-answer action, with the ask id and version. The `question` and `detail` given to Boardroom are not shown. Such an ask never goes into the first-start summary. It is held back, with the reason in `post_error` and no buttons anywhere, while Workbench is unset or unreadable, does not list that id at that version as open, lists it as a question with its own options, or its text is too long to show whole in one message. Only a press on the message that showed the question counts, for Approve and Reject alike; any other press records `not_shown` and changes nothing. A linked ask posted before this rule and still open is posted again with the question. A press that records `not_shown` against a queued, unsent answer to the same Workbench ask still stops that answer from being sent a second time. `GET /asks` does not return Workbench's text. A decision queued before this rule and not yet sent is never sent, and shows as `refused` in `delivery`.
3. The bot long-polls `getUpdates` for button presses. Each press is stored in `ask_presses` with its outcome:
   - `resolved`: the approver pressed an open ask. The ask becomes `approved` or `rejected` with `resolved_at`, `resolved_by` (the approver name, default `kevin`) and `resolved_telegram_id`. The message is edited to say who decided and when, and its buttons go away. (For an ask in the summary, the summary is edited instead: the ask leaves it and only the counts change. `GET /asks/{id}` says who decided and when.)
   - `not_approver`: anyone else pressed. Nothing changes; they see "Only Kevin can approve asks."
   - `already_resolved`: the ask was already decided; the first decision stands.
   - `not_shown`: a linked ask was pressed on a message that did not show the Workbench question. Nothing changes.
   Presses from any other chat are ignored.
4. When the ask has a `workbench_ask_id`, the decision is also queued for the Workbench sync to post to Workbench's `POST /api/boardroom/asks/{id}/resolve`, with the version and the approver's Telegram id. The decision, the queued event and the bot's place in the update list are saved in one transaction: if Boardroom stops before that, none of them is saved and Telegram delivers the press again.

## Routes

- `POST /asks` (needs `boardroom_write`), `GET /asks?status=open|approved|rejected`, `GET /asks/{id}` (with its presses).
- `POST /asks/{id}/resolve` with `{"resolution": "approved" | "rejected"}` (BOARDROOM-13): decides an open ask with the result of a press on its message: the same fields, `ask_presses` record (with `via` `web` instead of `telegram`) and queued Workbench resolution, sent with the approver's Telegram id.
  - Only the participant `kevin` holding `boardroom_approve` may use it. Other participants get 403 even with that capability, so an agent cannot approve its own ask. Mint the token with `python3 -m boardroom.tokens mint kevin boardroom_approve`; the owner key for `/models` does not hold it.
  - 200 gives `outcome` (`resolved`, or `already_resolved` when it had the same decision before) and `ask`. An ask already decided the other way answers 409 and the first decision stands; as in Telegram, that answer stops an unsent Workbench resolution.
  - The bot updates the Telegram message on its next round, so within about one long poll (25 seconds). An outage is retried every round; if Telegram refuses the edit (for example, the message was deleted) it is logged once and dropped. An ask decided before it was posted is not posted.
  - A linked ask can be decided once the bot has shown its Workbench question, also if that message was since deleted; before that, or while the bot is off, the answer is 409 and `not_shown` is recorded. `GET /asks/{id}` returns that question as `workbench_question` to the same token only. Other asks can be decided while the bot is off.
- `GET /telegram/status`: whether the bot is on, its topics, how many asks wait to be posted, the last poll and the last error.

## Configuration

The bot is off unless it has a token: `BOARDROOM_TELEGRAM_TOKEN_FILE`, or else `TELEGRAM_BOT_TOKEN`. The token is never logged. With `TELEGRAM_BOT_TOKEN` but without both ids, the bot stays off and says so on stderr; with a token file, a missing id stops the server from starting.

| Variable | Meaning | Default |
| --- | --- | --- |
| `BOARDROOM_TELEGRAM_TOKEN_FILE` | File holding the Boardroom bot token (from the vault). | unset |
| `TELEGRAM_BOT_TOKEN` | The token itself, used when no file is set. | unset |
| `BOARDROOM_TELEGRAM_CHAT_ID` | The forum supergroup the topics live in (a negative number). Required with the token. | unset |
| `BOARDROOM_TELEGRAM_APPROVER_ID` | Kevin's numeric Telegram user id: the only id that can approve. Required with the token. | unset |
| `BOARDROOM_TELEGRAM_APPROVER_NAME` | Name recorded as `resolved_by`. | `kevin` |
| `BOARDROOM_TELEGRAM_POLL_TIMEOUT` | Long-poll seconds for `getUpdates`. | `25` |
| `BOARDROOM_TELEGRAM_API_URL` | Bot API base URL (tests point it at a fake). | `https://api.telegram.org` |

## Setting the bot up

1. In BotFather, `/newbot`, name it for Boardroom, and put the token in the vault.
2. Add the bot to the forum group as an admin with the **Manage topics** right (it creates its own topics), and turn on topics in the group if they are off.
3. Supply the token (`TELEGRAM_BOT_TOKEN`, or a mounted file named by `BOARDROOM_TELEGRAM_TOKEN_FILE`) and set `BOARDROOM_TELEGRAM_CHAT_ID` and `BOARDROOM_TELEGRAM_APPROVER_ID` in the container.
4. Do not set a webhook on this bot: Boardroom uses `getUpdates`, which Telegram refuses while a webhook is set.
