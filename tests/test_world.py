"""Crawling several servers: the server list, the upgrade of a one-server database, and a
run over two world regions where every request must go to the right Riot host."""
import copy
import random
import sqlite3
import tempfile
import threading
import time
import unittest
from collections import Counter
from pathlib import Path

from cbl import db as dbm
from cbl import pool
from cbl.config import (ALL_PLATFORMS, PLATFORM_LABELS, REGION_LABELS, REGION_OF, Paths, Settings,
                        parse_platforms, platform_of, regions_of)
from cbl.crawler import FocusCrawler, Screener, run_world, world_lines
from cbl.riot import RiotKeyError
from cbl.synth import Focus, build_pools, make_game
from tests.helpers import fake_ddragon

NOW_MS = int(time.time() * 1000)


def server_of(puuid: str) -> str:
    return puuid.split("|", 1)[0]


class ServerListTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_platforms(None), (ALL_PLATFORMS, []))
        self.assertEqual(parse_platforms("all"), (ALL_PLATFORMS, []))
        self.assertEqual(len(ALL_PLATFORMS), 15)
        self.assertEqual(parse_platforms("EUW, KR, na, xx"), (["euw1", "kr", "na1"], ["xx"]))
        self.assertEqual(parse_platforms("euw1;eune oce"), (["euw1", "eun1", "oc1"], []))
        self.assertEqual(parse_platforms("asia, kr")[0], ["kr", "jp1"])
        self.assertEqual(parse_platforms("sea")[0], ["oc1", "sg2", "tw2", "vn2"])

    def test_every_server_has_a_region_and_a_name(self):
        for p in ALL_PLATFORMS:
            self.assertIn(REGION_OF[p], REGION_LABELS)
            self.assertIn(p, PLATFORM_LABELS)
        # match-v5 hosts (Riot's routing table)
        self.assertEqual(REGION_OF["oc1"], "sea")
        self.assertEqual(REGION_OF["me1"], "europe")
        self.assertEqual(REGION_OF["la2"], "americas")
        self.assertEqual(REGION_OF["jp1"], "asia")

    def test_regions_and_match_ids(self):
        self.assertEqual(regions_of(["euw1", "kr", "na1", "eun1"]),
                         [("europe", ["euw1", "eun1"]), ("americas", ["na1"]), ("asia", ["kr"])])
        self.assertEqual(platform_of("EUW1_7234"), "euw1")
        self.assertEqual(platform_of("KR_81"), "kr")
        self.assertIsNone(platform_of(None))


OLD_TABLES = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE players (
    puuid TEXT PRIMARY KEY, tier TEXT, last_crawled INTEGER DEFAULT 0, screened INTEGER DEFAULT 0,
    focus_points INTEGER DEFAULT 0, focus_last INTEGER DEFAULT 0, focus_seen INTEGER DEFAULT 0,
    focus_hits INTEGER DEFAULT 0, focus_share REAL DEFAULT 0, stage INTEGER DEFAULT 0,
    mid_seen INTEGER DEFAULT 0);
CREATE TABLE ladder (tier TEXT, division TEXT, page INTEGER, fetched INTEGER, n INTEGER,
                     PRIMARY KEY (tier, division, page));
