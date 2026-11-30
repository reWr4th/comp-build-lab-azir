import copy
import random
import unittest

import numpy as np

from cbl.db import FC
from cbl.parse import SkipMatch, check_match, parse, patch_of
from cbl.synth import build_pools, make_game
from tests.helpers import fake_ddragon


class DDragonTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dd = fake_ddragon()

    def test_legendaries(self):
        dd = self.dd
        self.assertTrue(dd.is_legendary(6000))
        self.assertTrue(dd.is_legendary(3004))      # Manamune
        self.assertTrue(dd.is_legendary(3042))      # Muramana counts as Manamune
        self.assertEqual(dd.canonical(3042), 3004)
        self.assertTrue(dd.is_legendary(3041))      # Mejai's (1500 gold)
        for iid in (1052, 1036, 1056, 2003, 3340, 1082, 3070, 7777, 1001, 3020, 3175):
            self.assertFalse(dd.is_legendary(iid), iid)

    def test_boots(self):
        dd = self.dd
        self.assertEqual(dd.boots_base(3020), 3020)
        self.assertEqual(dd.boots_base(3175), 3020)  # tier 3 -> tier 2 (no Boots tag on tier 3)
        self.assertIsNone(dd.boots_base(1001))
        self.assertIsNone(dd.boots_base(2422))       # rune placeholder, not real boots
        self.assertIsNone(dd.boots_base(223006))     # other game mode
        self.assertIn(3006, dd.boots_ids())
        self.assertNotIn(2422, dd.boots_ids())

    def test_live_names(self):
        self.assertEqual(self.dd.champ_key_from_live("game_character_displayname_MonkeyKing", "Wukong"), 62)
        self.assertEqual(self.dd.champ_key_from_live("", "Wukong"), 62)
        self.assertEqual(self.dd.champ_key_from_live("", "Champion 7"), 7)


class ParseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dd = fake_ddragon()
        rng = random.Random(11)
        cls.pools = build_pools(cls.dd, rng)
        cls.games = [make_game(rng, cls.dd, cls.pools, gid) for gid in range(1, 40)]

    def test_patch(self):
        self.assertEqual(patch_of("16.23.734.5025"), "16.23")
        self.assertEqual(patch_of(""), "unknown")

    def test_parse_shapes_and_counters(self):
        for match, timeline in self.games:
            out = parse(match, timeline)
            m = out["match"]
            frames = np.array(m["frames"])
            self.assertEqual(frames.shape[1], len(FC))
            self.assertEqual(len(m["pgold"]), len(frames))
            self.assertTrue((np.diff(frames[:, FC["ts"]]) > 0).all())
            for col in ("kills100", "kills200", "towers100", "dragons200", "grubs100"):
                self.assertTrue((np.diff(frames[:, FC[col]]) >= 0).all(), col)
            kills = sum(1 for f in timeline["info"]["frames"] for e in f["events"] if e["type"] == "CHAMPION_KILL")
            self.assertEqual(frames[-1, FC["kills100"]] + frames[-1, FC["kills200"]], kills)
            gold100 = sum(timeline["info"]["frames"][-1]["participantFrames"][str(p)]["totalGold"] for p in range(1, 6)
                          if match["info"]["participants"][p - 1]["teamId"] == 100)
            self.assertGreater(frames[-1, FC["gold100"]] + frames[-1, FC["gold200"]], 0)
            self.assertIn(m["winner"], (100, 200))
            self.assertEqual(len(out["participants"]), 10)
            for p in out["participants"]:
                self.assertEqual(len(p["perks"].split(",")), 6)
                self.assertEqual(len(p["shards"].split(",")), 3)
            del gold100

    def test_undo_removes_purchase(self):
        match, timeline = copy.deepcopy(self.games[0])
        frames = timeline["info"]["frames"]
        frames[1]["events"].append({"type": "ITEM_PURCHASED", "timestamp": 30_000, "participantId": 3, "itemId": 1036})
        frames[1]["events"].append({"type": "ITEM_UNDO", "timestamp": 31_000, "participantId": 3,
                                    "beforeId": 1036, "afterId": 0, "goldGain": 350})
        frames[1]["events"].append({"type": "ITEM_PURCHASED", "timestamp": 32_000, "participantId": 4, "itemId": 1036})
        out = parse(match, timeline)
        p3 = [i for i, t in out["match"]["purchases"]["3"] if t in (30, 31)]
        p4 = [i for i, t in out["match"]["purchases"]["4"] if t == 32]
        self.assertNotIn(1036, p3)
        self.assertIn(1036, p4)

    def test_skips(self):
        match, timeline = copy.deepcopy(self.games[1])
        bad = copy.deepcopy(match)
        bad["info"]["queueId"] = 450
        with self.assertRaises(SkipMatch):
            check_match(bad)
        bad = copy.deepcopy(match)
        bad["info"]["participants"][0]["gameEndedInEarlySurrender"] = True
        with self.assertRaises(SkipMatch):
            check_match(bad)
        bad = copy.deepcopy(match)
        bad["info"]["gameDuration"] = 400
        with self.assertRaises(SkipMatch):
            check_match(bad)
        ms = copy.deepcopy(match)
        ms["info"]["gameDuration"] = match["info"]["gameDuration"] * 1000  # old millisecond format
        check_match(ms)
        with self.assertRaises(SkipMatch):
            parse(match, {"info": {"frames": []}})

    def test_building_kill_owner_team(self):
        match, timeline = copy.deepcopy(self.games[2])
        for f in timeline["info"]["frames"]:
            f["events"] = [e for e in f["events"] if e["type"] != "BUILDING_KILL"]
        timeline["info"]["frames"][15]["events"].append(
            {"type": "BUILDING_KILL", "timestamp": 14 * 60_000 + 5_000, "buildingType": "TOWER_BUILDING",
             "teamId": 200, "killerId": 0})
        frames = np.array(parse(match, timeline)["match"]["frames"])
        self.assertEqual(frames[-1, FC["towers100"]], 1)  # red's tower fell: blue destroyed it
        self.assertEqual(frames[-1, FC["towers200"]], 0)


if __name__ == "__main__":
    unittest.main()
