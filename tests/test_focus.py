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
        self.calls = Counter()
        self.ids_for = []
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

    def mastery(self, puuid, champion):
        assert champion == self.focus
        self.calls["mastery"] += 1
        if self.plays_focus(puuid):
            return {"championId": champion, "championPoints": 120000, "lastPlayTime": NOW_MS - 3600_000}
        return None

    def league_by_puuid(self, puuid):
        self.rank_checked.append(puuid)
        return [{"queueType": "RANKED_FLEX_SR", "tier": "GOLD"}, {"queueType": "RANKED_SOLO_5x5", "tier": "DIAMOND"}]

    def match_ids(self, puuid, start_time=None, count=20):
        self.ids_for.append(puuid)
        return random.Random(puuid).sample(self.ids, 8)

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
                           created_ms=NOW_MS - 7200_000) for gid in range(1, 41)]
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
        # every match without the champion was skipped before its timeline was downloaded
        self.assertGreater(con.execute("SELECT COUNT(*) FROM skipped WHERE reason='no focus champion'").fetchone()[0], 0)
        self.assertEqual(fake.calls["timeline"], len(stored))
        # match lists only for players of the champion
        self.assertTrue(fake.ids_for)
        self.assertTrue(all(fake.plays_focus(p) for p in fake.ids_for))
        # players met in focus games were rank-checked and used
        self.assertTrue(any(p.startswith("synthetic") for p in fake.rank_checked))
        self.assertTrue(any(p.startswith("synthetic") for p in fake.ids_for))
        tiers = {t for (t,) in con.execute("SELECT tier FROM players WHERE puuid LIKE 'synthetic%'")}
        self.assertEqual(tiers, {"DIAMOND"})
        # hit counters were kept for the players whose match lists were used
        seen = con.execute("SELECT SUM(focus_seen), SUM(focus_hits) FROM players").fetchone()
        self.assertGreater(seen[0], 0)
        self.assertGreater(seen[1], 0)
        con.close()

    def test_low_hit_rate_players_are_not_revisited(self):
        paths = Paths(Path(tempfile.mkdtemp(prefix="cbl-focus2-"))).ensure()
        con = dbm.connect(paths.db)
        recent = dbm.now() - 3600
        old_crawl = dbm.now() - 10 * 86400
        con.executemany(
            "INSERT INTO players(puuid, tier, last_crawled, screened, focus_points, focus_last, focus_seen, focus_hits)"
            " VALUES (?,?,?,?,?,?,?,?)",
            [("low", "EMERALD", old_crawl, 1, 900000, recent, 40, 2),     # rarely plays it: skip
             ("main", "EMERALD", old_crawl, 1, 50000, recent, 40, 30),    # main: revisit
             ("stale", "EMERALD", 0, 1, 900000, recent - 60 * 86400, 0, 0)])  # not played lately
        con.commit()
        c = FocusCrawler(object(), con, Settings(focus_champ=7, crawl_days=28), log=lambda m: None,
                         db_path=paths.db)
        self.assertEqual(c.next_candidate()[0], "main")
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
