"""Removing games of old patches: what goes, what stays remembered, and the file shrinking."""
import contextlib
import io
import os
import random
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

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
    """Games of 4 patches; in each, most have the focus champion in mid, some have it in top,
    some don't have it. Returns {patch: {"mid"/"other"/"none": [match ids]}}."""
    rng = random.Random(4)
    ids = {}
    for i, (patch, days) in enumerate(PATCHES.items()):
        for k in range(PER_PATCH):
            gid = 1000 * (i + 1) + k
            where = "TOP" if k % 6 == 0 else "MIDDLE"
            rate = 0.0 if k % 6 == 1 else 1.0
            m, t = make_game(rng, dd, pools, gid, focus=Focus(focus, where, rate=rate),
                             version=f"{patch}.1.1", created_ms=(NOW - days * DAY + k * 60) * 1000)
            try:
                dbm.store_match(con, parse(m, t), "EMERALD", PARSER_VERSION)
            except SkipMatch:
                continue
            roles = {p["teamPosition"] for p in m["info"]["participants"] if p["championId"] == focus}
            kind = "mid" if "MIDDLE" in roles else "other" if roles else "none"
            ids.setdefault(patch, {"mid": [], "other": [], "none": []})[kind].append(m["metadata"]["matchId"])
    con.commit()
    return ids


def every(ids, patch=None, kinds=("mid", "other", "none")):
    return [m for p, by in ids.items() if patch in (None, p) for k in kinds for m in by[k]]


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
        self.con.executemany("INSERT INTO derived VALUES (?, 1)", [(m,) for m in every(self.ids)])
        self.con.execute("INSERT INTO skipped VALUES ('EUW1_999', 'no focus champion')")
        self.con.commit()
        before = self.pool_numbers()
        old = storage.old_patches(self.con, 3)
        self.assertEqual(old, ["99.1"])
        removed = storage.remove_patches(self.con, old, self.focus)
        gone = every(self.ids, "99.1")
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
        any_role = dict(focus_champ=self.focus, focus_role="")
        self.assertEqual(storage.auto_prune(self.con, Settings(keep_patches=0, **any_role), print), 0)
        logs = []
        n = storage.auto_prune(self.con, Settings(keep_patches=2, **any_role), logs.append)
        self.assertEqual(n, len(every(self.ids, "99.1")) + len(every(self.ids, "99.2")))
        self.assertIn("patch 99.1, 99.2", logs[0])
        self.assertEqual(storage.old_patches(self.con, 2), [])

    def test_games_without_azir_in_mid_go(self):
        since = NOW - 45 * DAY
        before = (pool.analyzed_games(self.con, self.focus, since, platform="euw1", role="MIDDLE"),
                  pool.games_by_server(self.con, self.focus, since, role="MIDDLE"))
        logs = []
        n = storage.auto_prune(self.con, Settings(keep_patches=0, focus_champ=self.focus), logs.append)
        other, none = every(self.ids, kinds=("other",)), every(self.ids, kinds=("none",))
        self.assertTrue(other and none)
        self.assertEqual(n, len(other) + len(none))
        self.assertEqual(logs[0], f"Removed {n} games without champion {self.focus} in mid ({len(other)} with"
                                  f" champion {self.focus} in another role, {len(none)} without champion"
                                  f" {self.focus}) (FOCUS_ROLE in .env).")
        left = {m for (m,) in self.con.execute("SELECT match_id FROM matches")}
        self.assertEqual(left, set(every(self.ids, kinds=("mid",))))
        # recorded as checked games, not as games with the champion in mid
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM pruned WHERE focus = 0").fetchone()[0], n)
        after = (pool.analyzed_games(self.con, self.focus, since, platform="euw1", role="MIDDLE"),
                 pool.games_by_server(self.con, self.focus, since, role="MIDDLE"))
        self.assertEqual(after, before)
        # nothing left to do the second time
        self.assertEqual(storage.remove_other_roles(self.con, self.focus, "MIDDLE"), (0, 0))

    def test_the_crawler_skips_other_roles_before_the_timeline(self):
        rng = random.Random(5)
        top = [make_game(rng, self.dd, self.pools, gid, focus=Focus(self.focus, "TOP", rate=1.0),
                         version="99.4.1.1", created_ms=(NOW - 3600) * 1000) for gid in range(8000, 8004)]
        fake = FakeRiot(top, self.focus)
        c = FocusCrawler(fake, self.con, Settings(focus_champ=self.focus), log=lambda m: None,
                         db_path=self.paths.db)
        for m, _ in top:
            mid = m["metadata"]["matchId"]
            c.process_one(mid, "EMERALD", None)
            self.assertEqual(self.con.execute("SELECT reason FROM skipped WHERE match_id = ?", (mid,)).fetchone()[0],
                             pool.OTHER_ROLE)
        self.assertEqual(fake.calls["match"], 4)
        self.assertEqual(fake.calls["timeline"], 0)      # 1 request each instead of 2
        self.assertEqual((c.hits, c.matches_checked, c.stored), (0, 4, 0))
        # with FOCUS_ROLE=all they would count
        c2 = FocusCrawler(FakeRiot(top, self.focus), self.con, Settings(focus_champ=self.focus, focus_role=""),
                          log=lambda m: None, db_path=self.paths.db)
        c2.process_one("EUW1_8000", "EMERALD", None)
        self.assertEqual(c2.stored, 1)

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
        self.assertTrue(any(f"Removed {len(every(self.ids, kinds=('other', 'none')))} games without" in m
                            for m in logs), logs[:5])
        mids_991 = len(self.ids["99.1"]["mid"])
        self.assertTrue(any(f"Removed {mids_991} games of patch 99.1" in m for m in logs), logs[:5])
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
        env = {k: os.environ.pop(k, None) for k in ("FOCUS_CHAMPION", "FOCUS_ROLE", "KEEP_PATCHES", "STATS_PATCHES")}
        os.environ["FOCUS_CHAMPION"] = str(self.focus)
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out), mock.patch("cbl.ddragon.latest_version", lambda: "99.4.1"):
                from cbl.__main__ import main
                main(["prune"])                      # crawler "running": no shrinking
                storage.mark_stopped(dbm.connect(self.paths.db))
                main(["prune", "--keep", "2"])
                main(["status"])
        finally:
            config.DATA_DIR = old
            for k, v in env.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v
            self.con = dbm.connect(self.paths.db)
        text = out.getvalue()
        other, none = every(self.ids, kinds=("other",)), every(self.ids, kinds=("none",))
        self.assertIn(f"Removed {len(other) + len(none)} games without champion {self.focus} in mid", text)
        self.assertIn(f"Removed {len(self.ids['99.1']['mid'])} games of patch 99.1 (kept: 99.2, 99.3, 99.4).", text)
        self.assertIn("The crawler is running, so the file can't be made smaller now", text)
        self.assertIn(f"Every game has champion {self.focus} in mid: nothing to remove for FOCUS_ROLE.", text)
        self.assertIn(f"Removed {len(self.ids['99.2']['mid'])} games of patch 99.2 (kept: 99.3, 99.4).", text)
        self.assertIn("Database: ", text)
        self.assertIn("Storage: ", text)
        self.assertIn("games removed (old patches, or without the champion in its role", text)


