"""Focus mode (Azir version): the crawler must keep only games with the focus champion,
only download match lists of players who play it, and the build must only make its stats."""
import copy
import random
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path

from cbl import db as dbm
from cbl.build import aggregate, run
from cbl.config import Paths, Settings
from cbl.crawler import FocusCrawler
from cbl.synth import Focus, build_pools, make_game
from tests.helpers import fake_ddragon, fill_db

NOW_MS = int(time.time() * 1000)


class FakeRiot:
    def __init__(self, games, focus):
        self.games = {m["metadata"]["matchId"]: (m, t) for m, t in games}
        self.ids = sorted(self.games)
        self.focus = focus
        self.focus_ids = sorted(mid for mid, (m, _) in self.games.items()
                                if any(p["championId"] == focus for p in m["info"]["participants"]))
        self.calls = Counter()
        self.id_calls = []          # (puuid, pinpoint?, count)
        self.rank_checked = []

    @staticmethod
    def plays_focus(puuid):
        if puuid.startswith("synthetic"):
            return True
        return int(puuid.rsplit("-", 1)[1]) % 2 == 0   # every other ladder player

    def apex_league(self, tier, queue):
        return {"entries": [{"puuid": f"{tier}-x-{i}"} for i in range(2)]}

    def league_entries(self, tier, div, page, queue):
        self.calls["ladder"] += 1
        return [{"puuid": f"{tier}-{div}-{i}"} for i in range(3)] if page == 1 else []

    def summoner_puuid(self, sid):
        return None

    def top_masteries(self, puuid, count=5):
        self.calls["mastery"] += 1
        other = [{"championId": 1, "championPoints": 40000, "lastPlayTime": NOW_MS}]
        if self.plays_focus(puuid):
            return [{"championId": self.focus, "championPoints": 120000, "lastPlayTime": NOW_MS - 3600_000}] + other
        return other

    def league_by_puuid(self, puuid):
        self.rank_checked.append(puuid)
        return [{"queueType": "RANKED_FLEX_SR", "tier": "GOLD"}, {"queueType": "RANKED_SOLO_5x5", "tier": "DIAMOND"}]

    def match_ids(self, puuid, start_time=None, count=20, end_time=None, start=0):
        pin = end_time is not None
        self.id_calls.append((puuid, pin, count))
        r = random.Random(puuid)
        if pin:   # the ranked game around their last game with the champion
            return [r.choice(self.focus_ids)]
        return r.sample(self.ids, 8)

    def match(self, mid):
        self.calls["match"] += 1
        return copy.deepcopy(self.games[mid][0])

    def timeline(self, mid):
        self.calls["timeline"] += 1
        return copy.deepcopy(self.games[mid][1])


