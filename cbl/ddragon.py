"""Data Dragon: Riot's static data (champions, items, runes, summoner spells) and icons.

Files are downloaded once per patch into data/ddragon/<version>/ and reused.
This module also classifies items: which ones are completed "legendary" items, which
are boots (and their tier-2 base), which are starters, etc.
"""
from __future__ import annotations

import json
import urllib.request
from pathlib import Path

CDN = "https://ddragon.leagueoflegends.com"
FILES = ["item", "champion", "runesReforged", "summoner"]

# Stat shards are not in runesReforged.json.
SHARDS = {
    5001: "Health Scaling", 5002: "Armor", 5003: "Magic Resist", 5005: "Attack Speed",
    5007: "Ability Haste", 5008: "Adaptive Force", 5010: "Move Speed", 5011: "Health",
    5013: "Tenacity and Slow Resist",
}
BASIC_BOOTS = 1001
CHAMP_TYPES = ["Assassin", "Fighter", "Mage", "Marksman", "Support", "Tank", "AP"]
LEGENDARY_MIN_GOLD = 1000


def _fetch_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "comp-build-lab/0.1"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def latest_version() -> str:
    return _fetch_json(f"{CDN}/api/versions.json")[0]


def download(version: str, dest: Path, lang: str = "en_US") -> Path:
    folder = dest / version
    folder.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        target = folder / f"{name}.json"
        if not target.exists():
            data = _fetch_json(f"{CDN}/cdn/{version}/data/{lang}/{name}.json")
            target.write_text(json.dumps(data), encoding="utf-8")
    return folder


def ensure(dest: Path, version: str | None = None, offline_ok: bool = True) -> Path:
    """Return a folder with the Data Dragon files, downloading the latest if needed."""
    dest.mkdir(parents=True, exist_ok=True)
    try:
        version = version or latest_version()
        return download(version, dest)
    except Exception:
        if not offline_ok:
            raise
        cached = sorted((p for p in dest.iterdir() if (p / "item.json").exists()),
                        key=lambda p: [int(x) if x.isdigit() else 0 for x in p.name.split(".")])
        if cached:
            return cached[-1]
        raise RuntimeError(
            "Could not download Data Dragon (champion and item data). Check your internet "
            "connection and try again.")


