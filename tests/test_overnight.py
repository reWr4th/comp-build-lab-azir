"""Keeping a long (overnight) run alive: a bad game, or an unexpected error in the crawler or
the player checker, must be noted and skipped, never stop the crawl."""
import io
import json
import random
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
from collections import Counter
from email.message import Message
from pathlib import Path
from unittest import mock

from cbl import db as dbm
from cbl.config import Paths, Settings
from cbl.crawler import FocusCrawler, Screener, keep_awake, key_age_note, mark_key_working
from cbl.riot import RiotClient
from cbl.synth import Focus, build_pools, make_game
from tests.helpers import fake_ddragon
from tests.test_focus import NOW_MS, FakeRiot


class Resp(io.BytesIO):
    headers: dict = {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class OvernightTest(unittest.TestCase):
    def crawler(self):
        dd = fake_ddragon()
        rng = random.Random(5)
        pools = build_pools(dd, rng)
        focus = pools.champs["MIDDLE"][0]
        games = [make_game(rng, dd, pools, gid, focus=Focus(focus, "MIDDLE", rate=0.5),
                           created_ms=NOW_MS - 7200_000) for gid in range(1, 61)]
        fake = FakeRiot(games, focus)
        paths = Paths(Path(tempfile.mkdtemp(prefix="cbl-night-"))).ensure()
        con = dbm.connect(paths.db)
        settings = Settings(focus_champ=focus, ladder_pages=2, crawl_days=28, recrawl_hours=48)
        logs = []
        c = FocusCrawler(fake, con, settings, log=logs.append, screener_client=fake,
                         db_path=paths.db, idle_wait=0.05)
        c.error_wait = 0.01
        return c, con, logs

    def test_a_bad_game_is_skipped_not_fatal(self):
        c, con, logs = self.crawler()

        def broken(match_id, tier, source=None):
            raise ValueError("odd data in this game")
        c._process = broken
        c.process_one("EUW1_9", "EMERALD", None)
        reason = con.execute("SELECT reason FROM skipped WHERE match_id = 'EUW1_9'").fetchone()[0]
        self.assertTrue(reason.startswith("error ValueError"), reason)
        self.assertIn("ValueError: odd data in this game", c.error_log.read_text(encoding="utf-8"))
        self.assertTrue(any("unexpected error" in m and "carrying on" in m for m in logs))

    def test_run_survives_errors_in_the_crawler_and_the_checker(self):
        c, con, logs = self.crawler()
        real_step_focus, real_check = FocusCrawler.step_focus, Screener.step
        fails = {"crawler": 2, "checker": 2}

        def step_focus(self):
            if fails["crawler"]:
                fails["crawler"] -= 1
                raise RuntimeError("boom in the crawler")
            return real_step_focus(self)

        def check(self):
            if fails["checker"]:
                fails["checker"] -= 1
                raise RuntimeError("boom in the player checker")
            return real_check(self)

        with mock.patch.object(FocusCrawler, "step_focus", step_focus), mock.patch.object(Screener, "step", check):
            c.run()
        self.assertIsNone(c.state["error"])
        self.assertEqual(fails, {"crawler": 0, "checker": 0})
        self.assertGreater(con.execute("SELECT COUNT(*) FROM matches").fetchone()[0], 5)
        text = c.error_log.read_text(encoding="utf-8")
        self.assertEqual(text.count("RuntimeError: boom in the crawler"), 2)
        self.assertEqual(text.count("RuntimeError: boom in the player checker"), 2)
        self.assertTrue(any(m.startswith("Done:") for m in logs))

    def test_full_crawl_through_a_bad_connection(self):
        """The real Riot client, crawler and player checker against a server that cuts off
        4% of the answers, drops 3% of the connections, sends 2% server errors and 1%
        garbage: the crawl must finish without stopping."""
        c, con, logs = self.crawler()
        fake, chaos = c.client, random.Random(11)
        lock = threading.Lock()
        stats = Counter()

        def route(url):
            parts = urllib.parse.urlsplit(url)
            path, q = parts.path, dict(urllib.parse.parse_qsl(parts.query))
            seg = path.strip("/").split("/")
            if path.startswith("/lol/league/v4/entries/by-puuid/"):
                return fake.league_by_puuid(seg[-1])
            if path.startswith("/lol/league/v4/entries/"):
                return fake.league_entries(seg[-2], seg[-1], int(q["page"]), seg[-3])
            if "leagues/by-queue" in path:
                return fake.apex_league({"masterleagues": "MASTER", "grandmasterleagues": "GRANDMASTER",
                                         "challengerleagues": "CHALLENGER"}[seg[3]], seg[-1])
            if "/champion-masteries/" in path:
                return fake.top_masteries(seg[-2], int(q.get("count", 5)))
            if path.endswith("/ids"):
                return fake.match_ids(seg[-2], start_time=int(q["startTime"]) if "startTime" in q else None,
                                      count=int(q["count"]), end_time=int(q["endTime"]) if "endTime" in q else None,
                                      start=int(q.get("start", 0)))
            if path.endswith("/timeline"):
                return fake.timeline(seg[-2])
            return fake.match(seg[-1])

        def opener(req, timeout=None):
            with lock:
                r = chaos.random()
            if r < 0.03:
                stats["dropped"] += 1
                raise urllib.error.URLError("connection dropped")
            if r < 0.05:
                stats["server error"] += 1
                raise urllib.error.HTTPError(req.full_url, 503, "busy", Message(), io.BytesIO(b"{}"))
            body = json.dumps(route(req.full_url)).encode()
            if r < 0.09:
                stats["cut off"] += 1
                body = body[: len(body) // 2]
            elif r < 0.10:
                stats["garbage"] += 1
                body = b"\xff\xfe<html>gateway</html>"
            return Resp(body)

        clients = [RiotClient("RGAPI-test", opener=opener, sleep=lambda s: None, log=logs.append) for _ in range(2)]
        for client in clients:
            for host in ("euw1", "europe"):
                client._app_limiter(host).set_limits([(10 ** 6, 1.0)])
        c.client, c.screener_client = clients
        c.run()
        self.assertIsNone(c.state["error"])
        self.assertTrue(all(stats[k] > 0 for k in ("dropped", "server error", "cut off", "garbage")), stats)
        self.assertGreater(con.execute("SELECT COUNT(*) FROM matches").fetchone()[0], 5)
        self.assertTrue(any(m.startswith("Done:") for m in logs))

    def test_odd_mastery_answer_does_not_stop_the_checker(self):
        c, con, _ = self.crawler()
        sc = Screener(c.client, con, c.settings, c.focus, log=lambda m: None)
        con.execute("INSERT INTO players(puuid, tier) VALUES ('odd', 'EMERALD')")
        with mock.patch.object(c.client, "top_masteries", lambda puuid, count=5: [{"championId": None}, "?"]):
            sc.check_top("odd")
        self.assertEqual(con.execute("SELECT screened FROM players WHERE puuid = 'odd'").fetchone()[0], 1)

    def test_key_age_note(self):
        con = dbm.connect(Paths(Path(tempfile.mkdtemp())).ensure().db)
        clock = [1_790_000_000]
        with mock.patch.object(dbm, "now", lambda: clock[0]):
            self.assertIsNone(key_age_note(con, "RGAPI-first"))    # first use: remembered
            clock[0] += 10 * 3600
            self.assertIsNone(key_age_note(con, "RGAPI-first"))    # even a dev key has 14 h left
            clock[0] += 6 * 3600
            note = key_age_note(con, "RGAPI-first")                # 16 h: maybe 8 h left
            self.assertIn("within ~8 h", note)
            self.assertIn("If it is the development key", note)
            self.assertIn("personal key from an approved app doesn't expire", note)
            clock[0] += 9 * 3600
            self.assertIsNone(key_age_note(con, "RGAPI-first"))    # 25 h: Riot says if it expired
            self.assertIsNone(key_age_note(con, "RGAPI-second"))   # a new key starts over
        stored = str(con.execute("SELECT value FROM meta").fetchall())
        self.assertNotIn("RGAPI", stored)                          # only a fingerprint is kept

    def test_a_key_that_outlives_a_day_is_not_a_development_key(self):
        con = dbm.connect(Paths(Path(tempfile.mkdtemp())).ensure().db)
        clock = [1_790_000_000]
        with mock.patch.object(dbm, "now", lambda: clock[0]):
            key_age_note(con, "RGAPI-personal")
            clock[0] += 26 * 3600
            mark_key_working(con)                                   # still answering after 26 h
            clock[0] += 14 * 24 * 3600 + 16 * 3600                  # two weeks later, 16 h into a day
            self.assertIsNone(key_age_note(con, "RGAPI-personal"))

    def test_keep_awake_is_harmless_anywhere(self):
        with mock.patch.object(sys, "platform", "linux"):
            self.assertFalse(keep_awake(True))
        with mock.patch.object(sys, "platform", "win32"):     # no Windows API here: no crash
            self.assertFalse(keep_awake(True))
            self.assertFalse(keep_awake(False))
        calls = []

        class Kernel32:
            def SetThreadExecutionState(self, flags):
                calls.append(flags)
                return 0                                       # "previous state" 0 is still success
        fake_ctypes = mock.MagicMock()
        fake_ctypes.windll.kernel32 = Kernel32()
        with mock.patch.object(sys, "platform", "win32"), mock.patch.dict(sys.modules, {"ctypes": fake_ctypes}):
            self.assertTrue(keep_awake(True))
            self.assertTrue(keep_awake(False))
        self.assertEqual(calls, [0x80000001, 0x80000000])


if __name__ == "__main__":
    unittest.main()
