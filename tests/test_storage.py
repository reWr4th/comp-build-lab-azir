"""Removing games of old patches: what goes, what stays remembered, and the file shrinking."""
import contextlib
import io
import random
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from cbl import config
from cbl import db as dbm
from cbl import pool, storage
from cbl.config import Paths, Settings
from cbl.crawler import FocusCrawler
from cbl.parse import PARSER_VERSION, SkipMatch, parse
from cbl.synth import Focus, build_pools, make_game
from tests.helpers import fake_ddragon
from tests.test_focus import FakeRiot

DAY = 86400
NOW = int(time.time())
# patch -> days ago its games were played
PATCHES = {"99.1": 40, "99.2": 26, "99.3": 12, "99.4": 2}
PER_PATCH = 30


def fill(con, dd, pools, focus):
    rng = random.Random(4)
    ids = {}
    for i, (patch, days) in enumerate(PATCHES.items()):
        for k in range(PER_PATCH):
            gid = 1000 * (i + 1) + k
            m, t = make_game(rng, dd, pools, gid, focus=Focus(focus, "MIDDLE", rate=0.6),
                             version=f"{patch}.1.1", created_ms=(NOW - days * DAY + k * 60) * 1000)
            try:
                dbm.store_match(con, parse(m, t), "EMERALD", PARSER_VERSION)
                ids.setdefault(patch, []).append(m["metadata"]["matchId"])
            except SkipMatch:
                pass
    con.commit()
    return ids