class FocusCrawlerTest(unittest.TestCase):
    def test_only_focus_games(self):
        dd = fake_ddragon()
        rng = random.Random(5)
        pools = build_pools(dd, rng)
        focus = pools.champs["MIDDLE"][0]
        games = [make_game(rng, dd, pools, gid, focus=Focus(focus, "MIDDLE", rate=0.5),
                           created_ms=NOW_MS - 7200_000) for gid in range(1, 61)]
        fake = FakeRiot(games, focus)
        paths = Paths(Path(tempfile.mkdtemp(prefix="cbl-focus-"))).ensure()
        con = dbm.connect(paths.db)
        settings = Settings(focus_champ=focus, ladder_pages=2, crawl_days=28, recrawl_hours=48)
        crawler = FocusCrawler(fake, con, settings, log=lambda m: None, screener_client=fake,
                               db_path=paths.db, idle_wait=0.05)
        crawler.run()

        stored = [m for (m,) in con.execute("SELECT match_id FROM matches")]
        self.assertGreater(len(stored), 5)
        for mid in stored:
            champs = {c for (c,) in con.execute("SELECT champ FROM participants WHERE match_id=?", (mid,))}
            self.assertIn(focus, champs)
        # timelines only for matches with the champion
        self.assertEqual(fake.calls["timeline"], len(stored))
        # pinpoints and full histories only for players of the champion, full histories only
        # once confirmed; other players' games only as short "exploration" lists
        self.assertTrue(fake.id_calls)
        self.assertTrue(any(pin for _, pin, _ in fake.id_calls))
        for p, pin, count in fake.id_calls:
            if pin or count == 100:
                self.assertTrue(fake.plays_focus(p), p)
            else:
                self.assertEqual(count, 20)
        expanded = {p for p, pin, count in fake.id_calls if count == 100}
        self.assertTrue(expanded)
        for p in expanded:
            hits = con.execute("SELECT focus_hits FROM players WHERE puuid=?", (p,)).fetchone()[0]
            self.assertGreaterEqual(hits, 1)
        # most requested matches had the champion (pinpoints hit; histories are ~50% here)
        self.assertGreater(crawler.hits / crawler.matches_checked, 0.5)
        # mid laners of downloaded games were checked
        self.assertGreater(con.execute("SELECT COUNT(*) FROM players WHERE mid_seen = 1 AND screened = 1").fetchone()[0], 0)
        # players met in focus games were rank-checked and used
        self.assertTrue(any(p.startswith("synthetic") for p in fake.rank_checked))
        tiers = {t for (t,) in con.execute("SELECT tier FROM players WHERE puuid LIKE 'synthetic%'")}
        self.assertEqual(tiers, {"DIAMOND"})
        con.close()

    def _crawler(self):
        paths = Paths(Path(tempfile.mkdtemp(prefix="cbl-focus2-"))).ensure()
        con = dbm.connect(paths.db)
        c = FocusCrawler(object(), con, Settings(focus_champ=7, crawl_days=28), log=lambda m: None,
                         db_path=paths.db)
        return c, con

    def test_choosing_players(self):
        c, con = self._crawler()
        recent = dbm.now() - 3600
        cols = "puuid, tier, focus_share, focus_last, focus_seen, focus_hits, stage"
        con.executemany(f"INSERT INTO players({cols}) VALUES (?,?,?,?,?,?,?)", [
            ("confirmed", "EMERALD", 0.0, recent, 4, 3, 1),       # ranked hits: expand
            ("low_rate", "EMERALD", 0.5, recent, 10, 1, 2),       # 10% of games: never again
            ("main", "EMERALD", 0.6, recent, 0, 0, 0),            # top-5 main: pinpoint
            ("casual", "EMERALD", 0.0, recent, 0, 0, 0),          # not in top 5: ignored
            ("stale", "EMERALD", 0.9, recent - 60 * 86400, 0, 0, 0),  # not played lately
            ("tried", "EMERALD", 0.9, recent, 1, 0, 1),           # pinpoint missed
        ])
        con.commit()
        self.assertEqual(c.next_expand()[0], "confirmed")
        self.assertEqual(c.next_pinpoint()[0], "main")
        con.execute("UPDATE players SET stage = 2, last_crawled = ? WHERE puuid = 'confirmed'", (dbm.now(),))
        con.execute("UPDATE players SET stage = 1 WHERE puuid = 'main'")
        self.assertIsNone(c.next_expand())
        self.assertIsNone(c.next_pinpoint())
        con.close()

    def test_low_hit_rate_drops_the_queue(self):
        c, con = self._crawler()
        con.execute("INSERT INTO players(puuid, tier, focus_seen, focus_hits) VALUES ('p', 'EMERALD', 7, 1)")
        con.executemany("INSERT INTO pending(match_id, tier, added, source) VALUES (?, 'EMERALD', 0, ?)",
                        [("EUW1_1", "p"), ("EUW1_2", "p"), ("EUW1_3", "other")])
        con.commit()
        no_focus = {"info": {"participants": [{"championId": 1}, {"championId": 2}]}}
        self.assertFalse(c._accept(no_focus, "p"))        # 1 hit in 8 games: below 15%
        left = [m for (m,) in con.execute("SELECT match_id FROM pending ORDER BY match_id")]
        self.assertEqual(left, ["EUW1_3"])
        self.assertEqual(c.dropped, 2)
        con.close()


    def test_expand_reads_more_than_100_games(self):
        c, con = self._crawler()
        con.execute("INSERT INTO players(puuid, tier, focus_seen, focus_hits) VALUES ('otp', 'EMERALD', 10, 9)")
        con.commit()
        history = [f"EUW1_{i}" for i in range(250)]       # 250 ranked games in the window
        calls = []

        class Pages:
            def match_ids(self, puuid, start_time=None, count=20, end_time=None, start=0):
                calls.append(start)
                return history[start:start + count]

        c.client = Pages()
        self.assertEqual(c.expand("otp", "EMERALD"), 250)
        self.assertEqual(calls, [0, 100, 200])
        # a re-check: the first page has nothing new, so older pages aren't requested again
        calls.clear()
        self.assertEqual(c.expand("otp", "EMERALD"), 0)
        self.assertEqual(calls, [0])
        con.close()

    def test_best_players_are_rechecked_sooner(self):
        c, con = self._crawler()
        recent = dbm.now() - 3600
        half_day_ago = dbm.now() - 13 * 3600
        cols = "puuid, tier, focus_last, focus_seen, focus_hits, stage, last_crawled"
        con.executemany(f"INSERT INTO players({cols}) VALUES (?,?,?,?,?,?,?)", [
            ("main", "EMERALD", recent, 20, 15, 2, half_day_ago),    # 75%: re-check after 12 h
            ("okay", "EMERALD", recent, 20, 5, 2, half_day_ago),     # 25%: wait 48 h
        ])
        con.commit()
        self.assertEqual(c.next_expand()[0], "main")
        con.execute("UPDATE players SET last_crawled = ? WHERE puuid = 'main'", (dbm.now(),))
        self.assertIsNone(c.next_expand())
        con.close()

    def test_best_pending_and_mid_players(self):
        c, con = self._crawler()
        con.executemany("INSERT INTO players(puuid, tier, focus_seen, focus_hits) VALUES (?, 'EMERALD', ?, ?)",
                        [("good", 10, 8), ("weak", 10, 2)])
        con.executemany("INSERT INTO pending(match_id, tier, added, source) VALUES (?, 'EMERALD', ?, ?)",
                        [("EUW1_explore", 0, None), ("EUW1_weak", 1, "weak"), ("EUW1_good", 2, "good"),
                         ("EUW1_new", 3, "nobody-yet")])
        con.commit()
        order = []
        while True:
            row = c.best_pending()
            if not row:
                break
            order.append(row[0])
            con.execute("DELETE FROM pending WHERE match_id = ?", (row[0],))
        self.assertEqual(order, ["EUW1_good", "EUW1_new", "EUW1_weak", "EUW1_explore"])
        match = {"info": {"participants": [
            {"championId": 1, "puuid": "mid-a", "teamPosition": "MIDDLE"},
            {"championId": 2, "puuid": "top-a", "teamPosition": "TOP"},
            {"championId": 7, "puuid": "azir-player", "teamPosition": "MIDDLE"}]}}
        self.assertTrue(c._accept(match, None))
        mids = {p for (p,) in con.execute("SELECT puuid FROM players WHERE mid_seen = 1")}
        self.assertEqual(mids, {"mid-a"})
        con.close()


