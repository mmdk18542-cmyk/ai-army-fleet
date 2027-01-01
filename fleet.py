#!/usr/bin/env python3
"""AI ARMY fleet runner.

One small service that runs a whole Telegram bot fleet.

Telegram delivers each bot's updates to /tg/<index> (webhook mode). The
handler answers instantly and does the thinking in a background thread, so a
cold-started free instance never makes Telegram retry and never double-replies.

Brains, in order:
  1. AI ARMY  POST {AIARMY_URL}/api/chat  -> {"reply": "..."}
  2. Gemini   rotating over GEMINI_API_KEYS
  3. a short Arabic apology

Endpoints
  GET  /                 tiny status page
  GET  /health           JSON status for uptime checks
  GET  /setup?key=K      (re)register webhooks for every token
  GET  /unset?key=K      remove webhooks (keeps the service idle)
  POST /tg/<index>       Telegram webhook for bot <index>

Environment
  BOT_TOKENS        comma / semicolon / newline separated bot tokens (required)
  ALLOWED_GROUP_ID  group where the fleet answers (required for group replies)
  ALLOWED_USER_ID   extra private chat allowed to talk to the bots
  GROUP_REPLY_MODE  mention (default) | all
  BACKEND_MODE      auto (default) | aiarmy | local
  AIARMY_URL        base URL of the AI ARMY API
  AIARMY_AGENT_ID   agent id used for /api/chat (default 1)
  GEMINI_API_KEYS   fallback keys, comma separated
  GEMINI_MODEL      default gemini-2.0-flash
  PUBLIC_URL        overrides RENDER_EXTERNAL_URL for webhook registration
  ADMIN_KEY         required by /setup and /unset
  WEBHOOK_SECRET    optional shared secret sent with every webhook
"""

import base64
import hmac
import json
import os
import re
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TELEGRAM_API = "https://api.telegram.org"
BOOT = time.time()

# Config can also arrive as a mounted secret file (Render Secret Files), which
# keeps the whole fleet's tokens out of the dashboard's environment editor.
# Real environment variables always win over the file.
for _candidate in ("/etc/secrets/fleet.env",
                   os.path.join(os.path.dirname(os.path.abspath(__file__)), "fleet.env")):
    if os.path.exists(_candidate):
        with open(_candidate, encoding="utf-8") as _fh:
            for _line in _fh:
                _line = _line.strip()
                if not _line or _line.startswith("#") or "=" not in _line:
                    continue
                _k, _v = _line.split("=", 1)
                os.environ.setdefault(_k.strip(), _v.strip())
        print("fleet: loaded config from %s" % _candidate, flush=True)


# --------------------------------------------------------------------- config
def env(name, default=""):
    value = os.environ.get(name)
    return default if value is None else value.strip()


def split_list(raw):
    out = []
    for chunk in raw.replace(";", ",").replace("\n", ",").split(","):
        item = chunk.strip().strip('"').strip("'")
        if item and item not in out:
            out.append(item)
    return out


BOT_TOKENS = split_list(env("BOT_TOKENS") or env("TELEGRAM_BOT_TOKEN"))
ALLOWED_GROUP_ID = env("ALLOWED_GROUP_ID")
ALLOWED_USER_ID = env("ALLOWED_USER_ID")
GROUP_REPLY_MODE = env("GROUP_REPLY_MODE", "mention").lower()
# One bot answers every human message in the group so the fleet never looks
# dead to someone who forgets the @mention. The rest stay mention/reply only.
LEAD_BOT = env("LEAD_BOT", "musemusemusemusebot").lower()
BACKEND_MODE = env("BACKEND_MODE", "auto").lower()
AIARMY_URL = env("AIARMY_URL", "https://ai-army-3d-api.onrender.com").rstrip("/")
AIARMY_AGENT_ID = env("AIARMY_AGENT_ID", "1")
GEMINI_KEYS = split_list(env("GEMINI_API_KEYS"))
GEMINI_MODEL = env("GEMINI_MODEL", "")
GEMINI_MODELS = split_list(env("GEMINI_MODELS", "gemini-3.5-flash,gemini-3.1-flash-lite"))
if GEMINI_MODEL and GEMINI_MODEL not in GEMINI_MODELS:
    GEMINI_MODELS.insert(0, GEMINI_MODEL)
