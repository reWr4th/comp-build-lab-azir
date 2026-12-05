"""Pool status: which share of all Plat+ ranked games of the crawl window has been analyzed.

"Analyzed" = downloaded and checked by the crawler (stored when Azir was in it, skipped
otherwise). Riot can't list or count games by rank, so the size of the pool is estimated:

    ranked games in the crawl window  =  sum over rank groups of
                                         players x ranked games per player per day x days / 10

  players         the size of every Plat+ ladder: the last page of each division is found by
                  binary search (about 20 page requests per division, every 3 days); Master,
                  Grandmaster and Challenger are single lists.
  games per day   a random sample of ladder players (a few random pages per division, and the
                  apex lists): their wins + losses, read on the page and again a day later.

It uses only the platform host (euw1), never the match host, and only while the player
checker is ahead of the crawler: when at least SPARE players found to play the champion are
waiting for the crawler to look at them. So it never slows down the match downloads.

(The share of all games that have Azir can't be measured this way: the crawler skips games
it already has, so the games it downloads have fewer Azir games than average. Measuring it
properly would need random games, which cost match requests. So the pool status counts all
games, and the Azir games are shown next to it.)
"""
from __future__ import annotations

import math
import random
import sqlite3

from . import db as dbm
from .config import APEX_TIERS, DIVISION_TIERS, DIVISIONS, PLATFORM_LABELS, RANKED_SOLO_QUEUE, ROLE_LABELS, Settings
from .riot import RiotClient, RiotHTTPError, say

PAGE = 205                    # players per ladder page
ROUND_S = 3 * 86400           # count the ladders and draw a new sample every 3 days
STEP_S = 10                   # at most one measuring request every 10 s...
SPARE = 10                    # ...and only while this many found players wait for the crawler
ERROR_WAIT_S = 300            # after a failed request, wait 5 minutes
MAX_PAGE = 50000
SAMPLE_PAGES = 3              # random pages per division per round
SAMPLE_PER_PAGE = 15          # players sampled per page
SAMPLE_APEX = 30              # players sampled per apex list
RECHECK_S = 24 * 3600         # read a sampled player's wins + losses again after a day
KEEP_S = 9 * 86400            # a sampled player not read again within 9 days is dropped...
ACTIVITY_KEEP_S = 30 * 86400  # ...and one read twice is used for 30 days (play habits change slowly)
MIN_ACTIVITY = 60             # players read twice before there is a number
GROUP_MIN_ACTIVITY = 25       # below this, a rank group uses the games per day of all groups
CHECKED = "no focus champion"  # skip reason of a game downloaded and checked, without Azir
OTHER_ROLE = "focus champion in another role"   # ... with Azir, but not in FOCUS_ROLE (e.g. top)
GROUPS = [("Plat", ("PLATINUM",)), ("Emerald", ("EMERALD",)), ("Diamond", ("DIAMOND",)),
          ("Master+", tuple(APEX_TIERS))]
GROUP_OF = {t: label for label, tiers in GROUPS for t in tiers}
PLUS_TIERS = [t for _, tiers in GROUPS for t in tiers]
LADDERS = len(APEX_TIERS) + len(DIVISION_TIERS) * len(DIVISIONS)
CHAMP_NAMES = {268: "Azir"}