class SimpleFocusCrawlerTest(unittest.TestCase):
    def test_basic_mode(self):
        """Random Plat+ players' recent games; only games with the champion are kept; no
        mastery checks or player hunting."""
        from cbl.crawler import SimpleFocusCrawler
        dd = fake_ddragon()
        rng = random.Random(9)
        pools = build_pools(dd, rng)
        focus = pools.champs["MIDDLE"][0]
        games = [make_game(rng, dd, pools, gid, focus=Focus(focus, "MIDDLE", rate=0.3),
                           created_ms=NOW_MS - 7200_000) for gid in range(1, 61)]
        fake = FakeRiot(games, focus)
        fake.top_masteries = lambda *a, **k: self.fail("no mastery checks in basic mode")
        fake.league_by_puuid = lambda *a, **k: self.fail("no rank checks in basic mode")
        paths = Paths(Path(tempfile.mkdtemp(prefix="cbl-simple-"))).ensure()
        con = dbm.connect(paths.db)
        c = SimpleFocusCrawler(fake, con, Settings(focus_champ=focus, ladder_pages=2), log=lambda m: None)
        c.run()
        stored = [m for (m,) in con.execute("SELECT match_id FROM matches")]
        self.assertGreater(len(stored), 3)
        for mid in stored:
            champs = {ch for (ch,) in con.execute("SELECT champ FROM participants WHERE match_id=?", (mid,))}
            self.assertIn(focus, champs)
        self.assertEqual(fake.calls["timeline"], len(stored))
        self.assertGreater(con.execute("SELECT COUNT(*) FROM skipped WHERE reason='no focus champion'").fetchone()[0], 0)
        # match lists only of ladder (Plat+) players, 20 recent games each
        self.assertTrue(all(count == 20 and not pin for _, pin, count in fake.id_calls))
        self.assertTrue(all(not p.startswith("synthetic") for p, _, _ in fake.id_calls))
        self.assertIn("with the champion", c.status_line(time.time() - 60))
        con.close()


