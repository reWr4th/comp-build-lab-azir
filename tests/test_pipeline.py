"""End to end: synthetic games with planted effects -> crawl storage -> build -> recommendations.

The planted effects are known, so the pipeline must find them again:
- item X wins more when champion Z is on the enemy team
- keystone K wins more when champion Z is on the enemy team
"""
import random
import tempfile
import unittest
from pathlib import Path

from cbl import db as dbm
from cbl.build import run
from cbl.config import Paths
from cbl.recommend import Recommender
from cbl.synth import Effects, Focus, build_pools
from tests.helpers import fake_ddragon, fill_db

SEED = 9


class PipelineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dd = fake_ddragon()
        cls.paths = Paths(Path(tempfile.mkdtemp(prefix="cbl-test-"))).ensure()
        con = dbm.connect(cls.paths.db)
        pools = build_pools(cls.dd, random.Random(SEED))  # same pools fill_db will build
        mids = pools.champs["MIDDLE"]
        cls.me, cls.zed = mids[0], mids[1]
        cls.item = pools.items["MIDDLE"][4]
        cls.keystone = 8201
        # Big planted effects: a win is shared by all ~5 items bought in a game, so a single
        # item's matchup effect needs a lot of games to stand out from the noise.
        effects = Effects({("item", cls.item, cls.zed): 1.8, ("keystone", cls.keystone, cls.zed): 1.0})
        focus = Focus(cls.me, "MIDDLE", rate=0.85, enemy=cls.zed, enemy_rate=0.5)
        cls.stored = fill_db(con, cls.dd, 4000, seed=SEED, effects=effects, focus=focus)
        cls.logs = []
        cls.index = run(con, cls.dd, cls.paths, n_patches=2, min_games=100, log=cls.logs.append)
        cls.rec = Recommender(cls.paths.stats_dir, cls.dd)
        cls.others = [c for c in pools.champs["TOP"][:1] + pools.champs["JUNGLE"][:1]
                      + pools.champs["BOTTOM"][:1] + pools.champs["UTILITY"][:1]]

    def enemies(self, zed_first=True, zed_state="even"):
        lst = [{"champ": c, "laner": False, "state": "even"} for c in self.others]
        if zed_first:
            lst.insert(0, {"champ": self.zed, "laner": True, "state": zed_state})
        return lst

    def test_index_and_files(self):
        self.assertGreater(self.stored, 3900)
        self.assertIn(f"{self.me}_MIDDLE", self.index["files"])
        self.assertTrue((self.paths.stats_dir / "index.json").exists())
        self.assertTrue(self.paths.wp_model.exists())

    def test_win_probability_model_is_informative(self):
        text = "\n".join(self.logs)
        self.assertIn("minute  20-24", text)
        from cbl.winprob import WinProbModel
        model = WinProbModel.load(self.paths.wp_model)
        late = [m for m in model.metrics if m["bucket"] == "20-24"][0]
        self.assertGreater(late["accuracy"], 0.6)

    def test_item_matchup_effect_found(self):
        st = self.rec.stats(self.me, "MIDDLE")
        dev = st["items"]["dev"]
        zed = str(self.zed)
        self.assertIn(str(self.item), dev)
        planted = dev[str(self.item)].get(zed, 0)
        self.assertGreater(planted, 0.03)
        others = [d.get(zed, 0) for k, d in dev.items() if k != str(self.item)]
        self.assertGreater(planted, max(others))

    def test_keystone_recommended_vs_zed(self):
        r = self.rec.recommend({"champ": self.me, "role": "MIDDLE", "enemies": self.enemies()})
        self.assertTrue(r["ok"])
        self.assertEqual(r["phase1"]["keystone"][0]["id"], self.keystone)
        reasons = r["phase1"]["keystone"][0]["reasons"]
        self.assertEqual(reasons[0]["champ"], self.zed)
        self.assertTrue(reasons[0]["laner"])

    def test_tower_position_changes_item_score(self):
        # Item 1 is a phase-1 choice (the tower doesn't change it), so buy some other first
        # item and look at the planted item's score for the next slot.
        st = self.rec.stats(self.me, "MIDDLE")
        first = next(int(k) for k in st["items"]["groups"]["1"]["options"] if int(k) != self.item)

        def item_score(enemies):
            r = self.rec.recommend({"champ": self.me, "role": "MIDDLE", "enemies": enemies, "bought": [first]})
            s2 = r["build"]["slots"][1]
            for o in [s2["pick"]] + s2["alts"]:
                if o["id"] == self.item:
                    return o["score"]
            return None

        top = item_score(self.enemies(zed_first=True))
        bottom = item_score(self.enemies(zed_first=False) + [{"champ": self.zed, "laner": True, "state": "even"}])
        self.assertIsNotNone(top, "planted item should be among the slot-2 options when Zed is on top")
        if bottom is not None:
            self.assertGreater(top, bottom + 0.03)   # weight 1.6 vs 0.4 on a ~+4.6% effect

    def test_build_rules(self):
        r = self.rec.recommend({"champ": self.me, "role": "MIDDLE", "enemies": self.enemies(), "bought": []})
        ids = [s["pick"]["id"] for s in r["build"]["slots"]]
        self.assertEqual(len(ids), len(set(ids)))           # no duplicates
        self.assertLessEqual(len(ids), 6)
        self.assertTrue(all(self.dd.is_legendary(i) for i in ids))
        self.assertEqual(r["build"]["slots"][0]["pick"]["id"], r["phase1"]["first_item"][0]["id"])
        # bought items are kept and not recommended again
        first, second = ids[0], ids[1]
        r2 = self.rec.recommend({"champ": self.me, "role": "MIDDLE", "enemies": self.enemies(),
                                 "bought": [second, first]})
        slots = r2["build"]["slots"]
        self.assertEqual([slots[0]["pick"]["id"], slots[1]["pick"]["id"]], [second, first])
        self.assertTrue(slots[0]["bought"] and slots[1]["bought"])
        self.assertNotIn(first, [s["pick"]["id"] for s in slots[2:]])
        self.assertIn("boots", r["build"])
        self.assertTrue(r["phase1"]["spells"] and r["phase1"]["starter"] and r["phase1"]["boots"])

    def test_support_counts(self):
        st = self.rec.stats(self.me, "MIDDLE")
        zed_games = st["enemy_games"][str(self.zed)]
        self.assertGreater(zed_games, 500)          # Zed was the enemy mid in ~half the games
        self.assertLess(zed_games, st["games"])
        rec = type(self.rec)(self.paths.stats_dir, self.dd, self.paths.db)
        r = rec.recommend({"champ": self.me, "role": "MIDDLE", "enemies": self.enemies()})
        sup = r["support"]
        self.assertEqual(sup["enemy_games"][str(self.zed)], zed_games)
        counts = list(sup["enemy_games"].values())
        self.assertGreaterEqual(sup["any"], max(counts))   # at least the most common enemy's games
        self.assertLessEqual(sup["any"], min(sum(counts), st["games"]))
        # without the database (e.g. stats shared with a friend) the union is just unknown
        self.assertIsNone(self.rec.recommend({"champ": self.me, "role": "MIDDLE",
                                              "enemies": self.enemies()})["support"]["any"])

    def test_missing_data_message(self):
        r = self.rec.recommend({"champ": 40, "role": "UTILITY", "enemies": []})
        if not r["ok"]:
            self.assertIn("Not enough data", r["message"])
        r = self.rec.recommend({"champ": 9999, "role": "TOP", "enemies": []})
        self.assertFalse(r["ok"])


if __name__ == "__main__":
    unittest.main()