class DDragon:
    def __init__(self, folder: Path):
        folder = Path(folder)
        self.folder = folder
        load = lambda n: json.loads((folder / f"{n}.json").read_text(encoding="utf-8"))
        item_json = load("item")
        champ_json = load("champion")
        self.version = item_json.get("version") or folder.name
        self.raw_items: dict[int, dict] = {}
        for key, val in item_json["data"].items():
            try:
                self.raw_items[int(key)] = val
            except ValueError:
                continue

        # champions: numeric key -> info
        self.champions: dict[int, dict] = {}
        self.champ_key_by_id: dict[str, int] = {}
        self.champ_key_by_name: dict[str, int] = {}
        for cid, c in champ_json["data"].items():
            key = int(c["key"])
            info = c.get("info") or {}
            self.champions[key] = {"key": key, "id": c["id"], "name": c["name"],
                                   "image": c["image"]["full"], "tags": c.get("tags", []),
                                   "ap": bool(info) and info.get("magic", 0) > info.get("attack", 0)}
            self.champ_key_by_id[c["id"].lower()] = key
            self.champ_key_by_name[c["name"].lower()] = key

        # runes
        self.rune_trees = load("runesReforged")
        self.runes: dict[int, dict] = {}
        self.trees: dict[int, dict] = {}
        for tree in self.rune_trees:
            self.trees[tree["id"]] = {"id": tree["id"], "name": tree["name"], "icon": tree["icon"]}
            for row, slot in enumerate(tree["slots"]):
                for r in slot["runes"]:
                    self.runes[r["id"]] = {"id": r["id"], "name": r["name"], "icon": r["icon"],
                                           "tree": tree["id"], "row": row,
                                           "short": r.get("shortDesc", "")}

        # summoner spells
        self.spells: dict[int, dict] = {}
        for sid, s in load("summoner")["data"].items():
            try:
                key = int(s["key"])
            except ValueError:
                continue
            self.spells[key] = {"key": key, "id": s["id"], "name": s["name"],
                                "image": s["image"]["full"],
                                "classic": "CLASSIC" in s.get("modes", [])}

        self._classify_items()

    # -- items ------------------------------------------------------------------------
    def _sr(self, item: dict) -> bool:
        return bool(item.get("maps", {}).get("11", False))

    def _purchasable(self, item: dict) -> bool:
        return bool(item.get("gold", {}).get("purchasable", False)) and item.get("inStore", True) is not False

    def _is_boots_raw(self, iid: int, depth: int = 0) -> bool:
        item = self.raw_items.get(iid)
        if not item or depth > 6:
            return False
        if "Boots" in item.get("tags", []):
            return True
        return any(self._is_boots_raw(int(f), depth + 1) for f in item.get("from", []) or []
                   if str(f).isdigit())

    def _boots_base(self, iid: int) -> int | None:
        """Tier-2 boots an item belongs to (tier 3 -> its tier 2). None if not boots.

        Only Summoner's Rift items count, and the chain must reach an item built from
        basic Boots (1001); rune/quest placeholders like "Slightly Magical Footwear" don't.
        """
        if iid == BASIC_BOOTS or iid >= 10000 or not self._is_boots_raw(iid):
            return None
        if not self._sr(self.raw_items.get(iid, {})):
            return None
        cur = iid
        for _ in range(6):
            item = self.raw_items.get(cur, {})
            parents = [int(f) for f in item.get("from", []) or [] if str(f).isdigit()]
            if BASIC_BOOTS in parents:
                return cur
            boot_parents = [p for p in parents if self._is_boots_raw(p)]
            if not boot_parents:
                return None
            cur = boot_parents[0]
        return None

    def _classify_items(self) -> None:
        self.items: dict[int, dict] = {}
        for iid, it in self.raw_items.items():
            tags = it.get("tags", [])
            gold = it.get("gold", {}).get("total", 0)
            boots_base = self._boots_base(iid)
            into_purchasable = [
                int(x) for x in it.get("into", []) or []
                if str(x).isdigit() and int(x) < 10000 and int(x) in self.raw_items
                and self._purchasable(self.raw_items[int(x)]) and self._sr(self.raw_items[int(x)])
            ]
            special = it.get("specialRecipe")
            legendary = (
                iid < 10000 and self._sr(it) and self._purchasable(it) and boots_base is None
                and iid != BASIC_BOOTS and "Consumable" not in tags and "Trinket" not in tags
                and gold >= LEGENDARY_MIN_GOLD and not into_purchasable
                and not it.get("requiredAlly") and not it.get("requiredChampion")
            )
            self.items[iid] = {
                "id": iid, "name": it.get("name", str(iid)), "gold": gold,
                "legendary": legendary, "boots": boots_base,
                "trinket": "Trinket" in tags, "consumable": "Consumable" in tags or bool(it.get("consumed")),
                "special": int(special) if special else None,
                "image": it.get("image", {}).get("full", f"{iid}.png"),
            }

    def canonical(self, iid: int) -> int:
        """Map transformed items to what was bought (Muramana -> Manamune)."""
        info = self.items.get(iid)
        if info and info["special"] and info["special"] in self.items:
            return info["special"]
        return iid

    def is_legendary(self, iid: int) -> bool:
        info = self.items.get(self.canonical(iid))
        return bool(info and info["legendary"])

    def boots_base(self, iid: int) -> int | None:
        info = self.items.get(iid)
        return info["boots"] if info else None

    def is_trinket(self, iid: int) -> bool:
        info = self.items.get(iid)
        return bool(info and info["trinket"])

    def item_name(self, iid: int) -> str:
        info = self.items.get(iid)
        return info["name"] if info else f"Item {iid}"

    def item_gold(self, iid: int) -> int:
        info = self.items.get(iid)
        return int(info["gold"]) if info else 0

    def legendary_ids(self) -> list[int]:
        return sorted(i for i, v in self.items.items() if v["legendary"])

    def boots_ids(self) -> list[int]:
        return sorted({v["boots"] for v in self.items.values() if v["boots"]})

    # -- champions ----------------------------------------------------------------------
    def champ_types(self, key: int) -> list[str]:
        """Riot's class tags (Assassin, Fighter, Mage, Marksman, Support, Tank) plus "AP" for
        champions that deal mostly magic damage. Used to learn matchups by enemy type."""
        c = self.champions.get(int(key))
        if not c:
            return []
        return [t for t in c["tags"] if t in CHAMP_TYPES] + (["AP"] if c.get("ap") else [])

    def champ_name(self, key: int) -> str:
        c = self.champions.get(key)
        return c["name"] if c else f"Champion {key}"

    def champ_key_from_live(self, raw_name: str = "", display_name: str = "") -> int | None:
        """Live Client gives 'game_character_displayname_MonkeyKing' and a localized name."""
        if raw_name:
            suffix = raw_name.split("game_character_displayname_")[-1].strip().lower()
            if suffix in self.champ_key_by_id:
                return self.champ_key_by_id[suffix]
        if display_name:
            key = self.champ_key_by_name.get(display_name.strip().lower())
            if key:
                return key
            return self.champ_key_by_id.get(display_name.replace(" ", "").replace("'", "").lower())
        return None

    def shard_name(self, sid: int) -> str:
        return SHARDS.get(sid, f"Shard {sid}")

    # -- for the web UI -----------------------------------------------------------------
    def meta(self) -> dict:
        return {
            "version": self.version,
            "champions": sorted(self.champions.values(), key=lambda c: c["name"]),
            "items": {i: {"name": v["name"], "gold": v["gold"], "image": v["image"],
                          "legendary": v["legendary"], "boots": v["boots"]}
                      for i, v in self.items.items()
                      if v["legendary"] or v["boots"] or v["gold"] < 1000},
            "runes": self.runes,
            "trees": self.trees,
            "shards": SHARDS,
            "spells": {k: v for k, v in self.spells.items() if v["classic"]},
        }
