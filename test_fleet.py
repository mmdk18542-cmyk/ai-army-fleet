#!/usr/bin/env python3
"""Offline regression tests for the fleet's video guard.

No network, no Telegram call: every test either exercises the pure intent and
reply functions, or runs handle_message with identity, send_reply and think
replaced, so the whole routing decision is checked without a bot token.

Run with:  python3 -m unittest -v test_fleet
"""

import os
import unittest
from unittest import mock

# Config has to exist before fleet.py is imported, because it reads the
# environment at import time.
os.environ.setdefault("BOT_TOKENS", "1:test")
os.environ.setdefault("ALLOWED_GROUP_ID", "12345")
os.environ.setdefault("WEBHOOK_SECRET", "test-secret")

import fleet  # noqa: E402  (import order is deliberate)

CHAT_ID = 12345
LEAD = {"id": 1, "username": "musemusemusemusebot", "first_name": "Muse 1", "is_bot": True}

# The five messages from the Dec 11 evening conversation, plus the variants
# Mo actually types. Every one of them is a question about the videos or a
# complaint that they are late or missing.
STATUS_MESSAGES = (
    "فين الفيديوهات",
    "فين الفيديو",
    "اخرتوا",
    "اتأخرتوا",
    "مفيش فيديوهات",
    "هو الفيديوهات فين؟",
    "الفيديوهات فين",
    "اتأخرتوا علينا",
    "متأخرين يا رجالة",
    "لسه مفيش فيديو نزل",
    "الفيديوهات مش نازلة",
    "امتى الفيديوهات",
    "خلصتوا الفيديوهات؟",
    "نزلتوا الفيديوهات؟",
    "وصل الفيديو؟",
    "مستنيين الفيديوهات",
)

# Requests the bot can actually serve, or messages that only mention a video:
# these must keep going to the normal brain.
OTHER_MESSAGES = (
    "اكتبلي برومبت فيديو 10 ثواني عن القمر",
    "عايز خطة فيديو عن الفيوم",
    "اكتب سيناريو فيديو قصير",
    "الفيديو اللي بعته امبارح حلو",
    "شوفت الفيديو ده؟",
    "الفيديو ده تحفة",
    "الجو حر النهاردة",
    "فين القهوة",
    "ابعتلي الملف على الواتس",
)

# Words that would imply a render is on its way. None of the fixed replies may
# carry one, and the status reply may only carry an ETA that a job record holds.
PROMISE_WORDS = ("هينزل", "هنزله", "قريب", "استنى", "حالا", "في الطريق",
                 "بنجهز", "دقايق", "باقي شوية", "تحت التنفيذ", "جاري التنفيذ")


def group_update(text, message_id=11):
    return {"update_id": message_id, "message": {
        "message_id": message_id,
        "from": {"id": 777, "first_name": "Mo", "is_bot": False},
        "chat": {"id": CHAT_ID, "type": "supergroup"},
        "text": text,
    }}


class IntentTests(unittest.TestCase):
    def test_status_questions_and_complaints_route_to_render_state(self):
        for text in STATUS_MESSAGES:
            with self.subTest(text=text):
                self.assertEqual(fleet.video_intent(text), "status")
                self.assertTrue(fleet.wants_video(text))

    def test_direct_request_still_asks_for_a_video(self):
        for text in ("اعمل فيديو 5 ثواني", "ممكن فيديو 10 ثواني عن البحر"):
            with self.subTest(text=text):
                self.assertEqual(fleet.video_intent(text), "ask")

    def test_prompt_requests_and_video_mentions_are_left_alone(self):
        for text in OTHER_MESSAGES:
            with self.subTest(text=text):
                self.assertEqual(fleet.video_intent(text), "")
                self.assertFalse(fleet.wants_video(text))

    def test_empty_and_noise_input(self):
        for text in ("", "   ", None, "؟؟", "تمام"):
            with self.subTest(text=text):
                self.assertEqual(fleet.video_intent(text), "")