class BigDatabaseTest(unittest.TestCase):
    """The role checks must stay fast with thousands of Azir mid games: a per-game subquery
    that SQLite answers from the (champ, role) index reads every Azir mid row again for each
    game, which took hours on a real database."""

    def test_role_checks_are_fast(self):
        con = dbm.connect(Path(tempfile.mkdtemp(prefix="cbl-big-")) / "cbl.db")
        rng = random.Random(1)
        roles = ["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"]
        matches, parts = [], []
        for g in range(8000):
            mid = f"EUW1_{1_000_000 + g}"
            matches.append((mid, "99.4", NOW - 3600 - g, 1800, 100, "EMERALD", b"", b"", b"", 1))
            azir = "MIDDLE" if g % 6 else "TOP"
            for pid in range(1, 11):
                role = roles[(pid - 1) % 5]
                champ = 268 if pid <= 5 and role == azir else rng.randint(300, 900)
                parts.append((mid, pid, 100 if pid <= 5 else 200, champ, role, 1, "", 0, 0, "", "", 0, 0, 0, 0))
        con.executemany("INSERT INTO matches(match_id, patch, created, duration, winner, tier, frames, pgold, pur,"
                        " parser) VALUES (?,?,?,?,?,?,?,?,?,?)", matches)
        con.executemany("INSERT INTO participants VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", parts)
        con.commit()
        has, args = pool.has_focus("m", 268, "MIDDLE")
        plan = " ".join(r[-1] for r in con.execute(f"EXPLAIN QUERY PLAN SELECT 1 FROM matches m WHERE {has}", args))
        self.assertNotIn("CORRELATED", plan)
        t = time.time()
        self.assertEqual(pool.stored_games(con, 268, 0, role="MIDDLE"), 8000 - 1334)
        self.assertEqual(pool.games_by_server(con, 268, 0, role="MIDDLE"), {"euw1": 8000 - 1334})
        self.assertEqual(storage.remove_other_roles(con, 268, "MIDDLE"), (1334, 1334))
        self.assertLess(time.time() - t, 5.0)
        con.close()


if __name__ == "__main__":
    unittest.main()