OPENROUTER_KEYS = split_list(env("OPENROUTER_API_KEYS"))
OPENROUTER_MODELS = split_list(env("OPENROUTER_MODELS", "meta/muse-ember-1.1:free,nvidia/nemotron-3.5-lightning:free"))
GEMINI_BASE = env("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
PUBLIC_URL = (env("PUBLIC_URL") or env("RENDER_EXTERNAL_URL")).rstrip("/")
ADMIN_KEY = env("ADMIN_KEY")
# Dedicated key for the narrow, outbound /say route. Never reuse FEED_KEY.
SAY_KEY = env("SAY_KEY")
# Read-only key: unlocks /feed only, never /cleanup, /setup or /unset.
FEED_KEY = env("FEED_KEY")
# Read access for the feed. A dispatcher that holds the /say key can read the
# feed back too, so one operator key covers a full round trip.
FEED_AUTH = "feed-auth-v2"


def feed_key_ok(*candidates):
    """True when any supplied read key matches a configured one.

    FEED_KEY, ADMIN_KEY and SAY_KEY all open the read-only feed. An unset key
    never matches, so an empty value cannot open the feed.
    """
    for candidate in candidates:
        if not candidate:
            continue
        for configured in (FEED_KEY, ADMIN_KEY, SAY_KEY):
            if configured and hmac.compare_digest(candidate.encode("utf-8"),
                                                  configured.encode("utf-8")):
                return True
    return False
WEBHOOK_SECRET = env("WEBHOOK_SECRET")
MAX_REPLY = 3500
AIARMY_TIMEOUT = int(env("AIARMY_TIMEOUT", "5"))
GEMINI_TIMEOUT = int(env("GEMINI_TIMEOUT", "20"))
OPENROUTER_TIMEOUT = int(env("OPENROUTER_TIMEOUT", "25"))
# Reading a file with a model takes much longer than a text reply.
MEDIA_TIMEOUT = int(env("MEDIA_TIMEOUT", "90"))
# Telegram will not serve a bot a file over 20 MB, so stay under it.
MAX_MEDIA = int(env("MAX_MEDIA_BYTES", str(18 * 1024 * 1024)))
MEDIA_ACK = ("وصلني الملف. ابعتهولي في الشات الخاص هنا، "
             "عشان الملف نفسه مش بيوصل للي شغال عليه.")
MEDIA_PROMPT = (
    "انت مخرج ومونتير مصري شاطر، بتفكك فيديوهات للشغل. العضو %s بعت الملف ده في جروب شغل.\n"
    "%s"
    "لو الملف فيديو: اطلع شوت ليست مرقمة. قواعد لازم تلتزم بيها:\n"
    "- الوقت بالثواني برقم عشري واحد بس، زي 1.4.\n"
    "- كل شوت يبدأ من الرقم اللي الشوت اللي قبله انتهى عنده، مفيش فراغ ولا تداخل.\n"
    "- أول شوت يبدأ من 0.0، وآخر شوت ينتهي عند مدة الفيديو الحقيقية المكتوبة فوق بالظبط، متقرّبهاش لتحت.\n"
    "- قسّم على كل تغيير حقيقي في الكادر أو الحركة أو الموضوع، ومتقلش عن شوت لكل 1.5 ثانية.\n"
    "- أي نص أو لوجو أو علامة مائية ظاهرة على الشاشة اكتبها في خانة النص بمكانها، حتى لو صغيرة في ركن الكادر. لو مفيش نص خالص اكتب «مفيش نص على الشاشة».\n"
    "- الصوت: لو مفيش صوت خالص اكتب «مفيش صوت». متقولش موسيقى إلا لو سامع موسيقى فعلاً.\n"
    "- لو الفيديو لقطة واحدة متصلة، قول كده صريح وقسّمها حسب تغيّر الكادر أو الحركة.\n"
    "كل شوت في سطر واحد بالشكل ده بالظبط:\n"
    "الشوت 1 | 0.0 لـ 1.2 ث | كادر واسع | كاميرا ثابتة | مفيش نص على الشاشة | "
    "الصوت: وصف قصير | الانتقال: قطع مباشر\n"
    "وبعد الشوت ليست اكتب سطرين بس: الإيقاع العام، والانتقالات اللي اتستخدمت.\n"
    "لو الملف صورة: اكتب وصف تفصيلي للمشهد، الكادر والإضاءة والألوان والعناصر وأي نص موجود.\n"
    "اكتب بالمصري، من غير مقدمات. لو حاجة مش واضحة قول إنها مش واضحة بدل ما تخترعها."
)

print("fleet: %d token(s), backend=%s, group=%s, public=%s"
      % (len(BOT_TOKENS), BACKEND_MODE, ALLOWED_GROUP_ID, PUBLIC_URL or "unset"),
      flush=True)


def mask(token):
    """Never log a whole token."""
    if not token:
        return "****"
    tail = token.split(":")[-1]
    return "****" + tail[-4:]


# -------------------------------------------------------------------- logging
LOG_LOCK = threading.Lock()
RECENT = deque(maxlen=60)


def bot_index(token):
    """Which fleet slot a token belongs to, so logs never need a name."""
    try:
        return BOT_TOKENS.index(token)
    except (ValueError, AttributeError):
        return -1


def log(kind, code="", token=None):
    """Record a diagnostic line.

    /log is admin-only, and it stores no personal data: never a member's name,
    never reply text, never a token or an error string that might carry a key.
    Kind, a short machine code (message ids, counters, backend names) and the
    bot slot are enough to tell what happened.
    """
    stamp = time.strftime("%H:%M:%S")
    code = " ".join(str(code).split())[:80]
    line = "%s %s bot=%d %s" % (stamp, kind, bot_index(token), code)
    print(line, flush=True)
    with LOG_LOCK:
        RECENT.append({"t": stamp, "kind": kind, "bot": bot_index(token), "code": code})


# ------------------------------------------------------------------- telegram
class TelegramError(Exception):
    pass


def api_call(token, method, timeout=30, **params):
    url = "%s/bot%s/%s" % (TELEGRAM_API, token, method)
    data = json.dumps(params).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:300]
        raise TelegramError("%s -> HTTP %s %s" % (method, exc.code, body))
    except Exception as exc:
        raise TelegramError("%s -> %s" % (method, exc))
    if not payload.get("ok"):
        raise TelegramError("%s -> %s" % (method, payload.get("description")))
    return payload.get("result")


IDENTITY = {}
IDENTITY_LOCK = threading.Lock()


def identity(token):
    with IDENTITY_LOCK:
        known = IDENTITY.get(token)
    if known:
        return known
    me = api_call(token, "getMe")
    known = {
        "id": me.get("id"),
        "username": (me.get("username") or "").lower(),
        "first_name": me.get("first_name") or "",
        "is_bot": bool(me.get("is_bot")),
    }
    with IDENTITY_LOCK:
        IDENTITY[token] = known
    return known


# --------------------------------------------------------------------- brains
def post_json(url, body, headers=None, timeout=30):
    data = json.dumps(body).encode("utf-8")
    head = {"Content-Type": "application/json"}
    head.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=head)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def ask_aiarmy(prompt):
    payload = post_json("%s/api/chat" % AIARMY_URL,
                        {"message": prompt, "agent_id": int(AIARMY_AGENT_ID)},
                        timeout=AIARMY_TIMEOUT)
    reply = (payload.get("reply") or "").strip()
    if not reply:
        raise RuntimeError("aiarmy returned no reply")
    return reply