class ReplyTests(unittest.TestCase):
    def test_no_render_reply_says_plainly_nothing_started(self):
        reply = fleet.video_status_reply(CHAT_ID)
        self.assertIn("مفيش رندر بدأ", reply)
        self.assertIn("Muse", reply)
        self.assertIn("Mo", reply)
        for word in PROMISE_WORDS:
            with self.subTest(word=word):
                self.assertNotIn(word, reply)

    def test_direct_request_reply_promises_nothing(self):
        for word in PROMISE_WORDS:
            with self.subTest(word=word):
                self.assertNotIn(word, fleet.VIDEO_LIMIT_REPLY)

    def test_job_record_is_the_only_source_of_an_eta(self):
        with mock.patch.dict(fleet.RENDER_JOBS, {}, clear=True):
            self.assertIsNone(fleet.active_render_job(CHAT_ID))
            self.assertEqual(fleet.video_status_reply(CHAT_ID), fleet.VIDEO_NO_RENDER_REPLY)

        with mock.patch.dict(fleet.RENDER_JOBS, {str(CHAT_ID): {"state": "قيد الرندر"}}, clear=True):
            reply = fleet.video_status_reply(CHAT_ID)
            self.assertIn("قيد الرندر", reply)
            self.assertNotIn("الوقت المتوقع", reply)

        with mock.patch.dict(fleet.RENDER_JOBS,
                             {str(CHAT_ID): {"state": "قيد الرندر", "eta": "بكرة 6 مساء"}},
                             clear=True):
            reply = fleet.video_status_reply(CHAT_ID)
            self.assertIn("قيد الرندر", reply)
            self.assertIn("بكرة 6 مساء", reply)

    def test_job_record_is_per_chat(self):
        with mock.patch.dict(fleet.RENDER_JOBS, {str(CHAT_ID): {"state": "قيد الرندر"}}, clear=True):
            self.assertEqual(fleet.video_status_reply(999), fleet.VIDEO_NO_RENDER_REPLY)


class FeedAuthTests(unittest.TestCase):
    def test_any_configured_read_key_opens_the_feed(self):
        with mock.patch.object(fleet, "FEED_KEY", "feed"), \
             mock.patch.object(fleet, "ADMIN_KEY", "admin"), \
             mock.patch.object(fleet, "SAY_KEY", "say"):
            self.assertTrue(fleet.feed_key_ok("feed"))
            self.assertTrue(fleet.feed_key_ok("admin"))
            self.assertTrue(fleet.feed_key_ok("say"))
            self.assertTrue(fleet.feed_key_ok("", "say"))
            self.assertFalse(fleet.feed_key_ok("nope"))
            self.assertFalse(fleet.feed_key_ok(""))
            self.assertFalse(fleet.feed_key_ok(None))

    def test_unset_keys_never_match(self):
        with mock.patch.object(fleet, "FEED_KEY", ""), \
             mock.patch.object(fleet, "ADMIN_KEY", ""), \
             mock.patch.object(fleet, "SAY_KEY", ""):
            self.assertFalse(fleet.feed_key_ok(""))
            self.assertFalse(fleet.feed_key_ok("anything"))


class RoutingTests(unittest.TestCase):
    """handle_message end to end, with identity, send_reply and think replaced."""

    def run_message(self, text):
        sent = {}

        def fake_send_reply(token, chat_id, message, name, reply, kind="replied"):
            sent["reply"] = reply
            sent["kind"] = kind
            return None

        calls = []

        def no_network(token, method, timeout=30, **params):
            # api_call is the only way out to Telegram or a brain, so recording
            # it proves the whole decision happened offline.
            calls.append(method)
            if method != "sendChatAction":
                raise AssertionError("handle_message must not call %s here" % method)
            return None

        with mock.patch.object(fleet, "identity", lambda token: dict(LEAD)), \
                mock.patch.object(fleet, "send_reply", fake_send_reply), \
                mock.patch.object(fleet, "api_call", no_network), \
                mock.patch.object(fleet, "think", lambda prompt: "رد الدماغ"), \
                mock.patch.dict(fleet.RENDER_JOBS, {}, clear=True):
            fleet.handle_message("1:test", group_update(text))
        sent["calls"] = calls
        return sent

    def test_status_question_is_answered_from_the_render_state(self):
        for text in ("فين الفيديوهات", "اخرتوا", "اتأخرتوا", "مفيش فيديوهات", "فين الفيديو"):
            with self.subTest(text=text):
                sent = self.run_message(text)
                self.assertEqual(sent.get("kind"), "replied-video-status")
                self.assertEqual(sent.get("reply"), fleet.VIDEO_NO_RENDER_REPLY)

    def test_direct_request_is_answered_with_the_limit_reply(self):
        sent = self.run_message("اعمل فيديو 5 ثواني")
        self.assertEqual(sent.get("kind"), "replied-video-limit")
        self.assertEqual(sent.get("reply"), fleet.VIDEO_LIMIT_REPLY)

    def test_prompt_request_reaches_the_brain(self):
        sent = self.run_message("اكتبلي برومبت فيديو 10 ثواني عن القمر")
        self.assertEqual(sent.get("kind"), "replied")
        self.assertEqual(sent.get("reply"), "رد الدماغ")

    def test_unrelated_message_reaches_the_brain(self):
        sent = self.run_message("الجو حر النهاردة")
        self.assertEqual(sent.get("kind"), "replied")
        self.assertEqual(sent.get("reply"), "رد الدماغ")


if __name__ == "__main__":
    unittest.main()
