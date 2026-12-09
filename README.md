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
| `GET /log` | last 60 log lines |
| `POST /tg/<index>` | Telegram webhook for bot `<index>` |

Webhooks are registered automatically on boot when `PUBLIC_URL` (or Render's
`RENDER_EXTERNAL_URL`) is set.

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
ADMIN_KEY         required by /setup and /unset
WEBHOOK_SECRET    optional shared secret for webhook calls
PORT              default 10000
```

## How a group message is answered

A bot replies when it is mentioned (`@username`), when someone replies to one of
its own messages, or when the text starts with a command addressed to it
(`/start@username`). `GROUP_REPLY_MODE=all` makes every bot answer everything,
which is usually not what you want. Messages from other bots are ignored.

## Run locally

```
BOT_TOKENS=... ALLOWED_GROUP_ID=... PORT=8092 python3 fleet.py
```