GEMINI_LOCK = threading.Lock()
GEMINI_NEXT = {"i": 0}


def ask_gemini(prompt):
    """Gemini, walking the model list and the key list on failure."""
    if not GEMINI_KEYS:
        raise RuntimeError("no gemini keys")
    errors = []
    with GEMINI_LOCK:
        start = GEMINI_NEXT["i"]
    for model in GEMINI_MODELS:
        for step in range(len(GEMINI_KEYS)):
            idx = (start + step) % len(GEMINI_KEYS)
            key = GEMINI_KEYS[idx]
            url = "%s/models/%s:generateContent?key=%s" % (GEMINI_BASE, model, urllib.parse.quote(key))
            body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
            try:
                payload = post_json(url, body, timeout=GEMINI_TIMEOUT)
                candidates = payload.get("candidates") or []
                if not candidates:
                    raise RuntimeError("no candidates")
                parts = (candidates[0].get("content") or {}).get("parts") or []
                text = "".join(p.get("text", "") for p in parts).strip()
                if not text:
                    raise RuntimeError("empty text")
                with GEMINI_LOCK:
                    GEMINI_NEXT["i"] = (idx + 1) % len(GEMINI_KEYS)
                return text
            except Exception as exc:
                errors.append("%s/key%d: %s" % (model, idx, str(exc)[:90]))
                continue
    raise RuntimeError("; ".join(errors) or "gemini failed")