class LockTest(unittest.TestCase):
    def test_no_write_lock_while_downloading(self):
        """The crawler must not hold the database's write lock during a download (which can
        include long rate-limit waits), or the player checker's writes fail with
        'database is locked'."""
        dd = fake_ddragon()
        rng = random.Random(8)
        pools = build_pools(dd, rng)
        focus = pools.champs["MIDDLE"][0]
        match, timeline = make_game(rng, dd, pools, 1, focus=Focus(focus, "MIDDLE", rate=1.0))
        paths = Paths(Path(tempfile.mkdtemp(prefix="cbl-lock-"))).ensure()
        con = dbm.connect(paths.db)
        con.execute("INSERT INTO players(puuid, tier) VALUES ('p', 'EMERALD')")
        con.commit()
        checker = dbm.connect(paths.db, timeout=0.5)   # the other thread's connection

        class SlowRiot:
            def match(self, mid):
                return copy.deepcopy(match)

            def timeline(self, mid):
                # while the timeline downloads, the checker writes: must not be blocked
                checker.execute("UPDATE players SET focus_points = 1 WHERE puuid = 'p'")
                checker.commit()
                return copy.deepcopy(timeline)

        c = FocusCrawler(SlowRiot(), con, Settings(focus_champ=focus), log=lambda m: None, db_path=paths.db)
        c.process_one("EUW1_1", "EMERALD", "p")
        self.assertEqual(c.stored, 1)
        self.assertEqual(con.execute("SELECT focus_points FROM players WHERE puuid='p'").fetchone()[0], 1)
        checker.close()
        con.close()


class TypeMatchupTest(unittest.TestCase):
    def test_type_effects_change_the_build(self):
        """An item that is strong against every Tank: learned from all tanks together, so it
        shows up with far fewer games than champion-by-champion effects, and it changes the
        build against a tank-heavy team."""
        dd = fake_ddragon()
        pools = build_pools(dd, random.Random(6))
        focus = pools.champs["MIDDLE"][0]
        item = pools.items["MIDDLE"][3]
        tanks = [k for k in dd.champions if "Tank" in dd.champ_types(k)]
        others = [k for k in dd.champions if not dd.champ_types(k) or dd.champ_types(k) == ["Fighter"]]
        from cbl.synth import Effects
        effects = Effects({("item", item, t): 1.0 for t in tanks})
        paths = Paths(Path(tempfile.mkdtemp(prefix="cbl-types-"))).ensure()
        con = dbm.connect(paths.db)
        fill_db(con, dd, 2500, seed=6, effects=effects, focus=Focus(focus, "MIDDLE", rate=1.0))
        run(con, dd, paths, n_patches=1, min_games=100, log=lambda m: None, focus=focus)
        from cbl.recommend import Recommender
        rec = Recommender(paths.stats_dir, dd, paths.db)
        st = rec.stats(focus, "MIDDLE")
        self.assertGreater(st["items"]["tdev"][str(item)].get("Tank", 0), 0.01)

        def score(enemies):
            first = next(int(k) for k in st["items"]["groups"]["1"]["options"] if int(k) != item)
            r = rec.recommend({"champ": focus, "role": "MIDDLE", "bought": [first],
                               "enemies": [{"champ": c, "state": "even"} for c in enemies]})
            s2 = r["build"]["slots"][1]
            return next((o["score"] for o in [s2["pick"]] + s2["alts"] if o["id"] == item), None), r

        vs_tanks, r_t = score([t for t in tanks if t != focus][:4])
        vs_none, r_n = score([o for o in others if o != focus][:4])
        self.assertIsNotNone(vs_tanks)
        self.assertTrue(r_t["support"]["active"])
        if vs_none is not None:
            self.assertGreater(vs_tanks, vs_none + 0.02)
        con.close()


class FocusBuildTest(unittest.TestCase):
    def test_stats_only_for_focus_champion(self):
        dd = fake_ddragon()
        pools = build_pools(dd, random.Random(4))
        focus = pools.champs["MIDDLE"][0]
        paths = Paths(Path(tempfile.mkdtemp(prefix="cbl-fb-"))).ensure()
        con = dbm.connect(paths.db)
        fill_db(con, dd, 600, seed=4, focus=Focus(focus, "MIDDLE", rate=1.0))
        index = run(con, dd, paths, n_patches=1, min_games=40, log=lambda m: None, focus=focus)
        self.assertEqual(set(index["files"]), {f"{focus}_MIDDLE"})
        self.assertEqual(index["focus"], focus)
        self.assertGreater(len(index["coverage"]), 10)   # roles of all champions are still known
        from cbl.server import App
        meta = App(dd, paths, Settings(focus_champ=focus)).meta()
        self.assertEqual(meta["focus"]["key"], focus)
        con.close()


if __name__ == "__main__":
    unittest.main()
