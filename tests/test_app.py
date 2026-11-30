"""Live Client parsing, the local server and the crawler (with a fake Riot API)."""
import copy
import json
import random
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from collections import Counter
from http.server import ThreadingHTTPServer
from pathlib import Path

from cbl import db as dbm
from cbl.build import run
from cbl.config import Paths, Settings
from cbl.crawler import Crawler
from cbl.live import snapshot
from cbl.server import App, make_handler
from cbl.synth import build_pools, make_game
from tests.helpers import fake_ddragon, fill_db


def player(champ_id, team, pos, items, k=0, d=0, a=0, level=9, riot_id=None):
    return {"championName": f"Champion {champ_id}", "rawChampionName": f"game_character_displayname_Champ{champ_id}",
            "team": team, "position": pos, "level": level, "riotId": riot_id or f"P{champ_id}#EUW",
            "summonerName": "", "isBot": False, "isDead": False,
            "scores": {"kills": k, "deaths": d, "assists": a, "creepScore": 100, "wardScore": 5},
            "items": [{"itemID": i, "count": c, "slot": s} for s, (i, c) in enumerate(items)]}


def sample_game(t=900.0):
    roles = ["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"]
    allies = [player(1 + i, "ORDER", r, [(6020 + i, 1)]) for i, r in enumerate(roles)]
    allies[2] = player(2, "ORDER", "MIDDLE", [(6000, 1), (3175, 1), (2003, 2), (3340, 1), (3042, 1)],
                       riot_id="Me#EUW")
    enemies = [player(11 + i, "CHAOS", r, [(6030 + i, 1)]) for i, r in enumerate(roles)]
    enemies[2] = player(13, "CHAOS", "MIDDLE", [(6001, 1), (6002, 1), (6003, 1), (6004, 1), (3020, 1)],
                        k=7, d=1, a=2, level=12)
    enemies[0] = player(11, "CHAOS", "TOP", [(1054, 1)], k=0, d=5, level=7)
    return {"activePlayer": {"riotId": "Me#EUW", "summonerName": "Me"}, "allPlayers": allies + enemies,
            "gameData": {"gameTime": t, "gameMode": "CLASSIC"}}


class LiveTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dd = fake_ddragon()

    def test_snapshot(self):
        s = snapshot(sample_game(), self.dd)
        self.assertTrue(s["in_game"])
        me = s["me"]
        self.assertEqual(me["champ"], 2)
        self.assertEqual(me["legendaries"], [6000, 3004])   # Muramana counts as Manamune
        self.assertEqual(me["boots"], 3020)                  # tier 3 -> tier 2
        first = s["enemies"][0]
        self.assertEqual(first["champ"], 13)                 # fed enemy mid on top
        self.assertEqual(first["state"], "fed")
        self.assertTrue(first["laner"])
        last = s["enemies"][-1]
        self.assertEqual(last["champ"], 11)
        self.assertEqual(last["state"], "behind")

    def test_early_game_is_even(self):
        s = snapshot(sample_game(t=120), self.dd)
        self.assertTrue(all(e["state"] == "even" for e in s["enemies"]))


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dd = fake_ddragon()
        cls.paths = Paths(Path(tempfile.mkdtemp(prefix="cbl-srv-"))).ensure()
        con = dbm.connect(cls.paths.db)
        fill_db(con, cls.dd, 700, seed=4)
        cls.index = run(con, cls.dd, cls.paths, n_patches=1, min_games=40, log=lambda m: None)
        app = App(cls.dd, cls.paths, Settings(), live_fetch=lambda: sample_game())
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def get(self, path):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=10) as r:
            return r.status, r.headers.get("Content-Type"), r.read()

    def post(self, path, body):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_static(self):
        status, ctype, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        self.assertIn(b"Comp Build Lab", body)
        status, ctype, _ = self.get("/app.js")
        self.assertIn("javascript", ctype)
        with self.assertRaises(urllib.error.HTTPError):
            self.get("/../cbl/config.py")

    def test_meta_and_recommend(self):
        _, _, body = self.get("/api/meta")
        meta = json.loads(body)
        self.assertEqual(len(meta["champions"]), 41)
        self.assertNotIn("32", meta["spells"])  # not a Summoner's Rift spell
        key = max(meta["files"], key=lambda k: meta["files"][k])
        champ, role = key.split("_")
        status, r = self.post("/api/recommend", {"champ": int(champ), "role": role,
                                                 "enemies": [{"champ": 11, "laner": True}, {"champ": 12}]})
        self.assertEqual(status, 200)
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["build"]["slots"])
        status, r = self.post("/api/recommend", b"{not json")
        self.assertEqual(status, 400)

    def test_live(self):
        _, _, body = self.get("/api/live")
        s = json.loads(body)
        self.assertTrue(s["in_game"])
        self.assertEqual(s["me"]["champ"], 2)


