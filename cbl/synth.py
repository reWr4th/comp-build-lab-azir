"""Synthetic games in the exact Match-V5 / timeline JSON format.

Used by the tests (with planted effects that the pipeline must find again) and by the
demo mode (so the interface can be tried before real data is crawled). Nothing here is
real data: champions and items are real names from Data Dragon, the games are invented.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field

from .config import ROLES
from .ddragon import DDragon

ROLE_GOLD = {"TOP": 400, "JUNGLE": 370, "MIDDLE": 410, "BOTTOM": 420, "UTILITY": 260}
# Planted effects work through the game, like real ones: an effect of +1 (log-odds) gives
# the player this much extra gold per minute while it applies (items: after the purchase;
# keystone and spells: lane phase, minutes 1-14; boots: after the purchase). The extra gold
# raises the team's gold lead, which drives win probability and the final result.
GOLD_PER_EFFECT_MIN = 300
SPELLS = {"TOP": [12, 14], "JUNGLE": [11], "MIDDLE": [14, 12], "BOTTOM": [7, 21], "UTILITY": [14, 3]}
STARTERS = {
    "TOP": [[1054, 2003], [1055, 2003]],
    "JUNGLE": [[1102, 2003], [1101, 2003], [1103, 2003]],
    "MIDDLE": [[1056, 2003, 2003], [1082, 2003, 2003]],
    "BOTTOM": [[1055, 2003], [1083]],
    "UTILITY": [[3865, 2003, 2003]],
}
SHARDS = [[5008, 5005, 5007], [5008, 5010, 5001], [5011, 5013, 5001]]
ROLE_ITEM_TAGS = {
    "TOP": {"Health", "Armor"}, "JUNGLE": {"Damage", "Health"}, "MIDDLE": {"SpellDamage"},
    "BOTTOM": {"CriticalStrike", "AttackSpeed"}, "UTILITY": {"ManaRegen", "Aura"},
}
ROLE_BOOTS = {"TOP": [3047, 3111], "JUNGLE": [3111, 3047, 3009], "MIDDLE": [3020, 3158],
              "BOTTOM": [3006], "UTILITY": [3158, 3009]}


@dataclass
class Pools:
    champs: dict[str, list[int]]
    champ_weights: dict[str, list[float]]
    items: dict[str, list[int]]
    boots: dict[str, list[int]]
    starters: dict[str, list[list[int]]]
    trees: list[dict]


@dataclass
class Focus:
    """Make one champion-role (and one enemy) common, for tests."""
    champ: int
    role: str
    rate: float = 0.6
    enemy: int | None = None
    enemy_rate: float = 0.5


@dataclass
class Effects:
    """Planted effects on the win log-odds: (kind, option, enemy champ) -> delta."""
    table: dict[tuple, float] = field(default_factory=dict)

    def get(self, kind, option, enemy) -> float:
        return self.table.get((kind, option, enemy), 0.0)


def build_pools(dd: DDragon, rng: random.Random) -> Pools:
    champs = {r: [] for r in ROLES}
    for key, c in sorted(dd.champions.items()):
        tags = c.get("tags") or []
        first = tags[0] if tags else ""
        if "Marksman" in tags:
            role = "BOTTOM"
        elif first == "Support":
            role = "UTILITY"
        elif first in ("Mage", "Assassin"):
            role = "MIDDLE"
        else:
            role = "JUNGLE" if key % 2 == 0 else "TOP"
        champs[role].append(key)
    allc = sorted(dd.champions)
    for r in ROLES:  # every role needs enough champions for 2 teams
        while len(champs[r]) < 12:
            champs[r].append(rng.choice(allc))
    champ_weights = {}
    for r in ROLES:  # a few popular champions per role, like real ranked games
        rng.shuffle(champs[r])
        champ_weights[r] = [1.0 / (i + 1) ** 0.9 for i in range(len(champs[r]))]
    legend = dd.legendary_ids()
    items = {}
    for r in ROLES:
        want = ROLE_ITEM_TAGS[r]
        pool = [i for i in legend if want & set(dd.raw_items.get(i, {}).get("tags", []))]
        rng.shuffle(pool)
        pool = pool[:14]
        if len(pool) < 8:
            extra = [i for i in legend if i not in pool]
            rng.shuffle(extra)
            pool += extra[:8 - len(pool)]
        items[r] = pool
    boots_all = [b for b in dd.boots_ids() if dd.raw_items.get(b, {}).get("gold", {}).get("purchasable")]
    boots = {r: [b for b in ROLE_BOOTS[r] if b in boots_all] or boots_all[:2] for r in ROLES}
    starters = {}
    for r in ROLES:
        opts = [[i for i in s if i in dd.items] for s in STARTERS[r]]
        opts = [s for s in opts if s]
        starters[r] = opts or [[2003]]
    trees = [t for t in dd.rune_trees if len(t.get("slots", [])) >= 4]
    return Pools(champs, champ_weights, items, boots, starters, trees)


def _runes(rng, pools: Pools, role: str):
    trees = pools.trees
    t1 = trees[ROLES.index(role) % len(trees)] if rng.random() < 0.6 else rng.choice(trees)
    t2 = rng.choice([t for t in trees if t["id"] != t1["id"]])
    primary = [rng.choice(t1["slots"][i]["runes"])["id"] for i in range(4)]
    rows = rng.sample([1, 2, 3], 2)
    secondary = [rng.choice(t2["slots"][i]["runes"])["id"] for i in sorted(rows)]
    shards = [rng.choice(row) for row in SHARDS]
    return t1["id"], t2["id"], primary, secondary, shards


def make_game(rng: random.Random, dd: DDragon, pools: Pools, gid: int, effects: Effects | None = None,
              focus: Focus | None = None, version: str = "16.23.734.5025", created_ms: int = 1_764_000_000_000):
    effects = effects or Effects()
    match_id = f"EUW1_{gid}"
    used = set()
    players = []
    for team in (100, 200):
        for role in ROLES:
            champ = None
            if focus and team == 100 and role == focus.role and rng.random() < focus.rate:
                champ = focus.champ
            if focus and focus.enemy and team == 200 and role == focus.role and rng.random() < focus.enemy_rate:
                champ = focus.enemy
            while champ is None or champ in used:
                champ = rng.choices(pools.champs[role], weights=pools.champ_weights[role])[0]
            used.add(champ)
            players.append({"team": team, "role": role, "champ": champ, "skill": rng.gauss(0, 1)})
    if focus and rng.random() < 0.5:  # put the focus champion on red side half the time
        for p in players:
            p["team"] = 300 - p["team"]
        players.sort(key=lambda p: (p["team"], ROLES.index(p["role"])))

    for pid, p in enumerate(players, start=1):
        p["pid"] = pid
        role = p["role"]
        p["spells"] = [4, rng.choice(SPELLS[role])]
        p["pstyle"], p["sstyle"], p["primary"], p["secondary"], p["shards"] = _runes(rng, pools, role)
        p["starter"] = rng.choice(pools.starters[role])
        pool = list(pools.items[role])
        weights = [1.0 / (1 + i * 0.35) for i in range(len(pool))]
        build = []
        while len(build) < 6 and pool:
            pick = rng.choices(range(len(pool)), weights=weights)[0]
            build.append(pool.pop(pick))
            weights.pop(pick)
        p["build"] = build
        p["boots"] = rng.choice(pools.boots[role]) if pools.boots[role] else None
        p["boots_after"] = 1 if rng.random() < 0.7 else 0
        p["gold"] = 500.0
        p["xp"] = 0.0
        p["spent"] = 0.0
        p["next_item"] = 0
        p["boots_done"] = p["boots"] is None
        p["kills"] = p["deaths"] = p["assists"] = 0

    minutes = rng.randint(21, 38)
    end_ms = minutes * 60_000 + rng.randint(5_000, 55_000)
    frames = []
    counts = {100: {"towers": 0}, 200: {"towers": 0}}
    events_by_frame: list[list[dict]] = [[] for _ in range(minutes + 2)]

    def add_event(ev: dict):
        fi = min(len(events_by_frame) - 1, int(math.ceil(ev["timestamp"] / 60_000)))
        events_by_frame[fi].append(ev)

    # starting items (with an occasional undo)
    for p in players:
        t = rng.randint(3_000, 20_000)
        if rng.random() < 0.08:
            wrong = 1036 if 1036 in dd.items else p["starter"][0]
            add_event({"type": "ITEM_PURCHASED", "timestamp": t, "participantId": p["pid"], "itemId": wrong})
            add_event({"type": "ITEM_UNDO", "timestamp": t + 900, "participantId": p["pid"],
                       "beforeId": wrong, "afterId": 0, "goldGain": 350})
            t += 1500
        for it in p["starter"]:
            add_event({"type": "ITEM_PURCHASED", "timestamp": t, "participantId": p["pid"], "itemId": it})
            t += rng.randint(150, 600)
            p["spent"] += dd.item_gold(it)
        add_event({"type": "ITEM_PURCHASED", "timestamp": rng.randint(1_000, 3_000),
                   "participantId": p["pid"], "itemId": 3340})

    team_of = {p["pid"]: p["team"] for p in players}
    for m in range(minutes + 1):
        ts = 0 if m == 0 else m * 60_000 + rng.randint(5, 40)
        if m > 0:
            for p in players:
                income = ROLE_GOLD[p["role"]] + 18 * p["skill"] + rng.gauss(0, 70)
                if effects.table:
                    income += GOLD_PER_EFFECT_MIN * _effect_now(effects, p, players, m)
                p["gold"] += max(100.0, income)
                p["xp"] += max(200.0, 420 + 30 * p["skill"] + rng.gauss(0, 40))
            gold_team = {t: sum(p["gold"] for p in players if p["team"] == t) for t in (100, 200)}
            diff = (gold_team[100] - gold_team[200]) / 1000
            for _ in range(rng.choice([0, 1, 1, 2, 3])):  # kills
                k_team = 100 if rng.random() < 1 / (1 + math.exp(-0.35 * diff)) else 200
                killer = rng.choice([p for p in players if p["team"] == k_team])
                victim = rng.choice([p for p in players if p["team"] != k_team])
                killer["gold"] += 300
                killer["kills"] += 1
                victim["deaths"] += 1
                add_event({"type": "CHAMPION_KILL", "timestamp": ts - rng.randint(1_000, 50_000),
                           "killerId": killer["pid"], "victimId": victim["pid"],
                           "assistingParticipantIds": []})
            if m >= 12:
                for t in (100, 200):
                    lead = diff if t == 100 else -diff
                    if counts[t]["towers"] < 11 and rng.random() < 0.12 + 0.06 * max(0.0, lead):
                        counts[t]["towers"] += 1
                        for p in players:
                            if p["team"] == t:
                                p["gold"] += 50
                        add_event({"type": "BUILDING_KILL", "timestamp": ts - rng.randint(1_000, 50_000),
                                   "buildingType": "TOWER_BUILDING", "teamId": 300 - t, "killerId": 0})
            if m in (6, 11, 16, 21, 26, 31, 36):
                t = 100 if rng.random() < 1 / (1 + math.exp(-0.25 * diff)) else 200
                add_event({"type": "ELITE_MONSTER_KILL", "timestamp": ts - 20_000, "killerTeamId": t,
                           "monsterType": "DRAGON", "monsterSubType": "FIRE_DRAGON", "killerId": 0})
            if m == 7:
                t = 100 if rng.random() < 0.5 else 200
                add_event({"type": "ELITE_MONSTER_KILL", "timestamp": ts - 30_000, "killerTeamId": t,
                           "monsterType": "HORDE", "killerId": 0})
            if m >= 25 and rng.random() < 0.15:
                t = 100 if rng.random() < 1 / (1 + math.exp(-0.3 * diff)) else 200
                add_event({"type": "ELITE_MONSTER_KILL", "timestamp": ts - 10_000, "killerTeamId": t,
                           "monsterType": "BARON_NASHOR", "killerId": 0})
            # purchases
            for p in players:
                for _ in range(3):
                    free = p["gold"] - p["spent"]
                    if not p["boots_done"] and p["next_item"] >= p["boots_after"] and m >= 3:
                        cost = dd.item_gold(p["boots"]) or 1000
                        if free >= cost:
                            add_event({"type": "ITEM_PURCHASED", "participantId": p["pid"], "itemId": p["boots"],
                                       "timestamp": ts - rng.randint(1_000, 40_000)})
                            p["spent"] += cost
                            p["boots_done"] = True
                            continue
                    if p["next_item"] < len(p["build"]):
                        it = p["build"][p["next_item"]]
                        cost = dd.item_gold(it) or 3000
                        if free >= cost:
                            t_buy = ts - rng.randint(1_000, 40_000)
                            comps = [int(c) for c in dd.raw_items.get(it, {}).get("from", []) or [] if str(c).isdigit()]
                            if comps and rng.random() < 0.5:
                                add_event({"type": "ITEM_PURCHASED", "participantId": p["pid"],
                                           "itemId": comps[0], "timestamp": t_buy - 60_000 if t_buy > 70_000 else t_buy - 500})
                                add_event({"type": "ITEM_DESTROYED", "participantId": p["pid"],
                                           "itemId": comps[0], "timestamp": t_buy})
                            add_event({"type": "ITEM_PURCHASED", "participantId": p["pid"], "itemId": it,
                                       "timestamp": t_buy})
                            p["spent"] += cost
                            p["next_item"] += 1
                            continue
                    break
        if m == minutes:
            ts = end_ms
        pframes = {}
        for p in players:
            pframes[str(p["pid"])] = {
                "participantId": p["pid"], "totalGold": int(p["gold"]),
                "currentGold": int(max(0, p["gold"] - p["spent"])), "xp": int(p["xp"]),
                "level": min(18, 1 + int(p["xp"] // 1100)), "minionsKilled": m * 7,
                "jungleMinionsKilled": m * 5 if p["role"] == "JUNGLE" else 0,
            }
        frames.append({"timestamp": ts, "participantFrames": pframes, "events": []})

    # winner: final gold lead (which includes the planted effects) + noise
    gold_team = {t: sum(p["gold"] for p in players if p["team"] == t) for t in (100, 200)}
    logit = 0.00022 * (gold_team[100] - gold_team[200]) + rng.gauss(0, 0.6)
    p100 = 1 / (1 + math.exp(-logit))
    winner = 100 if rng.random() < p100 else 200

    for i, evs in enumerate(events_by_frame[:len(frames)]):
        frames[i]["events"] = sorted(evs, key=lambda e: e["timestamp"])
    frames[-1]["events"].append({"type": "GAME_END", "timestamp": end_ms, "winningTeam": winner})

    puuids = [f"synthetic-{gid}-{p['pid']}" for p in players]
    parts = []
    for p, puuid in zip(players, puuids):
        final = p["build"][:p["next_item"]] + ([p["boots"]] if p["boots_done"] and p["boots"] else [])
        final = (final + [0] * 6)[:6]
        part = {
            "participantId": p["pid"], "puuid": puuid, "teamId": p["team"], "championId": p["champ"],
            "championName": dd.champions.get(p["champ"], {}).get("id", str(p["champ"])),
            "teamPosition": p["role"], "individualPosition": p["role"], "win": p["team"] == winner,
            "summoner1Id": p["spells"][0], "summoner2Id": p["spells"][1],
            "kills": p["kills"], "deaths": p["deaths"], "assists": p["assists"],
            "goldEarned": int(p["gold"]), "gameEndedInEarlySurrender": False,
            "perks": {"statPerks": {"offense": p["shards"][0], "flex": p["shards"][1], "defense": p["shards"][2]},
                      "styles": [{"description": "primaryStyle", "style": p["pstyle"],
                                  "selections": [{"perk": x, "var1": 0, "var2": 0, "var3": 0} for x in p["primary"]]},
                                 {"description": "subStyle", "style": p["sstyle"],
                                  "selections": [{"perk": x, "var1": 0, "var2": 0, "var3": 0} for x in p["secondary"]]}]},
        }
        for k in range(6):
            part[f"item{k}"] = final[k]
        part["item6"] = 3340
        parts.append(part)
    match = {
        "metadata": {"dataVersion": "2", "matchId": match_id, "participants": puuids},
        "info": {"endOfGameResult": "GameComplete", "gameCreation": created_ms + gid * 1000,
                 "gameDuration": end_ms // 1000, "gameId": gid, "gameMode": "CLASSIC",
                 "gameType": "MATCHED_GAME", "gameVersion": version, "mapId": 11,
                 "platformId": "EUW1", "queueId": 420, "participants": parts,
                 "teams": [{"teamId": 100, "win": winner == 100}, {"teamId": 200, "win": winner == 200}]},
    }
    timeline = {
        "metadata": {"dataVersion": "2", "matchId": match_id, "participants": puuids},
        "info": {"frameInterval": 60000, "frames": frames, "gameId": gid,
                 "participants": [{"participantId": i + 1, "puuid": u} for i, u in enumerate(puuids)]},
    }
    return match, timeline


def _effect_now(effects: Effects, p: dict, players: list, minute: int) -> float:
    """Sum of the planted effects that apply to player p during this minute."""
    total = 0.0
    spells = ",".join(map(str, sorted(p["spells"])))
    held = p["build"][:p["next_item"]]
    for q in players:
        if q["team"] == p["team"]:
            continue
        e = q["champ"]
        for it in held:
            total += effects.get("item", it, e)
        if minute <= 14:
            total += effects.get("keystone", p["primary"][0], e)
            total += effects.get("spells", spells, e)
        if p["boots_done"] and p["boots"]:
            total += effects.get("boots", p["boots"], e)
    return total


def random_effects(rng: random.Random, dd: DDragon, pools: Pools, n: int = 3000, sd: float = 0.5) -> Effects:
    """Random item-vs-champion effects so the demo shows varied numbers."""
    eff = Effects()
    allc = sorted(dd.champions)
    for _ in range(n):
        role = rng.choice(ROLES)
        if not pools.items[role]:
            continue
        eff.table[("item", rng.choice(pools.items[role]), rng.choice(allc))] = rng.gauss(0, sd)
    return eff