class PoolMeter:
    """Counts the Plat+ ladders and samples how many games players play. Runs inside the
    player checker's thread, one request at a time, only when it has time to spare."""

    def __init__(self, client: RiotClient, con: sqlite3.Connection, settings: Settings,
                 log=None, rng: random.Random | None = None, platform: str | None = None):
        self.platform = platform or settings.platform
        self.client = client
        self.con = con
        self.settings = settings
        self.log = log or say
        self.rng = rng or random.Random()
        self.requests = 0
        self._last = -1e18
        self._search: dict[tuple, dict] = {}
        self._error_logged = -1e18

    def spare(self) -> bool:
        """Players found to play the champion are waiting for the crawler: the player checker
        is ahead, so a measuring request takes nothing the crawler needs."""
        window = dbm.now() - self.settings.crawl_days * 86400
        q = ",".join("?" * len(PLUS_TIERS))
        waiting = self.con.execute(
            "SELECT COUNT(*) FROM players WHERE stage = 0 AND focus_share > 0 AND focus_last >= ?"
            f" AND focus_hits = 0 AND tier IN ({q}) AND platform = ?",
            (window, *PLUS_TIERS, self.platform)).fetchone()[0]
        return waiting >= SPARE

    def step(self) -> bool:
        """At most one measuring request. False when there is nothing to do or no time."""
        now = dbm.now()
        if now - self._last < STEP_S:
            return False
        self._last = now
        job = self._next_job(now)
        if job is None or not self.spare():
            return False
        self.requests += 1
        try:
            job()
        except (RiotHTTPError, KeyError, TypeError, ValueError, AttributeError) as err:
            self._last = now + ERROR_WAIT_S     # never retry a failing request in a loop
            if now - self._error_logged > 3600:
                self._error_logged = now
                self.log(f"  pool status: a measuring request failed ({err}); trying again later")
        self.con.commit()
        return True

    # -- jobs ------------------------------------------------------------------------------
    def _next_job(self, now: int):
        fresh = now - ROUND_S
        rows = {(t, d): (size, last, measured, sampled) for t, d, size, last, measured, sampled
                in self.con.execute("SELECT tier, division, size, last_page, measured, sampled FROM pool_ladder")}
        for tier in APEX_TIERS:
            r = rows.get((tier, ""))
            if not r or r[2] < fresh:
                return lambda tier=tier: self._apex(tier)
        for tier in DIVISION_TIERS:
            for div in DIVISIONS:
                r = rows.get((tier, div))
                if not r or r[2] < fresh:
                    return lambda tier=tier, div=div, guess=(r[1] if r else 1): self._size_step(tier, div, guess)
        for tier in DIVISION_TIERS:
            for div in DIVISIONS:
                size, last, _, sampled = rows[(tier, div)]
                if last > 0 and sampled < SAMPLE_PAGES:
                    return lambda tier=tier, div=div, last=last: self._sample_page(tier, div, last)
        self.con.execute("DELETE FROM pool_activity WHERE (t1 IS NULL AND t0 < ?) OR t1 < ?",
                         (now - KEEP_S, now - ACTIVITY_KEEP_S))
        self.con.commit()    # never hold the write lock during a download
        row = self.con.execute("SELECT puuid FROM pool_activity WHERE t1 IS NULL AND t0 <= ? ORDER BY t0 LIMIT 1",
                               (now - RECHECK_S,)).fetchone()
        if row:
            return lambda puuid=row[0]: self._recheck(puuid)
        return None

    def _apex(self, tier: str) -> None:
        entries = (self.client.apex_league(tier, RANKED_SOLO_QUEUE) or {}).get("entries") or []
        self._sample(entries, tier, SAMPLE_APEX)
        self.con.execute("INSERT OR REPLACE INTO pool_ladder VALUES (?,?,?,?,?,?)",
                         (tier, "", len(entries), 1, dbm.now(), 1))

    def _size_step(self, tier: str, div: str, guess: int) -> None:
        """One step of finding the division's last page: double the page until one is empty,
        then halve the gap between the last full page and the first empty one."""
        st = self._search.get((tier, div))
        if st is None:
            st = self._search[(tier, div)] = {"lo": 0, "lo_n": 0, "hi": None, "next": max(1, int(guess))}
        page = st["next"]
        try:
            n = len(self.client.league_entries(tier, div, page, RANKED_SOLO_QUEUE) or [])
        except RiotHTTPError:
            n = 0       # a page past the end may come back as an error instead of an empty list
        if n:
            if page > st["lo"]:
                st["lo"], st["lo_n"] = page, n
            if n < PAGE:
                st["hi"] = page + 1 if st["hi"] is None else min(st["hi"], page + 1)
        else:
            st["hi"] = page if st["hi"] is None else min(st["hi"], page)
        lo, hi = st["lo"], st["hi"]
        if hi is None and lo >= MAX_PAGE:
            hi = lo + 1
        if hi is not None and hi - lo <= 1:
            size = (lo - 1) * PAGE + st["lo_n"] if lo else 0
            self.con.execute("INSERT OR REPLACE INTO pool_ladder VALUES (?,?,?,?,?,0)",
                             (tier, div, size, lo, dbm.now()))
            del self._search[(tier, div)]
            return
        st["next"] = max(lo * 2, lo + 1) if hi is None else (lo + hi) // 2

    def _sample_page(self, tier: str, div: str, last: int) -> None:
        entries = self.client.league_entries(tier, div, self.rng.randint(1, last), RANKED_SOLO_QUEUE) or []
        self._sample(entries, tier, SAMPLE_PER_PAGE)
        self.con.execute("UPDATE pool_ladder SET sampled = sampled + 1 WHERE tier = ? AND division = ?",
                         (tier, div))

    def _sample(self, entries, tier: str, k: int) -> None:
        rows = [e for e in entries if e.get("puuid")]
        for e in self.rng.sample(rows, min(k, len(rows))):
            games = int(e.get("wins", 0) or 0) + int(e.get("losses", 0) or 0)
            self.con.execute("INSERT OR IGNORE INTO pool_activity(puuid, tier, games0, t0) VALUES (?,?,?,?)",
                             (e["puuid"], tier, games, dbm.now()))

    def _recheck(self, puuid: str) -> None:
        entries = self.client.league_by_puuid(puuid) or []
        e = next((x for x in entries if x.get("queueType") == RANKED_SOLO_QUEUE), None)
        row = self.con.execute("SELECT games0 FROM pool_activity WHERE puuid = ?", (puuid,)).fetchone()
        games = int(e.get("wins", 0) or 0) + int(e.get("losses", 0) or 0) if e else -1
        if row is None or games < row[0]:
            # no longer ranked, or a new season started: leave this player out
            self.con.execute("DELETE FROM pool_activity WHERE puuid = ?", (puuid,))
            return
        self.con.execute("UPDATE pool_activity SET games1 = ?, t1 = ? WHERE puuid = ?", (games, dbm.now(), puuid))