INSERT INTO meta VALUES ('apex_seeded', '1700000000');
INSERT INTO players(puuid, tier, focus_hits) VALUES ('a', 'EMERALD', 3), ('b', 'DIAMOND', 0);
INSERT INTO ladder VALUES ('EMERALD', 'I', 1, 1700000000, 205), ('EMERALD', 'I', 2, 1700000000, 0);
"""


class UpgradeTest(unittest.TestCase):
    def _old_db(self) -> Path:
        path = Path(tempfile.mkdtemp(prefix="cbl-old-")) / "cbl.sqlite"
        con = sqlite3.connect(str(path))
        con.executescript(OLD_TABLES)
        con.commit()
        con.close()
        return path

    def test_one_server_database(self):
        con = dbm.connect(self._old_db())
        dbm.adopt_platforms(con, "euw1")
        self.assertEqual({p for (p,) in con.execute("SELECT platform FROM players")}, {"euw1"})
        self.assertIsNone(con.execute("SELECT 1 FROM sqlite_master WHERE name = 'ladder'").fetchone())
        pages = con.execute("SELECT platform, tier, division, page, n FROM ladder_pages ORDER BY page").fetchall()
        self.assertEqual(pages, [("euw1", "EMERALD", "I", 1, 205), ("euw1", "EMERALD", "I", 2, 0)])
        self.assertEqual(dbm.get_meta(con, "apex_seeded:euw1"), "1700000000")
        self.assertEqual(dbm.counts(con)["ladder_pages"], 2)
        # only once: later players of other servers keep theirs
        con.execute("INSERT INTO players(puuid, tier, platform) VALUES ('k', 'EMERALD', 'kr')")
        dbm.adopt_platforms(con, "euw1")
        self.assertEqual(con.execute("SELECT platform FROM players WHERE puuid = 'k'").fetchone()[0], "kr")
        # the crawler's ladder code reads the old pages as EUW's
        c = Screener(object(), con, Settings(), focus=7, log=lambda m: None, platform="euw1")
        self.assertEqual(c.ladder._next_page(["EMERALD"]), ("EMERALD", "II", 1))
        kr = Screener(object(), con, Settings(), focus=7, log=lambda m: None, platform="kr")
        self.assertEqual(kr.ladder._next_page(["EMERALD"]), ("EMERALD", "I", 1))
        con.close()

    def test_other_home_server(self):
        con = dbm.connect(self._old_db())
        dbm.adopt_platforms(con, "kr")
        self.assertEqual({p for (p,) in con.execute("SELECT platform FROM players")}, {"kr"})
        self.assertEqual({p for (p,) in con.execute("SELECT platform FROM ladder_pages")}, {"kr"})
        con.close()


class CheckerTest(unittest.TestCase):
    def test_each_checker_keeps_to_its_server(self):
        con = dbm.connect(Path(tempfile.mkdtemp(prefix="cbl-chk-")) / "cbl.sqlite")
        con.executemany("INSERT INTO players(puuid, tier, platform, mid_seen, focus_last) VALUES (?,?,?,?,?)",
                        [("euw1|a", "EMERALD", "euw1", 1, 0), ("kr|b", "EMERALD", "kr", 1, 0),
                         ("kr|c", "DIAMOND", "kr", 0, dbm.now()), ("euw1|d", None, "euw1", 0, 0)])
        con.commit()
        class NoLadder:        # every ladder page empty: only the players above
            def league_entries(self, *args):
                return []

        kr = Screener(NoLadder(), con, Settings(), focus=7, log=lambda m: None, platform="kr")
        seen = set()
        while True:
            row = kr.next_unscreened()
            if not row:
                break
            seen.add(row[0])
            con.execute("UPDATE players SET screened = 1 WHERE puuid = ?", (row[0],))
        self.assertEqual(seen, {"kr|b", "kr|c"})
        self.assertIsNone(kr.meter)                 # the pool status is about the home server only
        euw = Screener(object(), con, Settings(), focus=7, log=lambda m: None, platform="euw1")
        self.assertIsNotNone(euw.meter)
        con.close()


class FakeServer:
    """One server's own host: ladders, mastery and ranks of its players only."""

    def __init__(self, platform, focus, refuse=False):
        self.platform = platform
        self.focus = focus
        self.refuse = refuse
        self.accepted = 0
        self.wrong = []          # players of other servers asked about here
        self.calls = Counter()

    def _ok(self, puuid=None):
        if self.refuse:
            raise RiotKeyError("Riot API refused the key (HTTP 403).")
        if puuid is not None and server_of(puuid) != self.platform:
            self.wrong.append(puuid)
        self.accepted += 1

    def apex_league(self, tier, queue):
        self._ok()
        return {"entries": [{"puuid": f"{self.platform}|{tier}-x-{i}"} for i in range(2)]}

    def league_entries(self, tier, div, page, queue):
        self._ok()
        self.calls["ladder"] += 1
        return [{"puuid": f"{self.platform}|{tier}-{div}-{i}"} for i in range(4)] if page == 1 else []

    def summoner_puuid(self, sid):
        return None

    def top_masteries(self, puuid, count=5):
        self._ok(puuid)
        self.calls["mastery"] += 1
        other = [{"championId": 1, "championPoints": 40000, "lastPlayTime": NOW_MS}]
        name = puuid.split("|", 1)[1]
        if name.startswith("synthetic") or int(name.rsplit("-", 1)[1]) % 2 == 0:
            return [{"championId": self.focus, "championPoints": 120000, "lastPlayTime": NOW_MS - 3600_000}] + other
        return other

    def league_by_puuid(self, puuid):
        self._ok(puuid)
        return [{"queueType": "RANKED_SOLO_5x5", "tier": "DIAMOND"}]

    def league_by_puuid_entries(self, puuid):   # not used by the crawler
        return []