class FakeRiot:
    def __init__(self, games):
        self.games = {m["metadata"]["matchId"]: (m, t) for m, t in games}
        self.ids = sorted(self.games)
        self.calls = Counter()

    def apex_league(self, tier, queue):
        self.calls["apex"] += 1
        return {"entries": [{"puuid": f"apex-{tier}-{i}"} for i in range(2)]}

    def league_entries(self, tier, div, page, queue):
        self.calls["ladder"] += 1
        return [{"puuid": f"{tier}-{div}-{page}-{i}"} for i in range(2)] if page == 1 else []

    def summoner_puuid(self, sid):
        return None

    def match_ids(self, puuid, start_time=None, count=20):
        self.calls["ids"] += 1
        r = random.Random(puuid)
        return r.sample(self.ids, 6)

    def match(self, mid):
        self.calls["match"] += 1
        return copy.deepcopy(self.games[mid][0])

    def timeline(self, mid):
        self.calls["timeline"] += 1
        return copy.deepcopy(self.games[mid][1])


class CrawlerTest(unittest.TestCase):
    def test_crawl_and_resume(self):
        dd = fake_ddragon()
        rng = random.Random(2)
        pools = build_pools(dd, rng)
        games = [make_game(rng, dd, pools, gid) for gid in range(1, 31)]
        games[0][0]["info"]["queueId"] = 450   # ARAM: must be skipped without a timeline call
        fake = FakeRiot(games)
        paths = Paths(Path(tempfile.mkdtemp(prefix="cbl-crawl-"))).ensure()
        con = dbm.connect(paths.db)
        settings = Settings(ladder_pages=2, recrawl_hours=48, crawl_days=14)
        Crawler(fake, con, settings, log=lambda m: None).run()
        c = dbm.counts(con)
        seen = con.execute("SELECT COUNT(*) FROM matches").fetchone()[0] + c["skipped"]
        self.assertEqual(c["pending"], 0)
        self.assertGreater(c["matches"], 10)
        self.assertEqual(con.execute("SELECT reason FROM skipped WHERE match_id='EUW1_1'").fetchone(), ("queue",))
        self.assertEqual(fake.calls["timeline"], c["matches"])
        self.assertEqual(fake.calls["match"], seen)  # every match fetched once
        # players come only from Plat+ ladders
        tiers = {t for (t,) in con.execute("SELECT DISTINCT tier FROM players")}
        self.assertTrue(tiers <= {"PLATINUM", "EMERALD", "DIAMOND", "MASTER", "GRANDMASTER", "CHALLENGER"})
        # division ladders are used from the start, not only the apex ladders
        crawled = Counter(t for (t,) in con.execute("SELECT tier FROM players WHERE last_crawled > 0"))
        self.assertGreater(crawled["PLATINUM"] + crawled["EMERALD"] + crawled["DIAMOND"], 0)
        # running again does not refetch anything
        before = sum(fake.calls.values())
        Crawler(fake, con, settings, log=lambda m: None).run()
        self.assertEqual(fake.calls["match"] + fake.calls["timeline"],
                         seen + c["matches"])
        self.assertGreaterEqual(sum(fake.calls.values()), before)


if __name__ == "__main__":
    unittest.main()
