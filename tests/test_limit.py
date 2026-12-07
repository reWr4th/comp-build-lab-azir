"""MAX_GAMES: the crawler stops at exactly that many games, even with several regions, and
`prune` makes room once a new patch is out."""
import contextlib
import io
import os
import random
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from cbl import config
from cbl import crawler as crawler_module
from cbl import db as dbm
from cbl import pool, storage
from cbl.config import Paths, Settings
from cbl.crawler import FocusCrawler, GameLimit, run_world
from cbl.parse import PARSER_VERSION, SkipMatch, parse
from cbl.synth import Focus, build_pools, make_game
from tests.helpers import fake_ddragon
from tests.test_focus import FakeRiot
from tests.test_world import WorldCrawlTest

NOW = int(time.time())


class GameLimitTest(unittest.TestCase):
    def test_slots(self):
        lim = GameLimit(10, 8)
        self.assertTrue(lim.take() and lim.take())
        self.assertFalse(lim.room())
        self.assertFalse(lim.take())          # both slots are being downloaded
        lim.release(stored=False)             # that game wasn't stored: its slot is free again
        self.assertTrue(lim.take())
        lim.release(stored=True)
        lim.release(stored=True)
        self.assertTrue(lim.full())
        self.assertEqual(lim.progress(), "10 of 10 in total (100.0%)")
        self.assertEqual(GameLimit(65536, 40000).progress(), "40,000 of 65,536 in total (61.0%)")
        self.assertEqual(GameLimit(0, 5).progress(), "5 total")
        self.assertFalse(GameLimit(0, 10 ** 9).full())

    def test_many_threads_never_pass_it(self):
        lim = GameLimit(500, 0)
        rng = random.Random(1)
        flips = [rng.random() < 0.4 for _ in range(40000)]

        def work(chunk):
            for keep in chunk:
                if lim.take():
                    time.sleep(0)
                    lim.release(stored=keep)

        threads = [threading.Thread(target=work, args=(flips[i::8],)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((lim.stored, lim.reserved), (500, 0))


class CrawlLimitTest(unittest.TestCase):
    def setUp(self):
        dd = fake_ddragon()
        rng = random.Random(5)
        pools = build_pools(dd, rng)
        self.focus = pools.champs["MIDDLE"][0]
        self.games = [make_game(rng, dd, pools, gid, focus=Focus(self.focus, "MIDDLE", rate=0.5),
                                created_ms=(NOW - 7200) * 1000) for gid in range(1, 61)]
        self.paths = Paths(Path(tempfile.mkdtemp(prefix="cbl-limit-"))).ensure()
        self.con = dbm.connect(self.paths.db)
        # 3 games already in the database
        for m, t in self.games[:12]:
            if any(p["championId"] == self.focus for p in m["info"]["participants"]):
                try:
                    dbm.store_match(self.con, parse(m, t), "EMERALD", PARSER_VERSION)
                except SkipMatch:
                    pass
            if pool.focus_games(self.con, self.focus, "MIDDLE") == 3:
                break
        self.con.commit()
        self.assertEqual(pool.focus_games(self.con, self.focus, "MIDDLE"), 3)

    def tearDown(self):
        self.con.close()

    def run_crawler(self, max_games):
        fake = FakeRiot(self.games, self.focus)
        logs = []
        settings = Settings(focus_champ=self.focus, ladder_pages=2, max_games=max_games)
        FocusCrawler(fake, self.con, settings, log=logs.append, screener_client=fake,
                     db_path=self.paths.db, idle_wait=0.05).run()
        return fake, logs

    def test_stops_at_the_limit_and_stays_stopped(self):
        fake, logs = self.run_crawler(max_games=10)
        self.assertEqual(pool.focus_games(self.con, self.focus, "MIDDLE"), 10)
        self.assertTrue(any(m.startswith("Reached the limit of 10 games with champion") for m in logs), logs[-5:])
        self.assertTrue(logs[-1].startswith("Done: 10 games"), logs[-1])
        self.assertEqual(fake.calls["timeline"], 7)            # no game downloaded past the limit
        # the next run doesn't download anything
        fake, logs = self.run_crawler(max_games=10)
        self.assertEqual(sum(fake.calls.values()), 0)
        self.assertTrue(logs[1].startswith("Reached the limit of 10 games"), logs[:3])
        # a higher limit (or room made by prune) lets it continue
        self.run_crawler(max_games=12)
        self.assertEqual(pool.focus_games(self.con, self.focus, "MIDDLE"), 12)

    def test_no_limit(self):
        self.run_crawler(max_games=0)
        self.assertGreater(pool.focus_games(self.con, self.focus, "MIDDLE"), 12)


class RegionsLimitTest(WorldCrawlTest):
    """Two regions downloading at once still stop exactly at the limit."""

    def test_every_request_goes_to_its_own_host(self):      # (run in test_world)
        pass

    def test_a_server_that_refuses_is_left_out(self):
        pass

    def test_a_refused_key_stops_the_crawler(self):
        pass

    def test_regions_stop_together_at_the_limit(self):
        self.settings.max_games = 17
        crawlers = self._crawlers()
        with mock.patch.object(crawler_module, "TOTAL_LINE_S", 0.0):
            run_world(crawlers, log=self.messages.append)
        stored = [m for (m,) in self.con.execute("SELECT match_id FROM matches")]
        self.assertEqual(len(stored), 17)
        self.assertIs(crawlers[0].limit, crawlers[1].limit)      # one limit shared by both regions
        lines = [m for m in self.messages if "All servers: stored" in m]
        self.assertTrue(lines, self.messages[-10:])
        self.assertRegex(lines[-1], r"All servers: stored \d+ new, \d+ of 17 in total \(\d+\.\d%\) \| last 10 min")
        self.assertTrue(any(m.startswith("Reached the limit of 17 games") for m in self.messages))


class PruneMakesRoomTest(unittest.TestCase):
    def setUp(self):
        self.dd = fake_ddragon()
        self.pools = build_pools(self.dd, random.Random(2))
        self.focus = self.pools.champs["MIDDLE"][0]
        self.paths = Paths(Path(tempfile.mkdtemp(prefix="cbl-room-"))).ensure()
        con = dbm.connect(self.paths.db)
        rng = random.Random(3)
        for i, patch in enumerate(("99.2", "99.3", "99.4")):
            for k in range(10):
                m, t = make_game(rng, self.dd, self.pools, 100 * (i + 1) + k, focus=Focus(self.focus, "MIDDLE", 1.0),
                                 version=f"{patch}.1.1", created_ms=(NOW - (30 - 10 * i) * 86400 + k) * 1000)
                dbm.store_match(con, parse(m, t), "EMERALD", PARSER_VERSION)
        con.commit()
        con.close()

    def run_cli(self, *argv, live=None):
        old = config.DATA_DIR
        config.DATA_DIR = self.paths.base
        env = {k: os.environ.pop(k, None) for k in ("FOCUS_CHAMPION", "FOCUS_ROLE", "KEEP_PATCHES", "MAX_GAMES")}
        os.environ.update({"FOCUS_CHAMPION": str(self.focus), "MAX_GAMES": "30"})

        def latest():
            if live is None:
                raise OSError("offline")
            return live

        out = io.StringIO()
        try:
            with mock.patch("cbl.ddragon.latest_version", latest), contextlib.redirect_stdout(out):
                from cbl.__main__ import main
                main(list(argv))
        finally:
            config.DATA_DIR = old
            for k, v in env.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v
        return out.getvalue()

    def test_full_database_and_a_new_patch(self):
        text = self.run_cli("status")
        self.assertIn(f"champion {self.focus} in mid: 30 games of 30 (100.0%), the limit (MAX_GAMES) - full", text)
        # no new patch yet: nothing to remove
        text = self.run_cli("prune", live="99.4.1")
        self.assertIn("No old patches to remove: the database has 3 (99.2, 99.3, 99.4), and the 3 newest are"
                      " kept; the newest patch is 99.4.", text)
        text = self.run_cli("prune")
        self.assertIn("(couldn't check for a new patch)", text)
        # patch 99.5 is out (no games of it yet): the oldest goes, and there's room again
        text = self.run_cli("prune", live="99.5.1")
        self.assertIn("Removed 10 games of patch 99.2 (kept: 99.3, 99.4, 99.5 (out now, no games yet)).", text)
        self.assertIn(f"champion {self.focus} in mid: 20 games of 30 (66.7%), the limit (MAX_GAMES)", text)
        con = dbm.connect(self.paths.db)
        self.assertEqual(storage.patches(con), ["99.3", "99.4"])
        con.close()


if __name__ == "__main__":
    unittest.main()