# -- the estimate ---------------------------------------------------------------------------
GAME_ID = "CAST(substr(match_id, instr(match_id, '_') + 1) AS INTEGER)"
SERVER = "lower(substr(match_id, 1, instr(match_id, '_') - 1))"


def _server_cond(platform: str | None, col: str = "match_id") -> tuple[str, tuple]:
    """SQL condition for match IDs of one server (all servers if platform is None)."""
    if not platform:
        return "1", ()
    return f"lower(substr({col}, 1, instr({col}, '_') - 1)) = ?", (platform.lower(),)


def with_role(focus: int, role: str = "") -> str:
    """'Azir in mid'."""
    return CHAMP_NAMES.get(focus, f"champion {focus}") + (f" in {ROLE_LABELS[role].lower()}" if role else "")


def focus_games(con: sqlite3.Connection, focus: int, role: str = "") -> int:
    """Stored games with the champion (in `role`): what MAX_GAMES limits."""
    if role:
        return con.execute("SELECT COUNT(DISTINCT match_id) FROM participants WHERE champ = ? AND role = ?",
                           (focus, role)).fetchone()[0]
    return con.execute("SELECT COUNT(DISTINCT match_id) FROM participants WHERE champ = ?", (focus,)).fetchone()[0]


def has_focus(alias: str, focus: int, role: str = "") -> tuple[str, tuple]:
    """SQL condition: game `alias` has the champion (in `role`, if given).

    Written as `IN (list of games)`, which SQLite works out once per query. A per-game
    `EXISTS (... p.match_id = m.match_id AND p.champ = ? AND p.role = ?)` lets SQLite use the
    (champ, role) index and read every Azir mid row again for each game: hours on a big
    database."""
    sql = (f"{alias}.match_id IN (SELECT match_id FROM participants WHERE champ = ?"
           + (" AND role = ?)" if role else ")"))
    return sql, ((focus, role) if role else (focus,))


