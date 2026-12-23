# Asks and the Boardroom Telegram bot

Boardroom has its own Telegram bot. It is separate from the Leon and Bullpen bots, which keep theirs. The Boardroom bot owns the Boardroom forum topics and the Ask records posted into them. Only the approver's Telegram id (Kevin's) can approve or reject an ask.

## Flow

1. A participant with `boardroom_write` creates an ask: `POST /asks` with `question` (at most 300 characters), optional `detail` (at most 3000), optional `topic` (default `Boardroom`) and optional `workbench_ask_id`.
2. The bot thread posts every unposted ask into its topic in the configured forum group, with **Approve** and **Reject** buttons. The bot creates each topic itself (`createForumTopic`) the first time an ask needs it and remembers its thread id in `telegram_topics`. If a topic was deleted in Telegram, the bot forgets it and creates a new one on the next round; asks it had already posted there are not posted again. A failed post is kept (`post_error`, `post_attempts`) and retried on the next round.
3. The bot long-polls `getUpdates` for button presses. Each press is stored in `ask_presses` with its outcome:
   - `resolved`: the approver pressed an open ask. The ask becomes `approved` or `rejected` with `resolved_at`, `resolved_by` (the approver name, default `kevin`) and `resolved_telegram_id`. The message is edited to say who decided and when, and its buttons go away.
   - `not_approver`: anyone else pressed. Nothing changes; they see "Only Kevin can approve asks."
   - `already_resolved`: the ask was already decided; the first decision stands.
   Presses from any other chat are ignored.
4. When the ask has a `workbench_ask_id`, the decision is also queued as an `ask_resolved` event for the Workbench sync to post back.

## Routes

- `POST /asks` (needs `boardroom_write`), `GET /asks?status=open|approved|rejected`, `GET /asks/{id}` (with its presses).
- `GET /telegram/status`: whether the bot is on, its topics, how many asks wait to be posted, the last poll and the last error.

## Configuration

The bot is off unless `BOARDROOM_TELEGRAM_TOKEN_FILE` is set. The token is read from that file only and never logged.

| Variable | Meaning | Default |
| --- | --- | --- |
| `BOARDROOM_TELEGRAM_TOKEN_FILE` | File holding the Boardroom bot token (from the vault). | unset (bot off) |
| `BOARDROOM_TELEGRAM_CHAT_ID` | The forum supergroup the topics live in (a negative number). Required with the token. | unset |
| `BOARDROOM_TELEGRAM_APPROVER_ID` | Kevin's numeric Telegram user id: the only id that can approve. Required with the token. | unset |
| `BOARDROOM_TELEGRAM_APPROVER_NAME` | Name recorded as `resolved_by`. | `kevin` |
| `BOARDROOM_TELEGRAM_POLL_TIMEOUT` | Long-poll seconds for `getUpdates`. | `25` |
| `BOARDROOM_TELEGRAM_API_URL` | Bot API base URL (tests point it at a fake). | `https://api.telegram.org` |

## Setting the bot up

1. In BotFather, `/newbot`, name it for Boardroom, and put the token in the vault.
2. Add the bot to the forum group as an admin with the **Manage topics** right (it creates its own topics), and turn on topics in the group if they are off.
3. Mount the token as a file and set `BOARDROOM_TELEGRAM_TOKEN_FILE`, `BOARDROOM_TELEGRAM_CHAT_ID` and `BOARDROOM_TELEGRAM_APPROVER_ID` in the container.
4. Do not set a webhook on this bot: Boardroom uses `getUpdates`, which Telegram refuses while a webhook is set.
