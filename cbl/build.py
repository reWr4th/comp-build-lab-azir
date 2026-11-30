"""Build step: win-probability model -> per-player decision records -> stats files.

Run with `python -m cbl build`. It only reads the local database (no Riot API calls),
so it can be re-run any time, e.g. after crawling more games.
"""
from __future__ import annotations

import json
import time
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

from . import db as dbm
from .config import ROLES, Paths, patch_key
from .ddragon import DDragon
from .stats import decision, exclusive_pairs, path_effects
from .winprob import WinProbModel, train

STARTER_WINDOW_S = 90      # purchases in the first 90 s are the starting items
STATE_FED = 1.12           # enemy has >= 12% more gold than their lane opponent
STATE_BEHIND = 0.89        # ... or <= 11% less
STATE_MIN_S = 180          # before 3:00 everyone is "even"
MAX_ITEMS = 6
ROLE_ORDER = {r: i for i, r in enumerate(ROLES)}
STATS_VERSION = 1


def target_patches(con, n: int) -> list[str]:
    rows = con.execute("SELECT patch, COUNT(*) FROM matches GROUP BY patch").fetchall()
    patches = sorted((p for p, _ in rows if p and p != "unknown"), key=patch_key)
    return patches[-n:] if n > 0 else patches


def _in(patches):
    return "(" + ",".join("?" * len(patches)) + ")"


# -- 1. win-probability model ------------------------------------------------------------
def train_wp(con, patches, max_matches: int = 60000, log=print) -> WinProbModel:
    rows = con.execute(
        f"SELECT frames, winner FROM matches WHERE patch IN {_in(patches)} ORDER BY RANDOM() LIMIT ?",
        (*patches, max_matches)).fetchall()
    if len(rows) < 50:
        raise RuntimeError(f"Only {len(rows)} matches in patches {patches}; crawl more first.")
    log(f"Training the win-probability model on {len(rows)} matches...")
    model = train([dbm.unpack_array(f) for f, _ in rows], [w for _, w in rows])
    for m in model.metrics:
        log(f"  minute {m['bucket']:>6}: accuracy {m['accuracy']:.1%}  log-loss {m['logloss']:.3f}"
            f"  (n={m['n_test']})")
    return model


# -- 2. per-player records -------------------------------------------------------------
def enemy_state(ratio: float) -> int:
    if ratio >= STATE_FED:
        return 2
    if ratio <= STATE_BEHIND:
        return 0
    return 1


