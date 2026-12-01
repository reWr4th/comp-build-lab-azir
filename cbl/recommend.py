"""Turn the stats files into recommendations for one game.

score(option) = base(option) [or path(option | first item)]
                + sum over enemies of weight(enemy) * dev(option, enemy, state(enemy))

Phase 1 (runes, spells, starter, first item, boots): your laner weighs 2, others 1.
Phase 2 (items in game): weights come from the tower position, states from the pills.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from .ddragon import DDragon

POSITION_WEIGHTS = [1.6, 1.25, 1.0, 0.75, 0.4]
LANER_WEIGHT = 2.0
STATES = {"behind": 0, "even": 1, "fed": 2}
STATE_LABEL = {0: "behind", 1: "even", 2: "fed"}
N_ALTS = 2
MAX_ITEMS = 6


def confidence(n: int) -> str:
    return "high" if n >= 1000 else "medium" if n >= 300 else "low"


class Recommender:
    def __init__(self, stats_dir: Path, dd: DDragon, db_path: Path | None = None):
        self.stats_dir = Path(stats_dir)
        self.dd = dd
        self.db_path = Path(db_path) if db_path else None
        self._cache: dict[str, tuple[float, dict]] = {}

    def games_against_any(self, champ: int, role: str, enemies: list[int]) -> int | None:
        """Games (from the last build) with at least one of `enemies` on the enemy team.
        Needs the database; returns None without it (e.g. when only the stats were shared)."""
        if not self.db_path or not self.db_path.exists() or not enemies:
            return None
        try:
            con = sqlite3.connect(f"file:{self.db_path.as_posix()}?mode=ro", uri=True, timeout=5)
            try:
                cond = " OR ".join(["(',' || enemies || ',') LIKE ?"] * len(enemies))
                row = con.execute(f"SELECT COUNT(*) FROM derived WHERE champ = ? AND role = ? AND ({cond})",
                                  (int(champ), role, *[f"%,{int(e)},%" for e in enemies])).fetchone()
                return int(row[0])
            finally:
                con.close()
        except sqlite3.Error:
            return None

    # -- loading ---------------------------------------------------------------------
    def _load(self, name: str):
        path = self.stats_dir / name
        if not path.exists():
            return None
        mtime = path.stat().st_mtime
        hit = self._cache.get(name)
        if hit and hit[0] == mtime:
            return hit[1]
        data = json.loads(path.read_text(encoding="utf-8"))
        self._cache[name] = (mtime, data)
        return data

    def index(self) -> dict:
        return self._load("index.json") or {"coverage": {}, "files": {}, "patches": [], "games": 0}

    def stats(self, champ: int, role: str):
        return self._load(f"{int(champ)}_{role}.json")

    # -- scoring ---------------------------------------------------------------------
    def _score(self, opt_id, base: float, n: int, pick: float, dev: dict | None,
               devs: dict | None, enemies: list[dict], name: str, extra: dict | None = None,
               tdev: dict | None = None) -> dict:
        total = base
        reasons = []
        for e in enemies:
            key = str(e["champ"])
            w = e["weight"]
            state = e.get("state")
            d = 0.0
            if state is not None and devs and key in devs:
                d = devs[key][state]
            elif dev:
                d = dev.get(key, 0.0)
            if tdev:
                # what this enemy's types (assassin, tank, AP...) say, learned from all
                # champions of those types; the champion's own effect (above) comes on top
                for t in self.dd.champ_types(e["champ"]):
                    d += tdev.get(t, 0.0)
                    if state == 2:
                        d += tdev.get(f"{t}:fed", 0.0)
                    elif state == 0:
                        d += tdev.get(f"{t}:behind", 0.0)
            c = w * d
            total += c
            if abs(c) >= 0.002:
                reasons.append({"champ": e["champ"], "name": self.dd.champ_name(e["champ"]),
                                "delta": round(c, 4),
                                "state": STATE_LABEL.get(state) if state is not None else None,
                                "laner": bool(e.get("laner"))})
        reasons.sort(key=lambda r: -abs(r["delta"]))
        out = {"id": opt_id, "name": name, "score": round(total, 4), "base": round(base, 4),
               "n": n, "pick": pick, "confidence": confidence(n), "reasons": reasons[:3]}
        if extra:
            out.update(extra)
        return out

    def _rank(self, dec: dict | None, enemies, namer, use_dev=True, limit=1 + N_ALTS) -> list[dict]:
        if not dec:
            return []
        scored = [self._score(o["id"], o["base"], o["n"], o["pick"],
                              o.get("dev") if use_dev else None, None,
                              enemies if use_dev else [], namer(o["id"]),
                              tdev=o.get("tdev") if use_dev else None)
                  for o in dec.get("options", [])]
        scored.sort(key=lambda s: -s["score"])
        return scored[:limit]

    # -- names -----------------------------------------------------------------------
    def _rune_name(self, rid) -> str:
        r = self.dd.runes.get(int(rid))
        return r["name"] if r else str(rid)

    def _tree_name(self, tid) -> str:
        t = self.dd.trees.get(int(tid))
        return t["name"] if t else str(tid)

    def _spells_name(self, key: str) -> str:
        names = []
        for s in str(key).split(","):
            sp = self.dd.spells.get(int(s)) if s.strip().isdigit() else None
            names.append(sp["name"] if sp else s)
        return " + ".join(names)

    def _starter_name(self, key: str) -> str:
        if key == "none" or not key:
            return "Nothing"
        counts: dict[int, int] = {}
        for s in str(key).split(","):
            if s.isdigit():
                counts[int(s)] = counts.get(int(s), 0) + 1
        return " + ".join(f"{c}x {self.dd.item_name(i)}" if c > 1 else self.dd.item_name(i)
                          for i, c in counts.items())

    def _boots_name(self, bid) -> str:
        return "No boots" if int(bid) == 0 else self.dd.item_name(int(bid))

    # -- main ------------------------------------------------------------------------
    def recommend(self, req: dict) -> dict:
        champ = int(req["champ"])
        role = str(req["role"]).upper()
        st = self.stats(champ, role)
        if not st:
            cov = self.index().get("coverage", {}).get(str(champ), {})
            return {"ok": False, "champ": champ, "role": role, "games_available": cov.get(role, 0),
                    "coverage": cov,
                    "message": f"Not enough data yet for {self.dd.champ_name(champ)} {role.title()} "
                               f"({cov.get(role, 0)} games; the build step needs "
                               f"{self.index().get('min_games', 150)}). Keep the crawler running and "
                               f"run the build again."}

        raw_enemies = [e for e in req.get("enemies", []) if e.get("champ")]
        pre = [{"champ": int(e["champ"]), "laner": bool(e.get("laner")),
                "weight": LANER_WEIGHT if e.get("laner") else 1.0, "state": None}
               for e in raw_enemies]
        tower = []
        for i, e in enumerate(raw_enemies):
            w = POSITION_WEIGHTS[i] if i < len(POSITION_WEIGHTS) else POSITION_WEIGHTS[-1]
            tower.append({"champ": int(e["champ"]), "laner": bool(e.get("laner")), "weight": w,
                          "state": STATES.get(str(e.get("state", "even")).lower(), 1)})

        enemy_games = st.get("enemy_games", {})
        support = {"enemy_games": {str(e["champ"]): int(enemy_games.get(str(e["champ"]), 0)) for e in pre},
                   "any": self.games_against_any(champ, role, [e["champ"] for e in pre])}
        phase1 = self._phase1(st, pre)
        bought = [int(x) for x in req.get("bought", []) if x]
        boots_bought = int(req["boots_bought"]) if req.get("boots_bought") else None
        build = self._build(st, tower, pre, bought, boots_bought, phase1, role)
        picks = [o for k in ("keystone", "spells", "starter", "first_item", "boots") for o in phase1.get(k, [])[:1]]
        picks += [s["pick"] for s in build["slots"] if not s.get("bought")]
        support["active"] = any(o.get("reasons") for o in picks)
        return {"ok": True, "champ": champ, "role": role, "games": st["games"],
                "winrate": st["winrate"], "patches": st["patches"], "support": support,
                "phase1": phase1, "build": build}

    def _phase1(self, st: dict, enemies: list[dict]) -> dict:
        keystones = self._rank(st.get("keystone"), enemies, self._rune_name)
        runes = {}
        if keystones:
            K = str(keystones[0]["id"])
            per = st.get("runes", {}).get(K, {})
            sstyles = self._rank(per.get("sstyle"), enemies, self._tree_name)
            primary = [self._rank(row, [], self._rune_name, use_dev=False) for row in per.get("rows", [])]
            secondary = []
            if sstyles:
                sec = per.get("secondary", {}).get(str(sstyles[0]["id"]))
                secondary = self._rank(sec, [], lambda k: " + ".join(
                    self._rune_name(x) for x in str(k).split(",")), use_dev=False)
            shards = [self._rank(row, [], self.dd.shard_name, use_dev=False) for row in st.get("shards", [])]
            runes = {"keystone": keystones[0]["id"], "tree": self.dd.runes.get(int(K), {}).get("tree"),
                     "primary": primary, "sstyle": sstyles, "secondary": secondary, "shards": shards}
        first = self._rank_items(st, 1, enemies, chosen=[], first=None)
        boots = self._rank(st.get("boots"), enemies, self._boots_name)
        after = st.get("boots_after", {})
        boots_after = int(max(after, key=lambda k: after[k])) if after else 1
        return {"keystone": keystones, "runes": runes,
                "spells": self._rank(st.get("spells"), enemies, self._spells_name),
                "starter": self._rank(st.get("starter"), enemies, self._starter_name),
                "first_item": first, "boots": boots, "boots_after": boots_after}

    def _rank_items(self, st: dict, slot: int, enemies: list[dict], chosen: list[int],
                    first: int | None) -> list[dict]:
        items = st.get("items", {})
        groups = items.get("groups", {})
        g = str(min(slot, 4))
        excl = {tuple(p) for p in items.get("exclusive", [])}
        blocked = set(chosen)
        for a, b in excl:
            if a in chosen:
                blocked.add(b)
            if b in chosen:
                blocked.add(a)
        options = {k: v for k, v in groups.get(g, {}).get("options", {}).items()
                   if int(k) not in blocked}
        if len(options) < 1 + N_ALTS:  # thin data for this slot: borrow from the other slots
            for gg in ("4", "3", "2", "1"):
                for k, v in groups.get(gg, {}).get("options", {}).items():
                    if int(k) not in blocked:
                        options.setdefault(k, v)
        path = groups.get(g, {}).get("path", {}).get(str(first), {}) if first else {}
        dev = items.get("dev", {})
        devs = items.get("devs", {})
        tdev = items.get("tdev", {})
        scored = []
        for k, o in options.items():
            iid = int(k)
            base = path.get(k, o["base"])
            scored.append(self._score(iid, base, o["n"], o["pick"], dev.get(k), devs.get(k),
                                      enemies, self.dd.item_name(iid),
                                      {"path": k in path}, tdev=tdev.get(k)))
        scored.sort(key=lambda s: -s["score"])
        return scored[:1 + N_ALTS]

    def _build(self, st, tower, pre, bought, boots_bought, phase1, role) -> dict:
        slots = []
        chosen: list[int] = []
        for i, iid in enumerate(bought[:MAX_ITEMS]):
            slots.append({"slot": i + 1, "bought": True,
                          "pick": {"id": iid, "name": self.dd.item_name(iid)}, "alts": []})
            chosen.append(iid)
        if not chosen and phase1["first_item"]:
            # item 1 comes from phase 1 (decided before anyone is fed)
            top = phase1["first_item"]
            slots.append({"slot": 1, "bought": False, "pick": top[0], "alts": top[1:]})
            chosen.append(top[0]["id"])
        first = chosen[0] if chosen else None
        for slot in range(len(chosen) + 1, MAX_ITEMS + 1):
            ranked = self._rank_items(st, slot, tower, chosen, first)
            if not ranked:
                break
            slots.append({"slot": slot, "bought": False, "pick": ranked[0], "alts": ranked[1:]})
            chosen.append(ranked[0]["id"])
            if first is None:
                first = ranked[0]["id"]

        if boots_bought:
            boots = {"bought": True, "pick": {"id": boots_bought, "name": self._boots_name(boots_bought)},
                     "alts": []}
        elif phase1["boots"]:
            boots = {"bought": False, "pick": phase1["boots"][0], "alts": phase1["boots"][1:]}
        else:
            boots = None
        if role == "BOTTOM":
            note = ("Bot lane: finishing the role quest moves boots to the role-quest slot, "
                    "so you can carry boots + 6 items.")
        else:
            note = "Boots + items 1-5 fill your inventory. Item 6 replaces boots late game, or is your 6th item if you skip boots."
        return {"slots": slots, "boots": boots, "boots_after": phase1["boots_after"], "note": note}
