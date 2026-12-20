from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from test_manager import NOW, bond, inputs, rating
from test_moex import FakeTransport

from invest_agent.channel_watch import parse_posts, poll_channels
from invest_agent.credit import RatingBand
from invest_agent.http import HttpResponse


def html(channel, text="RISK облигации: оферта и ликвидность", ident=1):
    return (
        f'<div data-post="{channel}/{ident}">'
        f'<div class="tgme_widget_message_text js-message_text">{text}</div>'
        f'<a><time datetime="{NOW.isoformat()}">time</time></a></div>'
    )


def reply(channel, **kwargs):
    return HttpResponse(200, html(channel, **kwargs).encode())


class ChannelTests(unittest.TestCase):
    def bonds(self):
        r = bond("RISK", emitter_id=1, value="10000", yield_percent="20")
        return inputs((r,), (rating("RISK", emitter_id=1, band=RatingBand.STRONG),))[1]

    def test_parser_uses_exact_channel_date_and_text_not_surrounding_markup(self):
        posts = parse_posts(
            html("marythebond", "RISK<br>облигации <b>купон</b>"), "marythebond", NOW
        )
        self.assertEqual(posts[0]["text"], "RISK\nоблигации купон")
        self.assertEqual(posts[0]["posted_at"], NOW.isoformat())
        self.assertEqual(parse_posts(html("other"), "marythebond", NOW), [])

    def test_hourly_throttle_and_duplicate_cross_channel_story(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            t = FakeTransport([reply("marythebond"), reply("corpbonds")])
            initial = poll_channels(self.bonds(), root, now=NOW, transport=t)
            self.assertEqual(len(initial["new_signals"]), 1)
            again = poll_channels(self.bonds(), root, now=NOW + timedelta(minutes=15), transport=t)
            self.assertEqual(again["new_signals"], [])
            self.assertEqual(len(t.calls), 2)
            self.assertEqual(initial["new_signals"][0]["status"], "UNVERIFIED_IDEA")

    def test_edited_post_is_a_new_signal(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            t = FakeTransport(
                [
                    reply("marythebond"),
                    reply("corpbonds"),
                    reply("marythebond", text="RISK: новый дефолт"),
                    reply("corpbonds"),
                ]
            )
            poll_channels(self.bonds(), root, now=NOW, transport=t)
            result = poll_channels(self.bonds(), root, now=NOW + timedelta(hours=1), transport=t)
            self.assertEqual(len(result["new_signals"]), 1)
            self.assertTrue(result["new_signals"][0]["edited"])

    def test_source_failure_keeps_cursor_and_other_channel_works(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            t = FakeTransport([HttpResponse(403, b"blocked"), reply("corpbonds")])
            result = poll_channels(self.bonds(), root, now=NOW, transport=t)
            self.assertEqual(result["checks"][0]["status"], "UNAVAILABLE")
            self.assertEqual(result["checks"][1]["status"], "OK")
            self.assertEqual(len(result["new_signals"]), 2)

    def test_future_post_and_unrelated_advertisement_do_not_alert(self):
        self.assertEqual(
            parse_posts(html("marythebond"), "marythebond", NOW - timedelta(days=1)), []
        )
        with tempfile.TemporaryDirectory() as folder:
            t = FakeTransport(
                [reply("marythebond", text="Приходите в баню"), reply("corpbonds", text="Привет")]
            )
            result = poll_channels(self.bonds(), Path(folder), now=NOW, transport=t)
            self.assertEqual(result["new_signals"], [])
