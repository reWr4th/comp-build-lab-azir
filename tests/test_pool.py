"""Pool status: ladder counting, the games-per-day sample, the champion share and the estimate.
The meter must only send platform requests, and only while the player checker is ahead."""
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

from cbl import db as dbm
from cbl import pool
from cbl.config import APEX_TIERS, DIVISION_TIERS, DIVISIONS, Paths, Settings
from cbl.crawler import FocusCrawler, Screener
from cbl.riot import RiotHTTPError

AZIR = 268


class FakeLadder:
    """Ladder pages of known sizes; every player has 10 + extra[puuid] ranked games."""

    def __init__(self, sizes, apex):
        self.sizes, self.apex = sizes, apex
        self.calls = Counter()
        self.extra = Counter()

    def _entry(self, puuid):
        g = 10 + self.extra[puuid]
        return {"puuid": puuid, "queueType": "RANKED_SOLO_5x5", "wins": g // 2, "losses": g - g // 2}

    def league_entries(self, tier, div, page, queue="RANKED_SOLO_5x5"):
        self.calls["entries"] += 1
        n, lo = self.sizes.get((tier, div), 0), (page - 1) * pool.PAGE
        return [self._entry(f"{tier}-{div}-{i}") for i in range(lo, min(n, lo + pool.PAGE))]

    def apex_league(self, tier, queue="RANKED_SOLO_5x5"):
        self.calls["apex"] += 1
        return {"entries": [self._entry(f"{tier}-{i}") for i in range(self.apex.get(tier, 0))]}

    def league_by_puuid(self, puuid):
        self.calls["league"] += 1
        return [{"queueType": "RANKED_FLEX_SR", "wins": 99, "losses": 99}, self._entry(puuid)]

    def top_masteries(self, puuid, count=5):
        self.calls["mastery"] += 1
        return [{"championId": 1, "championPoints": 1000, "lastPlayTime": 0}]

    def match_ids(self, *a, **k):
        raise AssertionError("the pool meter must never use the match host")

    match = timeline = match_ids


SIZES = {("PLATINUM", "I"): 0, ("PLATINUM", "II"): 205, ("PLATINUM", "III"): 1000, ("PLATINUM", "IV"): 12345,
         ("EMERALD", "I"): 1, ("EMERALD", "II"): 410, ("EMERALD", "III"): 4099, ("EMERALD", "IV"): 9000,
         ("DIAMOND", "I"): 300, ("DIAMOND", "II"): 2050, ("DIAMOND", "III"): 2051, ("DIAMOND", "IV"): 7777}
APEX = {"MASTER": 50, "GRANDMASTER": 7, "CHALLENGER": 3}


class PoolTestBase(unittest.TestCase):
    def setUp(self):
        self.paths = Paths(Path(tempfile.mkdtemp())).ensure()
        self.con = dbm.connect(self.paths.db)
        self.settings = Settings(focus_champ=AZIR)
        self.clock = [1_790_000_000]
        patcher = mock.patch.object(dbm, "now", lambda: int(self.clock[0]))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = FakeLadder(SIZES, APEX)

    def meter(self, spare=True):
        m = pool.PoolMeter(self.client, self.con, self.settings, log=lambda msg: None)
        m.spare = lambda: spare
        return m

    def run_meter(self, m, steps):
        for _ in range(steps):
            self.clock[0] += pool.STEP_S
            m.step()

    def waiting_players(self, n):
        """Players found to play the champion, not yet looked at by the crawler."""
        start = self.con.execute("SELECT COUNT(*) FROM players").fetchone()[0]
        self.con.executemany(
            "INSERT INTO players(puuid, tier, screened, focus_share, focus_last, stage) VALUES (?,?,1,0.5,?,0)",
            [(f"w{start + i}", "EMERALD", dbm.now() - 3600) for i in range(n)])
        self.con.commit()


class MeterTest(PoolTestBase):
    def test_counts_every_ladder_exactly(self):
        m = self.meter()
        self.run_meter(m, 400)
        got = {(t, d): s for t, d, s in self.con.execute("SELECT tier, division, size FROM pool_ladder")}
        for key, size in SIZES.items():
            self.assertEqual(got[key], size, key)
        for tier, size in APEX.items():
            self.assertEqual(got[(tier, "")], size)
        # binary search: a few requests per division, plus the sample pages
        divisions = len(DIVISION_TIERS) * len(DIVISIONS)
        self.assertLess(self.client.calls["entries"], divisions * (16 + pool.SAMPLE_PAGES))
        self.assertEqual(self.client.calls["apex"], len(APEX_TIERS))

    def test_waits_while_the_checker_has_no_time_to_spare(self):
        m = self.meter(spare=False)
        self.run_meter(m, 100)
        self.assertEqual(sum(self.client.calls.values()), 0)

    def test_spare_time_means_players_waiting_for_the_crawler(self):
        m = pool.PoolMeter(self.client, self.con, self.settings, log=lambda msg: None)
        self.waiting_players(pool.SPARE - 1)
        self.assertFalse(m.spare())
        self.waiting_players(pool.SPARE)
        self.assertTrue(m.spare())

    def test_games_per_day_read_again_a_day_later(self):
        m = self.meter()
        self.run_meter(m, 400)
        sampled = [p for p, in self.con.execute("SELECT puuid FROM pool_activity")]
        self.assertGreater(len(sampled), 100)
        for p in sampled:
            self.client.extra[p] = 3          # everyone plays 3 games in the next day
        self.clock[0] += pool.RECHECK_S
        self.run_meter(m, len(sampled) + 10)
        rows = self.con.execute("SELECT games1 - games0, t1 - t0 FROM pool_activity WHERE t1 IS NOT NULL").fetchall()
        self.assertEqual(len(rows), len(sampled))
        self.assertTrue(all(dg == 3 and dt >= pool.RECHECK_S for dg, dt in rows))

    def test_error_pages_count_as_past_the_end(self):
        real = self.client.league_entries

        def entries(tier, div, page, queue="RANKED_SOLO_5x5"):
            if (page - 1) * pool.PAGE >= SIZES.get((tier, div), 0) and page > 1:
                raise RiotHTTPError(400, "page past the end")
            return real(tier, div, page, queue)
        self.client.league_entries = entries
        self.run_meter(self.meter(), 400)
        got = {(t, d): s for t, d, s in self.con.execute("SELECT tier, division, size FROM pool_ladder")}
        self.assertEqual({k: got[k] for k in SIZES}, SIZES)

    def test_failing_requests_wait_instead_of_looping(self):
        calls = []

        def broken(*a, **k):
            calls.append(1)
            raise RiotHTTPError(500, "server error")
        self.client.apex_league = broken
        self.run_meter(self.meter(), 60)       # 10 minutes, one step every 10 s
        self.assertEqual(len(calls), 2)        # a failure, 5 minutes of waiting, one more try

    def test_counts_again_after_three_days(self):
        m = self.meter()
        self.run_meter(m, 400)
        self.client.sizes = {**SIZES, ("PLATINUM", "IV"): 13000}
        before = sum(self.client.calls.values())
        self.clock[0] += pool.ROUND_S + 1
        self.run_meter(m, 400)
        size = self.con.execute("SELECT size FROM pool_ladder WHERE tier='PLATINUM' AND division='IV'").fetchone()[0]
        self.assertEqual(size, 13000)
        self.assertGreater(sum(self.client.calls.values()), before)


class ScreenerTest(PoolTestBase):
    def test_screener_measures_only_when_ahead(self):
        sc = Screener(self.client, self.con, self.settings, AZIR, log=lambda msg: None)
        self.con.execute("INSERT INTO players(puuid, tier) VALUES ('ladder-1', 'PLATINUM')")
        self.con.commit()
        for _ in range(5):
            self.clock[0] += pool.STEP_S
            sc.step()
        self.assertEqual(sc.meter.requests, 0)
        self.waiting_players(pool.SPARE)
        for _ in range(5):
            self.clock[0] += pool.STEP_S
            sc.step()
        self.assertEqual(sc.meter.requests, 5)


class EstimateTest(PoolTestBase):
    def fill(self, players_per_group=100000, games_per_day=2.0, azir=500, checked=4000):
        groups = {"Plat": "PLATINUM", "Emerald": "EMERALD", "Diamond": "DIAMOND", "Master+": "MASTER"}
        for label, tier in groups.items():
            self.con.execute("INSERT INTO pool_ladder VALUES (?,?,?,1,?,3)", (tier, "", players_per_group, dbm.now()))
            for i in range(40):
                self.con.execute("INSERT INTO pool_activity VALUES (?,?,?,?,?,?)",
                                 (f"{tier}{i}", tier, 10, dbm.now() - 2 * 86400, 10 + int(games_per_day * 2),
                                  dbm.now()))
        # the remaining ladders (12 divisions + 3 apex lists in all)
        for tier in DIVISION_TIERS:
            for div in DIVISIONS:
                self.con.execute("INSERT OR IGNORE INTO pool_ladder VALUES (?,?,0,0,?,3)", (tier, div, dbm.now()))
        for tier in ("GRANDMASTER", "CHALLENGER"):
            self.con.execute("INSERT OR IGNORE INTO pool_ladder VALUES (?,?,0,1,?,1)", (tier, "", dbm.now()))
        # stored games with Azir (IDs 1000000+) and checked games without (skipped)
        for i in range(azir):
            mid = f"EUW1_{1000000 + i}"
            self.con.execute("INSERT INTO matches(match_id, created, tier) VALUES (?,?,?)",
                             (mid, dbm.now() - 3600, "EMERALD" if i % 2 else "DIAMOND"))
            self.con.execute("INSERT INTO participants(match_id, pid, champ) VALUES (?,1,?)", (mid, AZIR))
        self.con.executemany("INSERT INTO skipped VALUES (?, 'no focus champion')",
                             [(f"EUW1_{2000000 + i}",) for i in range(checked - azir)])
        self.con.execute("INSERT INTO skipped VALUES ('EUW1_3000000', 'remake')")   # not a pool game
        self.con.commit()

    def test_estimate(self):
        self.fill()
        est = pool.pool_estimate(self.con, AZIR, 28)
        self.assertTrue(est["ready"])
        # 4 groups x 100,000 players x 2 games a day x 28 days / 10 players a game
        expected = 4 * 100000 * 2.0 * 28 / 10
        self.assertAlmostEqual(est["pool"], expected, delta=expected * 0.01)
        self.assertEqual((est["analyzed"], est["with_focus"]), (4000, 500))
        self.assertAlmostEqual(est["coverage"], 4000 / expected, places=5)
        self.assertLessEqual(est["cov_low"], est["coverage"])
        self.assertGreaterEqual(est["cov_high"], est["coverage"])
        lines = pool.pool_lines(self.con, AZIR, 28)
        self.assertTrue(lines[0].startswith(
            "Pool status (EUW): 0.18% of the total matches pool have already been analyzed (4,000 of ~2,240,000"
            " Plat+ ranked games from the last 28 days, 500 of them with Azir"), lines[0])
        self.assertIn("Azir games by rank (EUW): Plat 0%, Emerald 50%, Diamond 50%, Master+ 0%"
                      " | all Plat+ games: Plat 25%, Emerald 25%, Diamond 25%, Master+ 25%", lines[1])

    def test_not_ready_says_what_is_missing(self):
        lines = pool.pool_lines(self.con, AZIR, 28)
        self.assertTrue(lines[0].startswith("Pool status (EUW): still measuring the pool (ladders counted 0/15"))
        self.assertFalse(pool.pool_estimate(self.con, AZIR, 28)["ready"])

    def test_games_older_than_the_window_do_not_count(self):
        self.fill(azir=10, checked=20)     # recent games: IDs from 1,000,000 up
        # match IDs grow with time: a stored game from 40 days ago has a lower ID...
        self.con.execute("INSERT INTO matches(match_id, created, tier) VALUES ('EUW1_500000', ?, 'DIAMOND')",
                         (dbm.now() - 40 * 86400,))
        self.con.execute("INSERT INTO participants(match_id, pid, champ) VALUES ('EUW1_500000', 1, ?)", (AZIR,))
        # ...and so do checked games played before it, which then don't count either
        self.con.executemany("INSERT INTO skipped VALUES (?, 'no focus champion')",
                             [(f"EUW1_{400000 + i}",) for i in range(5)])
        self.assertEqual(pool.analyzed_games(self.con, AZIR, dbm.now() - 28 * 86400), (20, 10))
        # with no stored game older than the window, every checked game counts
        self.con.execute("DELETE FROM matches WHERE match_id = 'EUW1_500000'")
        self.assertEqual(pool.analyzed_games(self.con, AZIR, dbm.now() - 28 * 86400), (25, 10))


if __name__ == "__main__":
    unittest.main()
