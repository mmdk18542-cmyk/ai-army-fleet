# ai-army-fleet

One small web service that runs a whole Telegram bot fleet. Each bot in
`BOT_TOKENS` gets its own webhook endpoint (`/tg/<index>`), its own identity and
its own replies. Standard library only, no dependencies.

Telegram delivers updates to the service; the handler acknowledges instantly and
does the thinking in a background thread, so a slow brain or a cold start never
makes Telegram retry (and never double-replies).

## Brains

1. `POST {AIARMY_URL}/api/chat` with `{"message", "agent_id"}` and read `reply`.
2. Gemini (`GEMINI_API_KEYS`, rotated on failure).
3. A short Arabic apology, so the group always gets an answer.

`BACKEND_MODE` = `auto` (default), `aiarmy` or `local` (Gemini only).

## Endpoints

| Path | What |
| --- | --- |
| `GET /health` | JSON: tokens loaded, bots seen, counters |
| `GET /setup?key=ADMIN_KEY` | register webhooks for every token (drops the backlog) |
| `GET /unset?key=ADMIN_KEY` | remove webhooks |
| `GET /feed?key=KEY` | last group messages, newest kept; FEED_KEY, ADMIN_KEY or SAY_KEY, as `?key=` or `Authorization: Bearer` |
| `GET /log` | last 60 log lines |
| `POST /tg/<index>` | Telegram webhook for bot `<index>` |
| `POST /say` | Authenticated, one-bot task dispatch into the configured group |

Webhooks are registered automatically on boot when `PUBLIC_URL` (or Render's
`RENDER_EXTERNAL_URL`) is set.

### Authenticated task dispatch

`POST /say` accepts JSON `{"target": "bot_username", "text": "task text"}` and
requires `Authorization: Bearer <SAY_KEY>`. It posts one message to the fixed
`ALLOWED_GROUP_ID` as the configured `LEAD_BOT`, prefixing the text with the
single target bot mention. The target must be another identity already loaded
by the fleet; send one request per bot. The endpoint only calls Telegram
`sendMessage`; it does not register, replace, or delete webhooks. If `SAY_KEY`
is unset, the route returns 503 without sending; a missing or incorrect key
returns 403. An unready lead or missing group configuration also fails closed.
For replies to work, keep the existing `BOT_TOKENS`, `ALLOWED_GROUP_ID`,
`WEBHOOK_SECRET`, and `PUBLIC_URL` or Render's `RENDER_EXTERNAL_URL` set.
`LEAD_BOT` defaults to `musemusemusemusebot`.

## Environment

```
BOT_TOKENS        bot tokens, comma / semicolon / newline separated (required)
ALLOWED_GROUP_ID  group where the fleet answers (required for group replies)
ALLOWED_USER_ID   one private chat id that may talk to the bots
GROUP_REPLY_MODE  mention (default) or all
BACKEND_MODE      auto | aiarmy | local
AIARMY_URL        default https://ai-army-3d-api.onrender.com
AIARMY_AGENT_ID   default 1
GEMINI_API_KEYS   optional fallback keys
GEMINI_MODEL      default gemini-2.0-flash
LEAD_BOT          default musemusemusemusebot; lead sender for /say
PUBLIC_URL        optional override for RENDER_EXTERNAL_URL
ADMIN_KEY         required by /setup and /unset; also opens /feed
FEED_KEY          read-only key for /feed (SAY_KEY opens /feed too)
SAY_KEY           dedicated bearer key required to enable /say; unset means /say returns 503
WEBHOOK_SECRET    required to accept Telegram webhook requests
PORT              default 10000
```

## How a group message is answered

A bot replies when it is mentioned (`@username`), when someone replies to one of
its own messages, or when the text starts with a command addressed to it
(`/start@username`). `GROUP_REPLY_MODE=all` makes every bot answer everything,
which is usually not what you want. Messages from other bots are ignored.

### Videos

Asking for a video, asking where the videos are ("فين الفيديوهات"), and
complaining that they are late ("اخرتوا", "اتأخرتوا", "مفيش فيديوهات") all get
one fixed answer from `video_status_reply`: the render state. The fleet cannot
render, so with no render job record the answer says plainly that no render has
started and that rendering happens on Muse under Mo's account. An ETA appears
only when a record in `RENDER_JOBS` carries one, so the bot never promises a
video nobody is making. A request for the prompt, the plan or the shot list
stays with the brain, and so does a message that only mentions a video in
passing.

`GET /health` reports `video_guard`, so a deploy of this guard can be confirmed
without posting a test message into the group.

Tests are offline (no token, no network): `python3 -m unittest -v test_fleet`.

## Run locally

```
BOT_TOKENS=... ALLOWED_GROUP_ID=... PORT=8092 python3 fleet.py
```

## Operating notes (2027-01-01)

What cost time on the last real dispatch, so the next one skips it:

- `/feed` had no vault entry of its own, only `SAY_KEY` did, so reading replies meant opening the Render dashboard and revealing `FEED_KEY` by hand. Put `FEED_KEY` in the vault next to `SAY_KEY` and the round trip is one command each way.
- The `GitHub PAT (telegram-store)` vault entry is dead (GitHub answers 401), so a push has to go through the web UI. Replace it with a live token, or commits cost a browser session.
- Render does **not** auto-deploy this service from a push. A commit sits on `main` until the next cold start, so do not expect `/health` to show a new field until the free instance sleeps and wakes. The deploy hook works but needs a sandbox approval, so prefer a cold start.
- Telegram never delivers one bot's message to another, so a bot token cannot read the soldiers' replies; `/feed` is the only read path that exists, and it lives in memory. A deploy or restart clears it, so read before you deploy, not after.
- The order that worked: one `POST /say` per soldier, `target` = the bot's username without the `@`, body = the same brief for everyone. Nine of ten bots are in the fleet; `@Armydalybot` is not and rejects with `target_must_be_another_fleet_bot`.