def ask_openrouter(prompt):
    """OpenRouter, walking the model list and the key list on failure."""
    if not OPENROUTER_KEYS:
        raise RuntimeError("no openrouter keys")
    errors = []
    for model in OPENROUTER_MODELS:
        for idx, key in enumerate(OPENROUTER_KEYS):
            try:
                payload = post_json("https://openrouter.ai/api/v1/chat/completions",
                                    {"model": model, "messages": [{"role": "user", "content": prompt}]},
                                    headers={"Authorization": "Bearer %s" % key},
                                    timeout=OPENROUTER_TIMEOUT)
                choices = payload.get("choices") or []
                text = ((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
                if not text:
                    raise RuntimeError(str(payload.get("error", "empty reply"))[:90])
                return text
            except Exception as exc:
                errors.append("%s/key%d: %s" % (model, idx, str(exc)[:90]))
                continue
    raise RuntimeError("; ".join(errors) or "openrouter failed")


def think(prompt):
    """Return a reply string, or raise."""
    # Gemini answers reliably, so it goes first. OpenRouter is the spare brain
    # behind it, not in front of it. AI ARMY is last: it 502s most of the time.
    order = ["gemini", "openrouter", "aiarmy"] if BACKEND_MODE == "auto" else [BACKEND_MODE]
    errors = []
    for backend in order:
        try:
            if backend == "aiarmy":
                return ask_aiarmy(prompt)
            if backend in ("gemini", "local"):
                return ask_gemini(prompt)
            if backend == "openrouter":
                return ask_openrouter(prompt)
        except Exception as exc:
            errors.append("%s: %s" % (backend, str(exc)[:160]))
            log("brain-fail", backend)
    raise RuntimeError(" | ".join(errors) or "no backend")


# -------------------------------------------------------------------- routing
SEEN = deque(maxlen=2000)
SEEN_LOCK = threading.Lock()
STATS = {"updates": 0, "replies": 0, "ignored": 0, "errors": 0, "last_reply_at": None}
STATS_LOCK = threading.Lock()

# Last group messages the fleet saw, for a read-only dashboard feed.
FEED = deque(maxlen=200)
FEED_LOCK = threading.Lock()
# (token, message_id) of messages this process sent, so a bot can delete them.
SENT = deque(maxlen=200)
SENT_LOCK = threading.Lock()


def bump(name, **extra):
    with STATS_LOCK:
        STATS[name] = STATS.get(name, 0) + 1
        STATS.update(extra)


def first_seen(update_id):
    with SEEN_LOCK:
        if update_id in SEEN:
            return False
        SEEN.append(update_id)
        return True


def other_fleet_bot_addressed(me, text):
    """True when the message calls out a different bot in the fleet."""
    with IDENTITY_LOCK:
        others = [v["username"] for v in IDENTITY.values()
                  if v.get("username") and v["username"] != me["username"]]
    return any(("@" + name) in text for name in others)


def addressed_to(me, message):
    """Is this group message aimed at this bot?"""
    if GROUP_REPLY_MODE == "all":
        return True
    text = (message.get("text") or message.get("caption") or "").lower()
    username = me["username"]
    if username and ("@" + username) in text:
        return True
    reply = message.get("reply_to_message") or {}
    author = reply.get("from") or {}
    if author.get("id") == me["id"]:
        return True
    # The lead answers any human message in the group, unless the message is
    # calling out another bot, which then owns the answer. Bot senders never
    # reach here at all (handle_message drops them), so a lead reply can never
    # trigger another bot.
    if LEAD_BOT and username == LEAD_BOT and not other_fleet_bot_addressed(me, text):
        return True
    return False


VIDEO_LIMIT_REPLY = (
    "أقدر أكتب لك البرومبت وخطة الفيديو بالتفصيل، لكن ماقدرش أطلّع فيديو ولا ملف MP4 "
    "من هنا. الرندر نفسه بيحصل على Muse بحساب Mo."
)

# A question about where the videos are ("فين الفيديوهات") and a complaint that
# they are late or missing ("اخرتوا", "مفيش فيديوهات") are the same thing as a
# request for one: they must get the render state, not a free-form reply that can
# promise a video nobody is making.
VIDEO_NO_RENDER_REPLY = (
    "مفيش رندر بدأ ومفيش فيديو جاهز من ناحيتي. أنا بكتب البرومبت وخطة الفيديو، "
    "لكن الرندر نفسه بيحصل على Muse بحساب Mo، وأنا ماعنديش وصول للملف ولا بقدر أطلّع MP4. "
    "لو عايز برومبت أو شوت ليست جاهزة، قولي وأنا أعملها."
)


def normalize_ar(text):
    """Lower-case and flatten Arabic spelling, so one word list matches every form.

    Egyptian Arabic is typed with hamza, without hamza, with ة or ه, with ى or ي,
    with or without tashkeel. The pattern lists below are written in this
    normalized spelling, so they only have to be written once.
    """
    t = (text or "").lower()
    t = t.replace("\u0640", "")  # tatweel
    t = re.sub(r"[\u0610-\u061a\u064b-\u065f\u0670\u06d6-\u06ed]", "", t)  # tashkeel
    for src, dst in (("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ٱ", "ا"),
                     ("ى", "ي"), ("ة", "ه"), ("ؤ", "و"), ("ئ", "ي"),
                     ("؟", "?"), ("،", ",")):
        t = t.replace(src, dst)
    return t


# Words that name a video as a thing to produce, and words that turn a sentence
# into a request for one. Both have to be there, so talking about a video that
# already exists ("الفيديو اللي بعته حلو") is left to the normal brain.
VIDEO_NOUNS = tuple(normalize_ar(w) for w in (
    "فيديو", "فيديوهات", "فديو", "موڤي", "موفي", "كليب", "mp4", "video", "clip"))
VIDEO_ASKS = tuple(normalize_ar(w) for w in (
    "اعمل", "إعمل", "أعمل", "اعملي", "طلع", "طلّع", "أطلع", "اطلع", "انشئ", "أنشئ",
    "انشي", "ولد", "رندر", "صمم", "جهز", "جهّز", "ارسل", "أرسل", "ابعت", "نزّل",
    "حمّل", "export", "generate", "make", "create", "send", "render", "deliver",
    "عايز", "عاوز", "محتاج", "ممكن", "مطلوب"))
# Asking for the prompt or the plan is a request the bot can actually serve, so
# those messages stay with the brain.
VIDEO_DOCS = tuple(normalize_ar(w) for w in (
    "برومبت", "بروبت", "prompt", "خطة", "سيناريو", "سكريبت", "script", "shot list"))
VIDEO_SECONDS = re.compile(r"\d+\s*(ثاني|ثواني|ثانية|sec)", re.I)

# "you are late" with no video word at all. In this group the standing subject
# is the videos, and the honest render state is the right answer to it.
VIDEO_LATE_WORDS = tuple(normalize_ar(w) for w in (
    "اخرتوا", "اخرتو", "اتاخرتوا", "اتاخرتو", "اتاخرتم", "اتاخرنا",
    "متاخرين", "متاخر"))

# Status questions and complaints. Every pattern keeps a video noun next to the
# marker that asks about it, so "الفيديو اللي بعته حلو" or "شوفت الفيديو ده؟"
# stay with the brain instead of being answered with a render report.
# Written in normalize_ar() spelling: no hamza, ه not ة, ي not ى.
_VIDEO_NOUN_RE = r"(?:فيديوهات|فيديوهاتنا|فيديوهاتكو|فيديو|فديو|كليب|موفي|موڤي|mp4)"
VIDEO_STATUS_PATTERNS = tuple(re.compile(p) for p in (
    r"(?:فين|وين)\s+(?:ال|ه)?" + _VIDEO_NOUN_RE,
    _VIDEO_NOUN_RE + r"\s*(?:فين|وين)",
    r"(?:مفيش|مافيش|مش\s+في|لسه\s+مفيش|لسا\s+مفيش)\s*(?:ولا\s*)?" + _VIDEO_NOUN_RE,
    _VIDEO_NOUN_RE + r"\s+(?:مش|لسه|لسا)\s+(?:نازل|نازله|واصل|وصل|جاهز|جاهزه|خلص|خلصت)",
    r"(?:مش|لسه|لسا)\s+(?:نازل|واصل|جاهز|خلص)\w*\s+" + _VIDEO_NOUN_RE,
    r"(?:امتي|هتنزل|هتخلص|هيخلص|هيجهز|هيجي)\s+(?:ال)?" + _VIDEO_NOUN_RE,
    _VIDEO_NOUN_RE + r"\s*(?:امتي|هتنزل|هتخلص|هيخلص)",
    r"(?:نزلتوا|نزلتو|خلصتوا|خلصتو|جهزتوا|جهزتو|بعتتوا|بعتتو|عملتوا|عملتو)\s+(?:ال)?"
    + _VIDEO_NOUN_RE,
    r"(?:وصل|واصل|نزل|نازل|جاهز)\s+(?:ال)?" + _VIDEO_NOUN_RE + r"\s*\?",
    _VIDEO_NOUN_RE + r"\s+(?:وصل|وصلت|نزل|نزلت|جاهز|جاهزه|خلص|خلصت)\s*\?",
    r"(?:مستني|مستنيين|منتظر|منتظرين)\s+(?:ال)?" + _VIDEO_NOUN_RE,
))

# A render only exists when a real renderer records one here:
# chat_id -> {"state": "...", "eta": "..."}. Nothing in this service can start
# a render, so this stays empty, and the honest answer never invents a job that
# is not in it.
RENDER_JOBS = {}
RENDER_JOBS_LOCK = threading.Lock()
# Bumped when the video guard changes, so a deploy of it can be confirmed from
# /health instead of by posting a test message into the group.
VIDEO_GUARD = "video-status-v2"


def active_render_job(chat_id):
    """The render record for this chat, or None when no render was ever started."""
    with RENDER_JOBS_LOCK:
        job = RENDER_JOBS.get(str(chat_id))
    return dict(job) if job else None


def video_status_reply(chat_id):
    """Answer "where are the videos" with the render state, nothing more.

    With no job record it says plainly that no render has started and that the
    render happens on Muse under Mo's account. An ETA appears only when the
    record itself carries one, so the reply can never promise a video that no
    renderer is making.
    """
    job = active_render_job(chat_id)
    if not job:
        return VIDEO_NO_RENDER_REPLY
    bits = ["في شغل متسجل عندي: %s." % (job.get("state") or "من غير حالة واضحة")]
    if job.get("eta"):
        bits.append("الوقت المتوقع في السجل: %s." % job["eta"])
    bits.append("الرندر نفسه بيحصل على Muse بحساب Mo، وأنا ماعنديش الملف.")
    return " ".join(bits)


def video_intent(text):
    """Return "" for any other message, else "ask" or "status".

    "ask" is a request to make or hand over a video. "status" is a question
    about where the videos are, or a complaint that they are late or missing:
    both get the render state, and a status answer never promises a new render.
    """
    t = normalize_ar(text)
    if not t:
        return ""
    if any(word in t for word in VIDEO_DOCS):
        return ""
    if any(word in t for word in VIDEO_LATE_WORDS):
        return "status"
    if not any(word in t for word in VIDEO_NOUNS):
        return ""
    if any(pattern.search(t) for pattern in VIDEO_STATUS_PATTERNS):
        return "status"
    if any(word in t for word in VIDEO_ASKS):
        return "ask"
    return "ask" if VIDEO_SECONDS.search(t) else ""


def wants_video(text):
    """Is this message asking for a video, or asking where one is?"""
    return bool(video_intent(text))


def clean_prompt(message, me):
    text = message.get("text") or message.get("caption") or ""
    if me["username"]:
        text = text.replace("@" + me["username"], "")
        text = text.replace("@" + me["username"].capitalize(), "")
    text = text.strip()
    if text.startswith("/"):
        parts = text.split(None, 1)
        head = parts[0].split("@")[0]
        text = (parts[1] if len(parts) > 1 else head.lstrip("/")).strip()
    return text


MEDIA_KEYS = ("video", "video_note", "photo", "document", "animation", "audio", "voice")


def media_kind(message):
    """Which kind of file the message carries, if any."""
    for key in MEDIA_KEYS:
        if message.get(key):
            return key
    return ""


def fetch_media(token, message):
    """Download the file a message carries. Returns (bytes, mime, kind)."""
    kind = media_kind(message)
    if not kind:
        return None, "", ""
    if kind == "photo":
        best = max(message["photo"], key=lambda p: (p.get("file_size") or 0, p.get("width") or 0))
        file_id = best.get("file_id")
        mime = "image/jpeg"
        declared = best.get("file_size") or 0
    else:
        obj = message.get(kind) or {}
        file_id = obj.get("file_id")
        mime = obj.get("mime_type") or {
            "video": "video/mp4",
            "video_note": "video/mp4",
            "animation": "video/mp4",
            "audio": "audio/mpeg",
            "voice": "audio/ogg",
        }.get(kind, "application/octet-stream")
        declared = obj.get("file_size") or 0
    if not file_id:
        return None, "", kind
    if declared and declared > MAX_MEDIA:
        raise RuntimeError("file_too_big")
    got = api_call(token, "getFile", file_id=file_id, timeout=30)
    path = (got or {}).get("file_path")
    if not path:
        raise RuntimeError("no_file_path")
    url = "https://api.telegram.org/file/bot%s/%s" % (token, path)
    with urllib.request.urlopen(url, timeout=60) as resp:
        data = resp.read(MAX_MEDIA + 1)
    if len(data) > MAX_MEDIA:
        raise RuntimeError("file_too_big")
    return data, mime, kind


def media_hint(message):
    """A duration line for the prompt, when Telegram tells us one."""
    obj = (message.get("video") or message.get("video_note")
           or message.get("animation") or {})
    dur = obj.get("duration")
    if dur:
        return "مدة الفيديو حوالي %s ثانية.\n" % dur
    return ""


def ask_gemini_media(prompt, data, mime):
    """Send a file to Gemini and get text back."""
    if not GEMINI_KEYS:
        raise RuntimeError("no gemini keys")
    blob = base64.b64encode(data).decode("ascii")
    body = {"contents": [{"role": "user", "parts": [
        {"text": prompt},
        {"inline_data": {"mime_type": mime, "data": blob}},
    ]}], "generationConfig": {"maxOutputTokens": 2048}}
    errors = []
    for model in GEMINI_MODELS:
        for idx, key in enumerate(GEMINI_KEYS):
            url = "%s/models/%s:generateContent?key=%s" % (
                GEMINI_BASE, model, urllib.parse.quote(key))
            try:
                payload = post_json(url, body, timeout=MEDIA_TIMEOUT)
                candidates = payload.get("candidates") or []
                if not candidates:
                    raise RuntimeError("no candidates")
                parts = (candidates[0].get("content") or {}).get("parts") or []
                text = "".join(p.get("text", "") for p in parts).strip()
                if not text:
                    raise RuntimeError("empty text")
                return text
            except Exception as exc:
                errors.append("%s/key%d: %s" % (model, idx, type(exc).__name__))
                continue
    raise RuntimeError("media: " + "; ".join(errors))


def send_reply(token, chat_id, message, name, reply, kind="replied"):
    reply = (reply or "").strip()[:MAX_REPLY]
    if not reply:
        return
    try:
        sent = api_call(token, "sendMessage", chat_id=chat_id, text=reply,
                        reply_to_message_id=message.get("message_id"),
                        allow_sending_without_reply=True, timeout=30)
        sent_id = (sent or {}).get("message_id")
        if sent_id:
            with SENT_LOCK:
                SENT.append((token, chat_id, sent_id))
        bump("replies", last_reply_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        log(kind, "msg=%s" % sent_id, token)
    except TelegramError as exc:
        log("send-fail", "reply_to=%s" % message.get("message_id"), token)
        bump("errors")


def handle_message(token, update):
    me = identity(token)
    message = update.get("message") or update.get("edited_message") or {}
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    chat_id = chat.get("id")
    chat_type = chat.get("type")

    if chat_type in ("group", "supergroup") and str(chat_id) == str(ALLOWED_GROUP_ID):
        with FEED_LOCK:
            # Every bot's webhook sees the same group message; keep one row.
            if not any(item["message_id"] == message.get("message_id") for item in FEED):
                FEED.append({
                    "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "message_id": message.get("message_id"),
                    "sender": sender.get("first_name") or sender.get("username") or "?",
                    "username": sender.get("username") or "",
                    "is_bot": bool(sender.get("is_bot")),
                    "text": (message.get("text") or message.get("caption") or "")[:2000],
                    "seen_by": me["username"],
                })

    if sender.get("is_bot"):
        # One exception, so the lead can hand a job to a single soldier: a
        # message from the lead that @mentions exactly one other fleet bot is
        # delivered to that bot. Every other bot message is dropped, and a
        # soldier's own reply is a bot message too, so the fleet cannot loop.
        lead_ok = bool(LEAD_BOT) and (sender.get("username") or "").lower() == LEAD_BOT
        text_low = (message.get("text") or message.get("caption") or "").lower()
        mine = ("@" + (me["username"] or "").lower())
        # Delivered only when the lead names this bot and names no other
        # fleet bot, so one command reaches exactly one soldier.
        if not (lead_ok and mine and mine in text_low):
            return bump("ignored")
        if other_fleet_bot_addressed(me, text_low):
            return bump("ignored")
    if sender.get("id") == me["id"]:
        return bump("ignored")

    if chat_type in ("group", "supergroup"):
        if not ALLOWED_GROUP_ID:
            log("ignore", "no_group_id", token)
            return bump("ignored")
        if str(chat_id) != str(ALLOWED_GROUP_ID):
            log("ignore", "wrong_group", token)
            return bump("ignored")
        if not addressed_to(me, message):
            return bump("ignored")
    elif chat_type == "private":
        if ALLOWED_USER_ID and str(sender.get("id")) != ALLOWED_USER_ID:
            return bump("ignored")
    else:
        return bump("ignored")

    name = sender.get("first_name") or "عضو"
    who = me["first_name"] or me["username"] or "بوت"
    is_lead = bool(LEAD_BOT and me["username"] == LEAD_BOT)
    text_raw = (message.get("text") or message.get("caption") or "").strip()

    # A video request, a "where are the videos" question and a "you are late"
    # complaint all get the render state instead of a brain that can promise a
    # render it has no way to do. Fixed text, no ETA without a job record, no
    # "on it", no file.
    intent = video_intent(text_raw)
    if intent == "status":
        log("video-status", "msg=%s" % message.get("message_id"), token)
        return send_reply(token, chat_id, message, name, video_status_reply(chat_id),
                          kind="replied-video-status")
    if intent:
        log("video-limit", "msg=%s" % message.get("message_id"), token)
        return send_reply(token, chat_id, message, name, VIDEO_LIMIT_REPLY,
                          kind="replied-video-limit")

    # A file with no caption used to fall through to a greeting, so a video sent
    # with no text got silence. Now the lead actually opens the file and answers
    # with a shot list, and only falls back to the short line if the read fails.
    if media_kind(message) and (is_lead or chat_type == "private"):
        try:
            data, mime, kind = fetch_media(token, message)
            if not data:
                raise RuntimeError("no_media_bytes")
            ask = MEDIA_PROMPT % (name, media_hint(message))
            if text_raw:
                ask += "\nكلام العضو مع الملف: %s" % text_raw[:500]
            reply = ask_gemini_media(ask, data, mime)
            return send_reply(token, chat_id, message, name, reply, kind="replied-media")
        except Exception as exc:
            log("media-fail", type(exc).__name__, token)
            return send_reply(token, chat_id, message, name, MEDIA_ACK,
                              kind="replied-media-fallback")

    prompt = clean_prompt(message, me)
    if not prompt:
        if not (is_lead or chat_type == "private"):
            return bump("ignored")
        prompt = "سلّم على الجروب في سطر واحد."
    full_prompt = ("أنت %s، واحد من فريق بوتات في جروب تليجرام اسمه «My army». "
                   "%s"
                   "العضو %s كتب: %s\n"
                   "رد بإيجاز (سطرين أو تلاتة) بالعامية المصرية، بصفتك البوت ده، "
                   "من غير ما تعرّف نفسك في كل مرة."
                   % (who, name, ("أنت البوت المسؤول عن الرد على أي رسالة في الجروب. " if is_lead else ""), prompt))

    try:
        api_call(token, "sendChatAction", chat_id=chat_id, action="typing", timeout=15)
    except TelegramError:
        pass

    try:
        reply = think(full_prompt)
    except Exception as exc:
        log("think-fail", "backends_failed", token)
        bump("errors")
        reply = "معلش، الدماغ مش راضية ترد دلوقتي. جرّب تاني بعد شوية."

    send_reply(token, chat_id, message, name, reply)


def process(token, update):
    try:
        bump("updates")
        if not first_seen(update.get("update_id")):
            return
        handle_message(token, update)
    except Exception as exc:
        bump("errors")
        log("crash", type(exc).__name__, token)


# -------------------------------------------------------------------- webhooks
def webhook_url(index):
    return "%s/tg/%d" % (PUBLIC_URL, index)


def register_webhooks(drop_pending=False):
    """Register the webhook for every bot.

    drop_pending is only for a deliberate reset: on a normal boot the service
    must NOT drop updates, because a free instance sleeps and Telegram queues
    what arrives meanwhile. Dropping on every boot would silently swallow a
    message sent while the instance was down.
    """
    if not PUBLIC_URL:
        return {"ok": False, "error": "PUBLIC_URL / RENDER_EXTERNAL_URL is not set"}
    out = []
    for index, token in enumerate(BOT_TOKENS):
        item = {"index": index}
        try:
            me = identity(token)
            item["username"] = me["username"]
            params = {"url": webhook_url(index), "drop_pending_updates": bool(drop_pending),
                      "allowed_updates": ["message", "edited_message"]}
            if WEBHOOK_SECRET:
                params["secret_token"] = WEBHOOK_SECRET
            api_call(token, "setWebhook", **params)
            item["webhook"] = webhook_url(index)
            item["ok"] = True
        except Exception as exc:
            item["ok"] = False
            item["error"] = str(exc)[:200]
        out.append(item)
        log("setup", "index=%s ok=%s" % (index, item.get("ok")), token)
    return {"ok": all(i.get("ok") for i in out), "bots": out}


def remove_webhooks():
    out = []
    for token in BOT_TOKENS:
        item = {}
        try:
            me = identity(token)
            item["username"] = me["username"]
            api_call(token, "deleteWebhook", drop_pending_updates=False)
            item["ok"] = True
        except Exception as exc:
            item["ok"] = False
            item["error"] = str(exc)[:200]
        out.append(item)
    return {"ok": True, "bots": out}


# ---------------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    server_version = "aiarmy-fleet"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        raw = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except Exception:
            pass

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _handle_say(self):
        # Read the request body before any refusal. An unread body stays in the
        # connection, and behind a proxy that reuses its upstream socket it
        # desyncs the next request, so a refused /say could break the call that
        # follows it. Drain first, then decide.
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self.close_connection = True
            self._json(400, {"ok": False, "error": "invalid_content_length"})
            return
        if length < 0:
            self.close_connection = True
            self._json(400, {"ok": False, "error": "invalid_content_length"})
            return
        if length > 8192:
            # Too large to drain safely: answer and close so the socket is not reused.
            self.close_connection = True
            self._json(413, {"ok": False, "error": "request_too_large"})
            return
        raw_body = self.rfile.read(length) if length > 0 else b""
        # Fail closed: /say is disabled until a dedicated key is configured.
        if not SAY_KEY:
            self._json(503, {"ok": False, "error": "say_not_configured"})
            return
        authorization = self.headers.get("Authorization") or ""
        scheme, separator, supplied = authorization.partition(" ")
        authorized = (scheme.lower() == "bearer" and bool(separator) and bool(supplied)
                      and hmac.compare_digest(supplied.encode("utf-8"),
                                              SAY_KEY.encode("utf-8")))
        if not authorized:
            self._json(403, {"ok": False, "error": "unauthorized"})
            return
        if not ALLOWED_GROUP_ID:
            self._json(503, {"ok": False, "error": "group_not_configured"})
            return
        if not raw_body:
            self._json(400, {"ok": False, "error": "json_body_required"})
            return
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._json(400, {"ok": False, "error": "invalid_json"})
            return
        if not isinstance(payload, dict):
            self._json(400, {"ok": False, "error": "json_object_required"})
            return
        target = payload.get("target")
        text = payload.get("text")
        if not isinstance(target, str) or not isinstance(text, str):
            self._json(400, {"ok": False, "error": "target_and_text_required"})
            return
        target = target.strip()
        if target.startswith("@"):
            target = target[1:]
        if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", target):
            self._json(400, {"ok": False, "error": "invalid_target"})
            return
        target = target.lower()
        text = text.strip()
        if not text:
            self._json(400, {"ok": False, "error": "text_required"})
            return

        # Only dispatch to identities already loaded by the normal boot setup.
        # A cold or incomplete fleet fails closed instead of doing a new lookup.
        with IDENTITY_LOCK:
            by_username = {
                (info.get("username") or "").lower(): (token, info)
                for token, info in IDENTITY.items() if info.get("username")
            }
        lead_username = LEAD_BOT.lower()
        lead_entry = by_username.get(lead_username)
        if not lead_entry:
            self._json(503, {"ok": False, "error": "lead_not_ready"})
            return
        target_entry = by_username.get(target)
        if not target_entry or target == lead_username:
            self._json(400, {"ok": False, "error": "target_must_be_another_fleet_bot"})
            return

        outgoing = "@%s %s" % (target, text)
        if len(outgoing) > MAX_REPLY:
            self._json(413, {"ok": False, "error": "text_too_long"})
            return
        if other_fleet_bot_addressed(target_entry[1], outgoing.lower()):
            self._json(400, {"ok": False, "error": "one_fleet_bot_per_request"})
            return
        try:
            sent = api_call(lead_entry[0], "sendMessage", chat_id=ALLOWED_GROUP_ID,
                            text=outgoing, timeout=30)
        except Exception as exc:
            log("say-fail", type(exc).__name__, lead_entry[0])
            self._json(502, {"ok": False, "error": "telegram_send_failed"})
            return
        self._json(200, {"ok": True, "message_id": (sent or {}).get("message_id"),
                         "sent_as": lead_username, "target": target})

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        if path in ("/", "/health", "/healthz", "/ping"):
            with STATS_LOCK:
                stats = dict(STATS)
            # Public, so it carries no names, no handles and no text.
            with IDENTITY_LOCK:
                bots_seen = len(IDENTITY)
            self._json(200, {
                "ok": True,
                "service": "aiarmy-fleet",
                "tokens": len(BOT_TOKENS),
                "bots_seen": bots_seen,
                "backend": BACKEND_MODE,
                "video_guard": VIDEO_GUARD,
                "feed_auth": FEED_AUTH,
                "stats": stats,
                "uptime_s": int(time.time() - BOOT),
            })
            return
        if path in ("/setup", "/unset"):
            key = (query.get("key") or [""])[0]
            if not ADMIN_KEY or key != ADMIN_KEY:
                self._json(403, {"ok": False, "error": "bad key"})
                return
            if path == "/setup":
                drop = (query.get("drop") or ["0"])[0] in ("1", "true", "yes")
                self._json(200, register_webhooks(drop_pending=drop))
            else:
                self._json(200, remove_webhooks())
            return
        if path == "/feed":
            key = (query.get("key") or [""])[0]
            authorization = self.headers.get("Authorization") or ""
            scheme, separator, supplied = authorization.partition(" ")
            bearer = supplied if (scheme.lower() == "bearer" and separator) else ""
            if not feed_key_ok(key, bearer):
                self._json(403, {"ok": False, "error": "bad key"})
                return
            try:
                limit = min(int((query.get("limit") or ["50"])[0]), 200)
            except ValueError:
                limit = 50
            with FEED_LOCK:
                items = list(FEED)[-limit:]
            self._json(200, {"ok": True, "group": ALLOWED_GROUP_ID, "count": len(items), "messages": items})
            return
        if path == "/cleanup":
            key = (query.get("key") or [""])[0]
            if not ADMIN_KEY or key != ADMIN_KEY:
                self._json(403, {"ok": False, "error": "bad key"})
                return
            with SENT_LOCK:
                pending = list(SENT)
                SENT.clear()
            removed = []
            for token, chat_id, message_id in pending:
                try:
                    api_call(token, "deleteMessage", chat_id=chat_id, message_id=message_id, timeout=15)
                    removed.append(message_id)
                except Exception as exc:
                    removed.append("fail:%s:%s" % (message_id, str(exc)[:60]))
            self._json(200, {"ok": True, "deleted": removed})
            return
        if path == "/analyze":
            # Admin-only dry run of the media path: reads a file the fleet can
            # already see and returns the breakdown without posting anything.
            key = (query.get("key") or [""])[0]
            if not ADMIN_KEY or key != ADMIN_KEY:
                self._json(403, {"ok": False, "error": "bad key"})
                return
            file_id = (query.get("file_id") or [""])[0]
            mime = (query.get("mime") or ["video/mp4"])[0]
            if not file_id or not BOT_TOKENS:
                self._json(400, {"ok": False, "error": "file_id required"})
                return
            try:
                got = api_call(BOT_TOKENS[0], "getFile", file_id=file_id, timeout=30)
                fpath = (got or {}).get("file_path")
                if not fpath:
                    raise RuntimeError("no_file_path")
                url = "https://api.telegram.org/file/bot%s/%s" % (BOT_TOKENS[0], fpath)
                with urllib.request.urlopen(url, timeout=60) as resp:
                    data = resp.read(MAX_MEDIA + 1)
                if len(data) > MAX_MEDIA:
                    raise RuntimeError("file_too_big")
                hint = ""
                secs = (query.get("duration") or [""])[0]
                if secs:
                    hint = "مدة الفيديو حوالي %s ثانية.\n" % secs
                text = ask_gemini_media(MEDIA_PROMPT % ("Mo", hint), data, mime)
                self._json(200, {"ok": True, "bytes": len(data), "text": text})
            except Exception as exc:
                log("analyze-fail", type(exc).__name__)
                self._json(500, {"ok": False, "error": type(exc).__name__})
            return
        if path == "/log":
            key = (query.get("key") or [""])[0]
            if not ADMIN_KEY or key != ADMIN_KEY:
                self._json(403, {"ok": False, "error": "bad key"})
                return
            with LOG_LOCK:
                self._json(200, {"recent": list(RECENT)})
            return
        self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/say":
            self._handle_say()
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        # Fail closed: without a configured secret every webhook call is
        # refused, because /tg/<index> would otherwise let anyone post fake
        # updates into the fleet.
        if not WEBHOOK_SECRET:
            log("webhook-reject", "no_secret_configured")
            self._json(403, {"ok": False, "error": "webhook secret not configured"})
            return
        given = self.headers.get("X-Telegram-Bot-Api-Secret-Token") or ""
        if not hmac.compare_digest(given, WEBHOOK_SECRET):
            self._json(403, {"ok": False, "error": "bad secret token"})
            return
        if not parsed.path.startswith("/tg/"):
            self._json(404, {"ok": False})
            return
        try:
            index = int(parsed.path.rsplit("/", 1)[-1])
            token = BOT_TOKENS[index]
        except (ValueError, IndexError):
            self._json(404, {"ok": False, "error": "no such bot"})
            return
        # Acknowledge first: Telegram must not retry because a brain is slow.
        self._json(200, {"ok": True})
        try:
            update = json.loads(raw.decode("utf-8"))
        except Exception:
            return
        threading.Thread(target=process, args=(token, update), daemon=True).start()


def main():
    port = int(env("PORT", "10000"))
    if not BOT_TOKENS:
        print("fleet: BOT_TOKENS is empty, nothing to run", flush=True)
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print("fleet: listening on %d" % port, flush=True)

    def boot():
        time.sleep(2)
        if BOT_TOKENS and PUBLIC_URL:
            result = register_webhooks()
            log("boot", "webhooks ok=%s secret=%s" % (result.get("ok"), bool(WEBHOOK_SECRET)))
    threading.Thread(target=boot, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