class StorageTest(unittest.TestCase):
    def setUp(self):
        self.dd = fake_ddragon()
        self.pools = build_pools(self.dd, random.Random(2))
        self.focus = self.pools.champs["MIDDLE"][0]
        self.paths = Paths(Path(tempfile.mkdtemp(prefix="cbl-store-"))).ensure()
        self.con = dbm.connect(self.paths.db)
        self.ids = fill(self.con, self.dd, self.pools, self.focus)

    def tearDown(self):
        self.con.close()

    def pool_numbers(self):
        since = NOW - 45 * DAY        # covers every game, the removed ones too
        return (pool.analyzed_games(self.con, self.focus, since, platform="euw1"),
                pool.stored_games(self.con, self.focus, since, by_tier=True),
                pool.games_by_server(self.con, self.focus, since))

    def test_old_patches_go_but_are_remembered(self):
        self.con.execute("CREATE TABLE derived (match_id TEXT, pid INTEGER)")
        self.con.executemany("INSERT INTO derived VALUES (?, 1)", [(m,) for ms in self.ids.values() for m in ms])
        self.con.execute("INSERT INTO skipped VALUES ('EUW1_999', 'no focus champion')")
        self.con.commit()
        before = self.pool_numbers()
        old = storage.old_patches(self.con, 3)
        self.assertEqual(old, ["99.1"])
        removed = storage.remove_patches(self.con, old, self.focus)
        gone = self.ids["99.1"]
        self.assertEqual(removed, len(gone))
        self.assertEqual(storage.patches(self.con), ["99.2", "99.3", "99.4"])
        q = ",".join("?" * len(gone))
        for table in ("matches", "participants", "derived"):
            self.assertEqual(self.con.execute(f"SELECT COUNT(*) FROM {table} WHERE match_id IN ({q})", gone)
                             .fetchone()[0], 0, table)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM pruned").fetchone()[0], len(gone))
        # the pool status counts them as before (analyzed, with the champion, by rank, by server)
        self.assertEqual(self.pool_numbers(), before)
        # and the crawler never queues them again
        settings = Settings(focus_champ=self.focus)
        c = FocusCrawler(FakeRiot([], self.focus), self.con, settings, log=lambda m: None, db_path=self.paths.db)
        self.assertEqual(c._queue([gone[0], "EUW1_77777"], "EMERALD", None), 1)
        self.assertEqual([m for (m,) in self.con.execute("SELECT match_id FROM pending")], ["EUW1_77777"])

    def test_how_many_patches_are_kept(self):
        self.assertEqual(storage.keep_count(Settings(keep_patches=3, stats_patches=2)), 3)
        self.assertEqual(storage.keep_count(Settings(keep_patches=1, stats_patches=2)), 2)   # never below the build
        self.assertEqual(storage.keep_count(Settings(keep_patches=0)), 0)                    # 0 = keep everything
        self.assertEqual(storage.auto_prune(self.con, Settings(keep_patches=0, focus_champ=self.focus), print), 0)
        logs = []
        n = storage.auto_prune(self.con, Settings(keep_patches=2, focus_champ=self.focus), logs.append)
        self.assertEqual(n, len(self.ids["99.1"]) + len(self.ids["99.2"]))
        self.assertIn("patch 99.1, 99.2", logs[0])
        self.assertEqual(storage.old_patches(self.con, 2), [])

    def test_tidy_keeps_what_the_crawler_may_still_meet(self):
        # checked games on two servers; IDs below the newest game older than the window go
        self.con.executemany("INSERT INTO skipped VALUES (?, 'no focus champion')",
                             [("EUW1_500",), ("EUW1_4500",), ("KR_10",), ("KR_99999",)])
        self.con.execute("INSERT INTO pruned VALUES ('KR_50', ?, 'EMERALD', 0)", (NOW - 35 * DAY,))
        self.con.execute("INSERT INTO pruned VALUES ('KR_1', ?, 'EMERALD', 0)", (NOW - 100 * DAY,))
        self.con.commit()
        removed = storage.tidy(self.con, crawl_days=28)
        left = {m for (m,) in self.con.execute("SELECT match_id FROM skipped")}
        # EUW: the newest game older than 30 days is EUW1_10xx (patch 99.1, 40 days ago)
        self.assertEqual(left, {"EUW1_4500", "KR_99999"})
        self.assertEqual(removed, 2)
        self.assertEqual({m for (m,) in self.con.execute("SELECT match_id FROM pruned")}, {"KR_50"})

    def test_the_crawler_removes_old_patches_on_its_own(self):
        rng = random.Random(9)
        games = [make_game(rng, self.dd, self.pools, gid, focus=Focus(self.focus, "MIDDLE", rate=0.5),
                           version="99.4.1.1", created_ms=(NOW - 3600) * 1000) for gid in range(9000, 9030)]
        logs = []
        settings = Settings(focus_champ=self.focus, ladder_pages=2, keep_patches=3)
        c = FocusCrawler(FakeRiot(games, self.focus), self.con, settings, log=logs.append,
                         db_path=self.paths.db, idle_wait=0.05)
        c.run()
        self.assertTrue(any(f"Removed {len(self.ids['99.1'])} games of patch 99.1" in m for m in logs), logs[:5])
        self.assertEqual(storage.patches(self.con), ["99.2", "99.3", "99.4"])
        self.assertFalse(storage.crawler_running(self.con))     # cleared when it stopped

    def test_compact_gives_space_back(self):
        con = sqlite3.connect(str(self.paths.db))
        con.execute("CREATE TABLE filler (x BLOB)")
        con.executemany("INSERT INTO filler VALUES (randomblob(4000))", [()] * 3000)
        con.commit()
        con.execute("DELETE FROM filler")
        con.commit()
        con.close()
        big = sum(storage.file_sizes(self.paths.db))
        self.assertIsNone(storage.compact(self.paths.db))
        db_size, wal = storage.file_sizes(self.paths.db)
        self.assertLess(db_size + wal, big - 10_000_000)
        self.assertEqual(wal, 0)

    def test_prune_and_status_commands(self):
        storage.mark_alive(self.con)
        self.assertTrue(storage.crawler_running(self.con))
        self.con.close()
        old = config.DATA_DIR
        config.DATA_DIR = self.paths.base
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                from cbl.__main__ import main
                main(["prune"])                      # crawler "running": no shrinking
                storage.mark_stopped(dbm.connect(self.paths.db))
                main(["prune", "--keep", "2"])
                main(["status"])
        finally:
            config.DATA_DIR = old
            self.con = dbm.connect(self.paths.db)
        text = out.getvalue()
        self.assertIn(f"Removed {len(self.ids['99.1'])} games of patch 99.1 (kept: 99.2, 99.3, 99.4).", text)
        self.assertIn("The crawler is running, so the file can't be made smaller now", text)
        self.assertIn(f"Removed {len(self.ids['99.2'])} games of patch 99.2 (kept: 99.3, 99.4).", text)
        self.assertIn("Database: ", text)
        self.assertIn("Storage: ", text)
        self.assertIn("games of old patches removed (only their IDs are kept)", text)


if __name__ == "__main__":
    unittest.main()