def analyzed_games(con: sqlite3.Connection, focus: int, since: int, platform: str | None = None,
                   role: str = "") -> tuple[int, int]:
    """(games downloaded and checked, of which with the champion) among games played since
    `since` (on one server). Skipped games keep no date, but match IDs grow with time on
    each server, so the newest stored game older than `since` marks where the window starts
    among skipped IDs too. Games of old patches removed to save space (table `pruned`) still
    count."""
    cond, args = _server_cond(platform)
    cut = con.execute(f"SELECT MAX({GAME_ID}) FROM (SELECT match_id, created FROM matches"
                      " UNION ALL SELECT match_id, created FROM pruned)"
                      f" WHERE created < ? AND {cond}", (since, *args)).fetchone()[0] or 0
    stored = sum(con.execute(f"SELECT COUNT(*) FROM {t} WHERE created >= ? AND {cond}",
                             (since, *args)).fetchone()[0] for t in ("matches", "pruned"))
    skipped = con.execute(f"SELECT COUNT(*) FROM skipped WHERE reason IN (?, ?) AND {GAME_ID} > ? AND {cond}",
                          (CHECKED, OTHER_ROLE, cut, *args)).fetchone()[0]
    with_focus = stored_games(con, focus, since, platform=platform, role=role)
    return stored + skipped, with_focus


def stored_games(con: sqlite3.Connection, focus: int, since: int, by_tier: bool = False,
                 platform: str | None = None, role: str = ""):
    """Games with the champion (in `role`) played since `since`: stored, or removed with an
    old patch (`pruned.focus` says whether they counted when they were removed)."""
    cond, args = _server_cond(platform, "m.match_id")
    has, hargs = has_focus("m", focus, role)
    queries = [("SELECT {} FROM matches m WHERE m.created >= ? AND " + cond + " AND " + has + "{}",
                (since, *args, *hargs)),
               ("SELECT {} FROM pruned m WHERE m.created >= ? AND " + cond + " AND m.focus = ?{}",
                (since, *args, focus))]
    if by_tier:
        out: dict = {}
        for q, params in queries:
            for tier, n in con.execute(q.format("m.tier, COUNT(*)", " GROUP BY m.tier"), params):
                out[tier] = out.get(tier, 0) + n
        return out
    return sum(con.execute(q.format("COUNT(*)", ""), params).fetchone()[0] for q, params in queries)


def games_by_server(con: sqlite3.Connection, focus: int, since: int, role: str = "") -> dict:
    """Games with the champion (in `role`) played since `since`, per server ('euw1': n, ...)."""
    server = SERVER.replace("match_id", "m.match_id")
    has, hargs = has_focus("m", focus, role)
    out: dict = {}
    for q, params in ((f"SELECT {server}, COUNT(*) FROM matches m WHERE m.created >= ? AND {has} GROUP BY 1",
                       (since, *hargs)),
                      (f"SELECT {server}, COUNT(*) FROM pruned m WHERE m.created >= ? AND m.focus = ? GROUP BY 1",
                       (since, focus))):
        for srv, n in con.execute(q, params):
            out[srv] = out.get(srv, 0) + n
    return out


def _ratio(ys, xs):
    """Ratio estimate sum(y) / sum(x) and its relative standard error."""
    n, sy, sx = len(ys), sum(ys), sum(xs)
    if n < 2 or sx <= 0 or sy <= 0:
        return (sy / sx if sx > 0 else 0.0), 1.0
    r = sy / sx
    resid = sum((y - r * x) ** 2 for y, x in zip(ys, xs)) / (n - 1)
    return r, math.sqrt(resid / n) / (sx / n) / r