def derive_match(dd: DDragon, model: WinProbModel, mrow, prows) -> list[tuple]:
    match_id, patch, winner, frames_b, pgold_b, pur_b = mrow
    fr = dbm.unpack_array(frames_b)
    pg = dbm.unpack_array(pgold_b).astype(np.float64)
    pur = dbm.unpack_json(pur_b)
    wp100 = model.predict(fr)
    ts = fr[:, 0]
    nfr = len(ts)

    parts = [dict(zip(("pid", "team", "champ", "role", "win", "spells", "pstyle", "sstyle",
                       "perks", "shards"), r)) for r in prows]
    by_team = defaultdict(list)
    for p in parts:
        by_team[p["team"]].append(p)

    def fidx(t: int) -> int:
        return int(min(max(np.searchsorted(ts, t, side="right") - 1, 0), nfr - 1))

    out = []
    for p in parts:
        team = p["team"]
        enemies = sorted(by_team[200 if team == 100 else 100],
                         key=lambda q: (ROLE_ORDER.get(q["role"], 9), q["pid"]))
        allies = by_team[team]
        ally_by_role = {a["role"]: a for a in allies if a["role"]}
        opp = [ally_by_role.get(e["role"]) if e["role"] else None for e in enemies]

        def wp_team(i: int) -> float:
            return float(wp100[i] if team == 100 else 1.0 - wp100[i])

        def states(i: int) -> str:
            if ts[i] < STATE_MIN_S:
                return "1" * len(enemies)
            ally_avg = np.mean([pg[i, a["pid"] - 1] for a in allies]) if allies else 1.0
            s = []
            for e, o in zip(enemies, opp):
                ge = pg[i, e["pid"] - 1]
                go = pg[i, o["pid"] - 1] if o else ally_avg
                s.append(str(enemy_state(ge / max(go, 1.0))))
            return "".join(s)

        purchases = pur.get(str(p["pid"]), [])
        starter = Counter()
        legend = []
        seen = set()
        boots = boots_t = None
        for item, t in purchases:
            c = dd.canonical(int(item))
            if t < STARTER_WINDOW_S and not dd.is_trinket(c) and dd.item_gold(c) > 0:
                starter[c] += 1
            if boots is None:
                b = dd.boots_base(c)
                if b:
                    boots, boots_t = b, t
            if dd.is_legendary(c) and c not in seen:
                seen.add(c)
                legend.append((c, t))
        legend = legend[:MAX_ITEMS]
        win = int(p["win"])
        items_txt = ";".join(
            f"{c}:{slot}:{win - wp_team(fidx(t)):.4f}:{states(fidx(t))}"
            for slot, (c, t) in enumerate(legend, start=1))
        if boots:
            boots_y = win - wp_team(fidx(boots_t))
            boots_after = sum(1 for _, t in legend if t < boots_t)
        else:
            boots, boots_y, boots_after = 0, win - wp_team(0), -1
        starter_txt = ",".join(str(i) for i in sorted(starter.elements()))
        perks = p["perks"] or ""
        keystone = int(perks.split(",")[0]) if perks else 0
        out.append((match_id, p["pid"], p["champ"], p["role"], patch, win,
                    ",".join(str(e["champ"]) for e in enemies),
                    ",".join(e["role"] for e in enemies),
                    p["spells"], keystone, p["pstyle"], p["sstyle"], perks, p["shards"],
                    starter_txt, int(boots), round(boots_y, 4), int(boots_after),
                    int(legend[0][0]) if legend else 0, items_txt))
    return out