class FakeRegion:
    """One world region's match host: match lists and games of its own servers only."""

    def __init__(self, region, games_by_server):
        self.region = region
        self.games = {}
        self.by_server = {}
        for server, games in games_by_server.items():
            if REGION_OF[server] == region:
                for m, t in games:
                    self.games[m["metadata"]["matchId"]] = (m, t)
                self.by_server[server] = sorted(m["metadata"]["matchId"] for m, _ in games)
        self.accepted = 0
        self.wrong = []
        self.calls = Counter()
        self.lock = threading.Lock()

    def match_ids(self, puuid, start_time=None, count=20, end_time=None, start=0):
        server = server_of(puuid)
        if REGION_OF[server] != self.region:
            self.wrong.append(puuid)
            return []
        self.accepted += 1
        ids = self.by_server[server]
        r = random.Random(puuid)
        if start:
            return []
        if end_time is not None:      # pinpoint: a game with the champion around their last one
            return [r.choice(ids)]
        return r.sample(ids, min(8, len(ids)))

    def match(self, mid):
        if REGION_OF[platform_of(mid)] != self.region:
            self.wrong.append(mid)
            return None
        self.accepted += 1
        with self.lock:
            self.calls["match"] += 1
        return copy.deepcopy(self.games[mid][0])

    def timeline(self, mid):
        if REGION_OF[platform_of(mid)] != self.region:
            self.wrong.append(mid)
            return None
        return copy.deepcopy(self.games[mid][1])


def server_games(rng, dd, pools, focus, server, first_id, n):
    """Made-up games of one server: match IDs and players carry the server's name."""
    out = []
    for gid in range(first_id, first_id + n):
        m, t = make_game(rng, dd, pools, gid, focus=Focus(focus, "MIDDLE", rate=0.5), created_ms=NOW_MS - 7200_000)
        mid = f"{server.upper()}_{gid}"
        puuids = [f"{server}|{u}" for u in m["metadata"]["participants"]]
        for doc in (m, t):
            doc["metadata"]["matchId"] = mid
            doc["metadata"]["participants"] = puuids
        m["info"]["platformId"] = server.upper()
        for p, u in zip(m["info"]["participants"], puuids):
            p["puuid"] = u
        for p, u in zip(t["info"]["participants"], puuids):
            p["puuid"] = u
        out.append((m, t))
    return out