def pool_estimate(con: sqlite3.Connection, focus: int, crawl_days: int, now: int | None = None,
                  platform: str = "euw1", role: str = "") -> dict:
    """The pool of one server (the home server, whose ladders the meter measures)."""
    now = dbm.now() if now is None else now
    analyzed, with_focus = analyzed_games(con, focus, now - crawl_days * 86400, platform=platform, role=role)
    players: dict[str, int] = {}
    ladders = 0
    for tier, size in con.execute("SELECT tier, size FROM pool_ladder"):
        if tier in GROUP_OF:
            players[GROUP_OF[tier]] = players.get(GROUP_OF[tier], 0) + int(size or 0)
            ladders += 1
    act: dict[str, tuple[list, list]] = {label: ([], []) for label, _ in GROUPS}
    for tier, g0, t0, g1, t1 in con.execute(
            "SELECT tier, games0, t0, games1, t1 FROM pool_activity WHERE t1 IS NOT NULL AND t1 > t0 AND t1 >= ?",
            (now - ACTIVITY_KEEP_S,)):
        if tier in GROUP_OF:
            act[GROUP_OF[tier]][0].append(g1 - g0)
            act[GROUP_OF[tier]][1].append((t1 - t0) / 86400)
    n_act = sum(len(ys) for ys, _ in act.values())
    out = {"analyzed": analyzed, "with_focus": with_focus, "ladders": ladders, "ladders_needed": LADDERS,
           "activity": n_act, "activity_needed": MIN_ACTIVITY, "ready": False}
    if ladders < LADDERS or n_act < MIN_ACTIVITY:
        return out
    g_all, rse_all = _ratio([y for ys, _ in act.values() for y in ys], [x for _, xs in act.values() for x in xs])
    total, var, groups = 0.0, 0.0, {}
    for label, _ in GROUPS:
        ys, xs = act[label]
        g, rse = _ratio(ys, xs) if len(ys) >= GROUP_MIN_ACTIVITY else (g_all, rse_all)
        games = players.get(label, 0) * g * crawl_days / 10
        groups[label] = {"players": players.get(label, 0), "games_per_day": g, "games": games}
        total += games
        var += (games * rse) ** 2
    if total <= 0:
        return out
    se = math.sqrt(var)
    low, high = max(total - 1.28 * se, analyzed, 1.0), max(total + 1.28 * se, analyzed, 1.0)
    out.update(ready=True, pool=max(total, analyzed), pool_low=low, pool_high=high, groups=groups,
               coverage=min(1.0, analyzed / total), cov_low=min(1.0, analyzed / high),
               cov_high=min(1.0, analyzed / low))
    return out


def rank_mix(con: sqlite3.Connection, focus: int, crawl_days: int, now: int | None = None,
             platform: str | None = None, role: str = "") -> list:
    """Share of the stored games with the champion (crawl window) per rank group."""
    now = dbm.now() if now is None else now
    counts = stored_games(con, focus, now - crawl_days * 86400, by_tier=True, platform=platform, role=role)
    total = sum(counts.values())
    if not total:
        return []
    return [(label, sum(counts.get(t, 0) for t in tiers) / total) for label, tiers in GROUPS]


def _round3(x: float) -> int:
    """Round to 3 significant digits: 4031712 -> 4030000."""
    if x < 1000:
        return int(round(x))
    step = 10 ** (int(math.log10(x)) - 2)
    return int(round(x / step) * step)


def pool_lines(con: sqlite3.Connection, focus: int, crawl_days: int, platform: str = "euw1",
               role: str = "") -> list[str]:
    name = CHAMP_NAMES.get(focus, f"champion {focus}")
    games_of = f"{name} {ROLE_LABELS[role].lower()}" if role else name      # "Azir mid"
    server = PLATFORM_LABELS.get(platform, platform.upper())
    est = pool_estimate(con, focus, crawl_days, platform=platform, role=role)
    if role:
        name = f"{name} in {ROLE_LABELS[role].lower()}"                       # "with Azir in mid"
    if est["ready"]:
        first = (f"Pool status ({server}): {est['coverage']:.2%} of the total matches pool have already been analyzed"
                 f" ({est['analyzed']:,} of ~{_round3(est['pool']):,} Plat+ ranked games from the last"
                 f" {crawl_days} days, {est['with_focus']:,} of them with {name}; likely"
                 f" {est['cov_low']:.2%} to {est['cov_high']:.2%})")
    else:
        first = (f"Pool status ({server}): still measuring the pool (ladders counted {est['ladders']}/{est['ladders_needed']},"
                 f" players read twice {est['activity']}/{est['activity_needed']}; it only measures when the player"
                 f" checker has time to spare, so the first number takes a day or more). Games analyzed from the"
                 f" last {crawl_days} days: {est['analyzed']:,}, {est['with_focus']:,} of them with {name}.")
    lines = [first]
    mix = rank_mix(con, focus, crawl_days, platform=platform, role=role)
    if mix:
        line = f"  {games_of} games by rank ({server}): " + ", ".join(f"{label} {s:.0%}" for label, s in mix)
        if est["ready"]:
            total = sum(g["games"] for g in est["groups"].values())
            line += " | all Plat+ games: " + ", ".join(
                f"{label} {est['groups'][label]['games'] / total:.0%}" for label, _ in GROUPS)
        lines.append(line)
    return lines