def derive(con, dd: DDragon, model: WinProbModel, patches, log=print, batch: int = 400) -> int:
    con.execute("DELETE FROM derived")
    ids = [r[0] for r in con.execute(
        f"SELECT match_id FROM matches WHERE patch IN {_in(patches)}", patches)]
    log(f"Deriving decision records for {len(ids)} matches...")
    total = 0
    t0 = time.time()
    for start in range(0, len(ids), batch):
        chunk = ids[start:start + batch]
        q = _in(chunk)
        mrows = con.execute(
            f"SELECT match_id, patch, winner, frames, pgold, pur FROM matches WHERE match_id IN {q}",
            chunk).fetchall()
        prow_map = defaultdict(list)
        for r in con.execute(
                f"SELECT match_id, pid, team, champ, role, win, spells, pstyle, sstyle, perks, shards"
                f" FROM participants WHERE match_id IN {q} ORDER BY match_id, pid", chunk):
            prow_map[r[0]].append(r[1:])
        rows = []
        for mrow in mrows:
            prows = prow_map.get(mrow[0], [])
            if len(prows) != 10:
                continue
            try:
                rows.extend(derive_match(dd, model, mrow, prows))
            except Exception as err:  # one broken match must not stop the build
                log(f"  skipped {mrow[0]}: {err}")
        con.executemany(f"INSERT OR REPLACE INTO derived VALUES ({','.join('?' * 20)})", rows)
        con.commit()
        total += len(rows)
        if (start // batch) % 25 == 0 and start:
            log(f"  {start + len(chunk)}/{len(ids)} matches ({time.time() - t0:.0f}s)")
    return total


# -- 3. stats per champion-role ----------------------------------------------------------
def _enemy_matrix(rows, col: int) -> np.ndarray:
    E = np.full((len(rows), 5), -1, dtype=np.int64)
    for i, r in enumerate(rows):
        vals = [int(x) for x in (r[col] or "").split(",") if x]
        E[i, :len(vals[:5])] = vals[:5]
    return E


def aggregate_one(rows, dd: DDragon) -> dict:
    """rows: derived rows of one champion-role (columns as in the derived table)."""
    C = {name: i for i, name in enumerate(
        ("match_id", "pid", "champ", "role", "patch", "win", "enemies", "eroles", "spells",
         "keystone", "pstyle", "sstyle", "perks", "shards", "starter", "boots", "boots_y",
         "boots_after", "first_item", "items"))}
    n = len(rows)
    win = np.array([r[C["win"]] for r in rows], dtype=np.float64)
    E = _enemy_matrix(rows, C["enemies"])
    perks = [[int(x) for x in (r[C["perks"]] or "0,0,0,0,0,0").split(",")] + [0] * 6 for r in rows]
    shards = [[int(x) for x in (r[C["shards"]] or "0,0,0").split(",")] + [0] * 3 for r in rows]

    out = {"version": STATS_VERSION, "champ": rows[0][C["champ"]], "role": rows[0][C["role"]],
           "games": n, "winrate": round(float(win.mean()), 4),
           "patches": sorted({r[C["patch"]] for r in rows}, key=patch_key)}
    # Games with each champion on the enemy team: each enemy's matchup effects come only
    # from these games.
    eg = Counter(int(c) for c in E.ravel() if c >= 0)
    out["enemy_games"] = {str(c): k for c, k in eg.items()}

    # Runes: keystone -> (secondary tree, primary rows, secondary pair); shards.
    keys = [p[0] for p in perks]
    ks = decision(keys, win, E)
    out["keystone"] = ks
    per_keystone = {}
    for opt in ks["options"][:4]:
        K = opt["id"]
        idx = [i for i, k in enumerate(keys) if k == K]
        sub = {"sstyle": decision([rows[i][C["sstyle"]] for i in idx], win[idx], E[idx]),
               "rows": [decision([perks[i][r] for i in idx], win[idx], interactions=False)
                        for r in (1, 2, 3)],
               "secondary": {}}
        for so in sub["sstyle"]["options"][:3]:
            sidx = [i for i in idx if rows[i][C["sstyle"]] == so["id"]]
            pairs = [",".join(str(x) for x in sorted(perks[i][4:6])) for i in sidx]
            sub["secondary"][str(so["id"])] = decision(pairs, win[sidx], interactions=False)
        per_keystone[str(K)] = sub
    out["runes"] = per_keystone
    out["shards"] = [decision([s[r] for s in shards], win, interactions=False) for r in range(3)]

    out["spells"] = decision([r[C["spells"]] for r in rows], win, E)
    out["starter"] = decision([r[C["starter"]] or "none" for r in rows], win, E)

    boots_y = np.array([r[C["boots_y"]] for r in rows], dtype=np.float64)
    out["boots"] = decision([int(r[C["boots"]]) for r in rows], boots_y, E)
    after = Counter(int(r[C["boots_after"]]) for r in rows if int(r[C["boots"]]) > 0)
    out["boots_after"] = {str(k): v for k, v in sorted(after.items())}

    # Items: purchase records.
    rec_item, rec_slot, rec_y, rec_first, rec_states, rec_e = [], [], [], [], [], []
    builds = []
    for i, r in enumerate(rows):
        txt = r[C["items"]]
        if not txt:
            builds.append([])
            continue
        build = []
        for part in txt.split(";"):
            it, slot, y, st = part.split(":")
            st = (st + "11111")[:5]
            rec_item.append(int(it))
            rec_slot.append(int(slot))
            rec_y.append(float(y))
            rec_first.append(int(r[C["first_item"]]))
            rec_states.append([int(ch) for ch in st])
            rec_e.append(E[i])
            build.append(int(it))
        builds.append(build)
    rec_item = np.array(rec_item, dtype=np.int64)
    rec_slot = np.array(rec_slot, dtype=np.int64)
    rec_y = np.array(rec_y, dtype=np.float64)
    rec_first = np.array(rec_first, dtype=np.int64)
    rec_states = np.array(rec_states, dtype=np.int64).reshape(-1, 5)
    rec_e = np.array(rec_e, dtype=np.int64).reshape(-1, 5)
    group = np.minimum(rec_slot, 4)

    groups = {}
    for g in (1, 2, 3, 4):
        m = group == g
        d = decision(rec_item[m].tolist(), rec_y[m], interactions=False)
        gb = {o["id"]: o["base"] for o in d["options"]}
        entry = {"n": d["n"], "mean": d["mean"],
                 "options": {str(o["id"]): {"n": o["n"], "pick": o["pick"], "base": o["base"]}
                             for o in d["options"]}}
        if g in (2, 3) and gb:
            entry["path"] = path_effects(rec_first[m], rec_item[m], rec_y[m], gb)
        groups[str(g)] = entry
    inter = decision(rec_item.tolist(), rec_y, rec_e, rec_states)
    candidates = sorted({int(k) for g in groups.values() for k in g["options"]})
    out["items"] = {
        "groups": groups,
        "dev": {str(o["id"]): o.get("dev", {}) for o in inter["options"]},
        "devs": {str(o["id"]): o.get("devs", {}) for o in inter["options"]},
        "exclusive": exclusive_pairs(builds, candidates),
    }
    return out


def aggregate(con, dd: DDragon, paths: Paths, patches, min_games: int, log=print, focus: int = 0) -> dict:
    for f in paths.stats_dir.glob("*.json"):
        f.unlink()
    coverage = defaultdict(dict)
    for champ, role, cnt in con.execute(
            "SELECT champ, role, COUNT(*) FROM derived WHERE role != '' GROUP BY champ, role"):
        coverage[str(champ)][role] = cnt
    files = {}
    combos = [(int(c), r, n) for c, roles in coverage.items() for r, n in roles.items()
              if n >= min_games and (not focus or int(c) == focus)]
    combos.sort(key=lambda x: -x[2])
    who = f"{dd.champ_name(focus)} " if focus else ""
    log(f"Computing stats for {len(combos)} {who}champion-roles with >= {min_games} games...")
    if focus and not combos:
        have = coverage.get(str(focus), {})
        log(f"  {dd.champ_name(focus)} has {have or 'no'} games per role so far; "
            f"each role needs {min_games}. Keep crawling.")
    t0 = time.time()
    for i, (champ, role, cnt) in enumerate(combos):
        rows = con.execute("SELECT * FROM derived WHERE champ=? AND role=?", (champ, role)).fetchall()
        stats = aggregate_one(rows, dd)
        name = f"{champ}_{role}.json"
        (paths.stats_dir / name).write_text(json.dumps(stats, separators=(",", ":")), encoding="utf-8")
        files[f"{champ}_{role}"] = cnt
        if i and i % 25 == 0:
            log(f"  {i}/{len(combos)} ({time.time() - t0:.0f}s)")
    if focus:
        games = con.execute("SELECT COUNT(DISTINCT match_id) FROM derived WHERE champ = ?", (focus,)).fetchone()[0]
    else:
        games = con.execute("SELECT COUNT(DISTINCT match_id) FROM derived").fetchone()[0]
    index = {"version": STATS_VERSION, "built": int(time.time()), "patches": patches,
             "min_games": min_games, "coverage": coverage, "files": files, "games": games,
             "focus": focus or None}
    (paths.stats_dir / "index.json").write_text(json.dumps(index), encoding="utf-8")
    return index


def run(con, dd: DDragon, paths: Paths, n_patches: int = 2, min_games: int = 150,
        log=print, wp_matches: int = 60000, focus: int = 0) -> dict:
    patches = target_patches(con, n_patches)
    if not patches:
        raise RuntimeError("The database has no matches yet. Run: python -m cbl crawl")
    log(f"Patches: {', '.join(patches)}")
    model = train_wp(con, patches, wp_matches, log)
    model.save(paths.wp_model)
    derive(con, dd, model, patches, log)
    index = aggregate(con, dd, paths, patches, min_games, log, focus=focus)
    log(f"Done: {len(index['files'])} champion-role stats files from {index['games']} games.")
    return index
