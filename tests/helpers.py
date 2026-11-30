"""Test helpers: a small invented Data Dragon set (no Riot data needed to run the tests)."""
from __future__ import annotations

import json
import random
import tempfile
from pathlib import Path

from cbl import db as dbm
from cbl.ddragon import DDragon
from cbl.parse import PARSER_VERSION, SkipMatch, parse
from cbl.synth import Effects, Focus, build_pools, make_game

ROLE_TAGS = [["Fighter"], ["Tank"], ["Mage"], ["Marksman"], ["Support"]]


def _item(name, total, tags=(), frm=(), into=(), purchasable=True, sr=True, **extra):
    d = {"name": name, "gold": {"base": total, "total": total, "purchasable": purchasable, "sell": 0},
         "tags": list(tags), "maps": {"11": sr, "12": True}, "image": {"full": "x.png"}}
    if frm:
        d["from"] = [str(x) for x in frm]
    if into:
        d["into"] = [str(x) for x in into]
    d.update(extra)
    return d


def fake_ddragon_dir() -> Path:
    folder = Path(tempfile.mkdtemp(prefix="cbl-dd-")) / "99.1.1"
    folder.mkdir(parents=True)
    items = {
        "1001": _item("Boots", 300, ["Boots"], into=[3020, 3006, 3047, 3111, 3158]),
        "3020": _item("Sorcerer's Shoes", 1100, ["Boots"], frm=[1001], into=[3175]),
        "3175": _item("Spellslinger's Shoes", 1600, [], frm=[3020]),
        "3006": _item("Berserker's Greaves", 1100, ["Boots"], frm=[1001]),
        "3047": _item("Plated Steelcaps", 1200, ["Boots"], frm=[1001]),
        "3111": _item("Mercury's Treads", 1250, ["Boots"], frm=[1001]),
        "3158": _item("Ionian Boots of Lucidity", 900, ["Boots"], frm=[1001]),
        "2422": _item("Slightly Magical Footwear", 300, ["Boots"], purchasable=False),
        "1052": _item("Amplifying Tome", 400, ["SpellDamage"], into=[6000, 6001]),
        "1036": _item("Long Sword", 350, ["Damage"], into=[6010]),
        "1056": _item("Doran's Ring", 400, ["SpellDamage", "Lane"]),
        "1054": _item("Doran's Shield", 450, ["Health", "Lane"]),
        "1055": _item("Doran's Blade", 450, ["Damage", "Lane"]),
        "1083": _item("Cull", 450, ["Damage", "Lane"]),
        "1101": _item("Scorchclaw Pup", 450, ["Jungle"]),
        "1102": _item("Gustwalker Hatchling", 450, ["Jungle"]),
        "1103": _item("Mosstomper Seedling", 450, ["Jungle"]),
        "3865": _item("World Atlas", 400, ["Lane", "ManaRegen"]),
        "2003": _item("Health Potion", 50, ["Consumable", "HealthRegen"], consumed=True),
        "3340": _item("Stealth Ward", 0, ["Trinket", "Vision"]),
        "1082": _item("Dark Seal", 350, ["SpellDamage", "Lane"], into=[3041]),
        "3041": _item("Mejai's Soulstealer", 1500, ["SpellDamage"], frm=[1082]),
        "3070": _item("Tear of the Goddess", 400, ["Mana"], into=[3004]),
        "3004": _item("Manamune", 2900, ["Damage", "Mana"], frm=[3070, 1036]),
        "3042": _item("Muramana", 2900, ["Damage", "Mana"], purchasable=False, specialRecipe=3004, inStore=False),
        "7777": _item("Ornn Upgrade", 4000, ["Damage"], purchasable=False, requiredAlly="Ornn"),
        "223006": _item("Arena Greaves", 1100, ["Boots"], frm=[1001], sr=False),
    }
    tags_by_role = {"MIDDLE": ["SpellDamage"], "TOP": ["Health", "Armor"], "JUNGLE": ["Damage", "Health"],
                    "BOTTOM": ["CriticalStrike", "AttackSpeed"], "UTILITY": ["ManaRegen", "Aura"]}
    iid = 6000
    for role, tags in tags_by_role.items():
        for k in range(10):
            items[str(iid)] = _item(f"{role.title()} Item {k}", 2600 + 100 * (k % 5), tags, frm=[1052])
            iid += 1
    champs = {}
    for key in range(1, 41):
        cid = f"Champ{key}"
        champs[cid] = {"id": cid, "key": str(key), "name": f"Champion {key}", "image": {"full": f"{cid}.png"},
                       "tags": ROLE_TAGS[key % 5]}
    champs["MonkeyKing"] = {"id": "MonkeyKing", "key": "62", "name": "Wukong", "image": {"full": "MonkeyKing.png"},
                            "tags": ["Fighter"]}
    trees = []
    for t, tid in enumerate([8000, 8100, 8200]):
        slots = []
        for row in range(4):
            slots.append({"runes": [{"id": tid + 10 * row + j, "key": f"R{tid}{row}{j}", "icon": f"r/{tid}{row}{j}.png",
                                     "name": f"Rune {tid}-{row}-{j}", "shortDesc": ""} for j in range(3)]})
        trees.append({"id": tid, "key": f"T{tid}", "icon": f"t/{tid}.png", "name": f"Tree {tid}", "slots": slots})
    spells = {}
    for key, sid, name in [(4, "SummonerFlash", "Flash"), (14, "SummonerDot", "Ignite"), (12, "SummonerTeleport", "Teleport"),
                           (11, "SummonerSmite", "Smite"), (7, "SummonerHeal", "Heal"), (21, "SummonerBarrier", "Barrier"),
                           (3, "SummonerExhaust", "Exhaust"), (32, "SummonerSnowball", "Mark")]:
        spells[sid] = {"id": sid, "key": str(key), "name": name, "image": {"full": f"{sid}.png"},
                       "modes": ["ARAM"] if key == 32 else ["CLASSIC", "ARAM"]}
    (folder / "item.json").write_text(json.dumps({"version": "99.1.1", "data": items}))
    (folder / "champion.json").write_text(json.dumps({"version": "99.1.1", "data": champs}))
    (folder / "runesReforged.json").write_text(json.dumps(trees))
    (folder / "summoner.json").write_text(json.dumps({"data": spells}))
    return folder


def fake_ddragon() -> DDragon:
    return DDragon(fake_ddragon_dir())


def fill_db(con, dd: DDragon, n_games: int, seed: int = 3, effects: Effects | None = None,
            focus: Focus | None = None, version: str = "99.1.100.1") -> int:
    rng = random.Random(seed)
    pools = build_pools(dd, rng)
    stored = 0
    for gid in range(1, n_games + 1):
        match, timeline = make_game(rng, dd, pools, gid, effects, focus, version=version)
        try:
            dbm.store_match(con, parse(match, timeline), "EMERALD", PARSER_VERSION)
            stored += 1
        except SkipMatch:
            pass
    con.commit()
    return stored