class WorldCrawlTest(unittest.TestCase):
    def setUp(self):
        dd = fake_ddragon()
        rng = random.Random(11)
        pools = build_pools(dd, rng)
        self.focus = pools.champs["MIDDLE"][0]
        self.servers = ["euw1", "eun1", "kr"]
        self.games = {s: server_games(rng, dd, pools, self.focus, s, 1000 * (i + 1), 30)
                      for i, s in enumerate(self.servers)}
        self.paths = Paths(Path(tempfile.mkdtemp(prefix="cbl-world-"))).ensure()
        self.con = dbm.connect(self.paths.db)
        self.settings = Settings(focus_champ=self.focus, ladder_pages=2, crawl_days=28, recrawl_hours=48,
                                 platforms=self.servers)
        self.messages = []

    def tearDown(self):
        self.con.close()

    def _crawlers(self, refuse=()):
        self.server_fakes = {s: FakeServer(s, self.focus, refuse=s in refuse) for s in self.servers}
        self.region_fakes = {}
        crawlers = []
        for region, here in regions_of(self.servers):
            fake = self.region_fakes[region] = FakeRegion(region, self.games)
            crawlers.append(FocusCrawler(
                fake, self.con, self.settings, log=self.messages.append, platforms=here,
                screener_clients={s: self.server_fakes[s] for s in here}, db_path=self.paths.db,
                idle_wait=0.05, tag=REGION_LABELS[region]))
        return crawlers

    def test_every_request_goes_to_its_own_host(self):
        crawlers = self._crawlers()
        self.assertEqual([c.platforms for c in crawlers], [["euw1", "eun1"], ["kr"]])
        run_world(crawlers, log=self.messages.append)
        self.assertTrue(any(m.startswith("Done:") for m in self.messages), self.messages[-5:])
        self.assertTrue(all(c.state["error"] is None for c in crawlers))
        for fake in list(self.server_fakes.values()) + list(self.region_fakes.values()):
            self.assertEqual(fake.wrong, [], fake)
        stored = [m for (m,) in self.con.execute("SELECT match_id FROM matches")]
        self.assertEqual({platform_of(m) for m in stored}, set(self.servers))
        for mid in stored:      # only games with the champion
            champs = {c for (c,) in self.con.execute("SELECT champ FROM participants WHERE match_id=?", (mid,))}
            self.assertIn(self.focus, champs)
        # every player is filed under his own server (from the ladder or from his games)
        for puuid, platform in self.con.execute("SELECT puuid, platform FROM players"):
            self.assertEqual(platform, server_of(puuid), puuid)
        # both regions downloaded games, each with its own budget
        self.assertGreater(self.region_fakes["europe"].calls["match"], 0)
        self.assertGreater(self.region_fakes["asia"].calls["match"], 0)
        by = pool.games_by_server(self.con, self.focus, 0)
        self.assertEqual(set(by), set(self.servers))
        lines = world_lines(self.con, self.settings, self.servers)
        self.assertTrue(lines[0].startswith("Pool status (EUW)"), lines)
        self.assertIn("games by server (last 28 days): ", lines[-1])
        # the pool status counts EUW games only
        euw = pool.analyzed_games(self.con, self.focus, 0, platform="euw1")[1]
        self.assertEqual(euw, by["euw1"])
        # the next run carries on from the same database
        again = self._crawlers()
        run_world(again, log=self.messages.append)
        self.assertEqual(self.messages[-1].split()[1], str(len(stored)))

    def test_a_server_that_refuses_is_left_out(self):
        crawlers = self._crawlers(refuse={"eun1"})
        run_world(crawlers, log=self.messages.append)
        self.assertTrue(any("leaving EUNE out of this run" in m for m in self.messages), self.messages)
        self.assertTrue(all(c.state["error"] is None for c in crawlers))
        stored = {platform_of(m) for (m,) in self.con.execute("SELECT match_id FROM matches")}
        self.assertEqual(stored, {"euw1", "kr"})

    def test_a_refused_key_stops_the_crawler(self):
        crawlers = self._crawlers(refuse=set(self.servers))
        with self.assertRaises(SystemExit):
            run_world(crawlers, log=self.messages.append)
        self.assertTrue(any("refused the key" in m for m in self.messages), self.messages)


if __name__ == "__main__":
    unittest.main()
