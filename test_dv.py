"""Приёмочные тесты по ТЗ. Запуск: python3 test_dv.py (сеть не нужна)."""
import os
import tempfile
import unittest
from datetime import datetime

import dv_monitor as m

CLOSED = "<p>Diversity Visa. Entries are not being accepted at this time.</p>"
OPEN = "<p>Diversity Visa DV-2027</p><input name='begin'>"
T = datetime(2026, 12, 22, 12, 0, tzinfo=m.MSK).timestamp()


class Acceptance(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.file = os.path.join(self.dir.name, "s.json")
        self.page = CLOSED
        self.links = '<a href="/a">Diversity Visa note</a>'
        m.CFG["court_feed"] = ""
        m.fetch = self.fake
        self.bot = m.Bot(self.file, ["1"])
        self.bot.s["daily"] = "2026-12-22"

    def tearDown(self):
        self.dir.cleanup()

    def fake(self, url, timeout=25):
        if url == m.CFG["entry_url"]:
            if self.page is None:
                raise OSError("down")
            return self.page
        return self.links

    def run_at(self, t):
        before = len(self.bot.s["outbox"])
        self.bot.tick(t)
        return [x["text"] for x in self.bot.s["outbox"][before:]]

    def sent(self):
        self.bot.send_one = lambda *a, **k: True
        self.bot.flush()

    def test_open_alarm_within_5_minutes_and_repeat(self):
        self.run_at(T)
        self.page = OPEN
        self.assertTrue(any("ОТКРЫТА" in x for x in self.run_at(T + 300)))
        self.sent()
        self.assertFalse(any("ОТКРЫТА" in x for x in self.run_at(T + 3600)))
        self.sent()
        self.assertTrue(any("ОТКРЫТА" in x for x in self.run_at(T + 300 + 10800)))
        self.sent()
        self.bot.command("1", "submitted")
        self.assertFalse(any("ОТКРЫТА" in x for x in self.run_at(T + 40000)))

    def test_captcha_and_errors_are_not_opening(self):
        self.run_at(T)
        for i, page in enumerate(["<p>Verify you are human</p>", None, "<p>Diversity site maintenance</p>"]):
            self.page = page
            self.assertFalse(any("ОТКРЫТА" in x for x in self.run_at(T + 300 * (i + 1))))
        self.assertTrue(any("пора править" in x for x in self.run_at(T + 2400)))

    def test_change_reported_once(self):
        self.run_at(T)
        self.page = CLOSED + "<p>Passport required</p>"
        out = sum((self.run_at(T + 300 * i) for i in range(1, 6)), [])
        self.assertEqual(sum("изменилась" in x for x in out), 1)

    def test_restart_does_not_repeat(self):
        self.run_at(T)
        self.page = OPEN
        self.links += '<a href="/b">DV-2027 dates</a>'
        self.run_at(T + 900)
        self.run_at(T + 1200)  # второе чтение подтверждает изменение страницы
        self.sent()
        self.bot = m.Bot(self.file, ["1"])
        self.assertEqual(self.run_at(T + 1800), [])

    def test_news_once_for_two_pages(self):
        self.run_at(T)
        self.links += '<a href="/b">DV-2027 dates</a>'
        self.assertEqual(sum("Госдеп" in x for x in self.run_at(T + 900)), 1)

    def test_deadline_reminders(self):
        self.bot.command("1", "/deadline 2026-12-29")
        out = sum((self.run_at(T + 86400 * i) for i in range(0, 8)), [])
        self.assertEqual(sum("До закрытия" in x for x in out), 3)

    def test_email_when_telegram_down(self):
        self.page = OPEN
        self.bot.tick(T)
        mails = []
        self.bot.send_one = lambda *a, **k: False
        self.bot.mail = lambda text: mails.append(text) or True
        self.bot.flush()
        self.bot.flush()
        self.assertEqual(len(mails), 1)

    def test_court_atom_and_digest(self):
        feed = '<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>1</id><title>Order</title><link href="https://x/1"/></entry></feed>'
        self.assertEqual(m.feed_items(feed), [("1", "Order", "https://x/1")])
        self.run_at(T)
        self.assertIn("без изменений", self.bot.digest(T))

    def test_once_mode_keeps_state_between_runs(self):
        updates = [{"update_id": 7, "message": {"chat": {"id": 1}, "text": "/submitted"}}]
        offsets = []

        def tg(method, **p):
            if method == "getUpdates":
                offsets.append(p["offset"])
                return [u for u in updates if u["update_id"] >= p["offset"]]
            return {}

        saved = dict(m.CFG)
        try:
            for _ in range(2):
                bot = m.Bot(self.file, ["1"])
                bot.tg = tg
                bot.s["daily"] = datetime.now(m.MSK).date().isoformat()
                self.assertTrue(bot.once())
        finally:
            m.CFG.update(saved)
        self.assertEqual(offsets, [0, 8])
        self.assertIn("1", m.Bot(self.file, ["1"]).s["submitted"])


if __name__ == "__main__":
    unittest.main()
