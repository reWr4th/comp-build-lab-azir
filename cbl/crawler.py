"""Crawlers: Plat+ ladders -> players -> ranked match IDs -> match + timeline -> database.

Crawler        all games of Plat+ players (the original Comp Build Lab).
FocusCrawler   only games with one champion (Azir). Riot's match history can't be filtered
               by champion, so it first finds players who play Azir:
               - a "screener" thread checks Plat+ ladder players' Azir mastery (points and
                 last time played). It uses the platform host (euw1), whose rate limit is
                 separate from the match data host (europe), so it costs no match requests;
               - the main thread downloads the match histories of recent Azir players and
                 keeps only matches with Azir in them. Azir players met in those matches are
                 added too (after a rank check). Players whose games rarely have Azir are
                 not revisited.

Both are resumable: stop with Ctrl+C and start again any time.
"""
from __future__ import annotations

import hashlib
import random
import sqlite3
import sys
import threading
import time
import traceback
from pathlib import Path

from . import db as dbm
from . import pool
from .config import APEX_TIERS, DIVISION_TIERS, DIVISIONS, RANKED_SOLO_QUEUE, Settings
from .parse import PARSER_VERSION, SkipMatch, check_match, parse
from .riot import RiotClient, RiotHTTPError, RiotKeyError

PENDING_TARGET = 150   # keep about this many match IDs queued
APEX_REFRESH_S = 3 * 24 * 3600
# Share of the player picks given to each tier (ladder checks, history downloads), so every
# Plat+ tier is covered instead of the apex ladders dominating. Diamond and Master+ get a
# bit more than their share of Plat+ players (about 11% and 2% in late 2026): Azir is played
# more there, so these weights likely find more of his games than population shares would.
TIER_WEIGHTS = {"PLATINUM": 0.42, "EMERALD": 0.36, "DIAMOND": 0.16,
                "MASTER": 0.045, "GRANDMASTER": 0.01, "CHALLENGER": 0.005}


# -- keeping long runs alive ------------------------------------------------------------
def report_error(log, path: Path | None, where: str, err: BaseException) -> None:
    """An unexpected error the crawler survives: one line on screen, the full details in
    data/crawler_errors.log (send that file if something looks wrong)."""
    log(f"  {where}: unexpected error ({type(err).__name__}: {str(err)[:150]}), carrying on"
        + (f" (details in data/{path.name})" if path else ""))
    if path:
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} {where}\n")
                f.write("".join(traceback.format_exception(type(err), err, err.__traceback__)))
        except OSError:
            pass


def _busy(err: BaseException) -> bool:
    """The database is busy for a moment (the other thread is writing)."""
    msg = str(err).lower()
    return isinstance(err, sqlite3.OperationalError) and ("locked" in msg or "busy" in msg)


def _rollback(con: sqlite3.Connection) -> None:
    try:
        con.rollback()
    except sqlite3.Error:
        pass


def keep_awake(on: bool) -> bool:
    """Windows: stop the PC from going to sleep while the crawler runs (the screen can still
    turn off). Ends by itself when the crawler stops. Does nothing on other systems."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        es_continuous, es_system_required = 0x80000000, 0x00000001
        flags = es_continuous | (es_system_required if on else 0)
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
        return True     # (its return value is the previous state, which can be 0)
    except Exception:
        return False


def mark_key_working(con: sqlite3.Connection) -> None:
    """The crawler is getting answers with the current key (called with the status line)."""
    dbm.set_meta(con, "key_last_ok", dbm.now())


def key_age_note(con: sqlite3.Connection, api_key: str) -> str | None:
    """A development key (the one on the developer portal's dashboard) stops working 24 h
    after it is created; a personal or production key (from an approved app) doesn't. Riot
    doesn't say which kind a key is, so: remember when this key was first used here (only a
    fingerprint of it is stored) and, if it could be a development key close to its end,
    say so before a long run. A key seen working for more than a day is not a development
    key, and gets no more notes."""
    fingerprint = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:12]
    if dbm.get_meta(con, "key_fingerprint") != fingerprint:
        dbm.set_meta(con, "key_fingerprint", fingerprint)
        dbm.set_meta(con, "key_first_used", dbm.now())
        con.commit()
        return None
    first = int(dbm.get_meta(con, "key_first_used", "0") or 0)
    if int(dbm.get_meta(con, "key_last_ok", "0") or 0) > first + 25 * 3600:
        return None     # it outlived a development key: personal or production key
    hours = (dbm.now() - first) / 3600
    if not 14 <= hours < 24:
        return None     # plenty of time left, or past 24 h (if it expired, Riot will say so)
    return (f"Note: this API key was first used here {hours:.0f} h ago. If it is the development key "
            f"from the dashboard, it stops working within ~{24 - hours:.0f} h: for a long run (overnight), "
            "create a new one first. A personal key from an approved app doesn't expire.")


class Crawler:
    def __init__(self, client: RiotClient, con: sqlite3.Connection, settings: Settings,
                 log=None, rng: random.Random | None = None):
        self.client = client
        self.con = con
        self.settings = settings
        self.log = log or (lambda msg: print(msg, flush=True))
        self.rng = rng or random.Random()
        self.stored = 0
        self.skipped = 0
        self.error_log: Path | None = None   # where report_error writes the details

    # -- players --------------------------------------------------------------------
    def _add_players(self, entries, tier: str) -> int:
        rows = []
        for e in entries or []:
            puuid = e.get("puuid")
            if not puuid and e.get("summonerId"):
                try:
                    puuid = self.client.summoner_puuid(e["summonerId"])
                except RiotHTTPError:
                    puuid = None
            if puuid:
                rows.append((puuid, tier))
        self.con.executemany("INSERT OR IGNORE INTO players(puuid, tier) VALUES (?, ?)", rows)
        self.con.commit()
        return len(rows)

    def seed_apex(self) -> None:
        last = int(dbm.get_meta(self.con, "apex_seeded", "0") or 0)
        if dbm.now() - last < APEX_REFRESH_S:
            return
        for tier in APEX_TIERS:
            try:
                data = self.client.apex_league(tier, RANKED_SOLO_QUEUE)
            except RiotHTTPError as err:
                self.log(f"  ladder {tier}: skipped ({err})")
                continue
            n = self._add_players(data.get("entries", []), tier)
            self.log(f"  ladder {tier}: {n} players")
        dbm.set_meta(self.con, "apex_seeded", dbm.now())
        self.con.commit()

    def _next_page(self, tiers) -> tuple | None:
        """Next unfetched ladder page among `tiers` (page 1 of every division, then page 2...)."""
        done = {(t, d, p) for t, d, p in self.con.execute("SELECT tier, division, page FROM ladder")}
        exhausted = {(t, d) for t, d in self.con.execute(
            "SELECT tier, division FROM ladder WHERE n = 0")}
        for page in range(1, self.settings.ladder_pages + 1):
            for tier in tiers:
                for div in DIVISIONS:
                    if (tier, div, page) not in done and (tier, div) not in exhausted:
                        return tier, div, page
        return None

    def _fetch_page(self, tier: str, div: str, page: int) -> None:
        try:
            entries = self.client.league_entries(tier, div, page, RANKED_SOLO_QUEUE)
        except RiotHTTPError as err:
            self.log(f"  ladder {tier} {div} page {page}: skipped ({err})")
            entries = []
        n = self._add_players(entries, tier)
        self.con.execute("INSERT OR REPLACE INTO ladder VALUES (?,?,?,?,?)",
                         (tier, div, page, dbm.now(), len(entries)))
        self.con.commit()
        self.log(f"  ladder {tier} {div} page {page}: {n} players")

    def seed_next_page(self, tiers=None) -> bool:
        nxt = self._next_page(tiers or DIVISION_TIERS)
        if not nxt:
            return False
        self._fetch_page(*nxt)
        return True

    def next_player(self):
        """Pick a tier by TIER_WEIGHTS, then a player of that tier (fetching ladder pages as needed)."""
        cutoff = dbm.now() - self.settings.recrawl_hours * 3600
        tiers = list(TIER_WEIGHTS)
        weights = [TIER_WEIGHTS[t] for t in tiers]
        order = []
        while tiers:  # weighted order without repetition
            t = self.rng.choices(tiers, weights=weights)[0]
            i = tiers.index(t)
            order.append(t)
            tiers.pop(i)
            weights.pop(i)
        for tier in order:
            for _ in range(2):
                row = self.con.execute(
                    "SELECT puuid, tier FROM players WHERE tier = ? AND last_crawled = 0"
                    " ORDER BY RANDOM() LIMIT 1", (tier,)).fetchone()
                if row:
                    return row
                if tier in DIVISION_TIERS and self.seed_next_page([tier]):
                    continue
                break
            row = self.con.execute(
                "SELECT puuid, tier FROM players WHERE tier = ? AND last_crawled < ?"
                " ORDER BY last_crawled LIMIT 1", (tier, cutoff)).fetchone()
            if row:
                return row
        return None

    def queue_matches_of(self, puuid: str, tier: str, count: int = 20) -> int:
        start = dbm.now() - self.settings.crawl_days * 86400
        try:
            ids = self.client.match_ids(puuid, start_time=start, count=count)
        except RiotHTTPError as err:
            self.log(f"  match list skipped ({err})")
            ids = []
        self.con.execute("UPDATE players SET last_crawled=? WHERE puuid=?", (dbm.now(), puuid))
        new = 0
        for mid in ids:
            known = self.con.execute(
                "SELECT 1 FROM matches WHERE match_id=? UNION ALL SELECT 1 FROM skipped WHERE match_id=?"
                " UNION ALL SELECT 1 FROM pending WHERE match_id=?", (mid, mid, mid)).fetchone()
            if not known:
                self.con.execute("INSERT OR IGNORE INTO pending(match_id, tier, added, source)"
                                 " VALUES (?,?,?,?)", (mid, tier, dbm.now(), puuid))
                new += 1
        self.con.commit()
        return new

    # -- matches --------------------------------------------------------------------
    def _skip(self, match_id: str, reason: str) -> None:
        self.con.execute("INSERT OR REPLACE INTO skipped VALUES (?, ?)", (match_id, reason))
        self.con.execute("DELETE FROM pending WHERE match_id=?", (match_id,))
        self.con.commit()
        self.skipped += 1

    def process_one(self, match_id: str, tier: str, source: str | None = None) -> None:
        try:
            self._process(match_id, tier, source)
        except RiotHTTPError as err:
            self._skip(match_id, f"http {err.status}")
        except (RiotKeyError, sqlite3.OperationalError):
            raise
        except Exception as err:
            # Something unexpected in this game's data (or a bug): skip just this game.
            _rollback(self.con)
            report_error(self.log, self.error_log, f"game {match_id}", err)
            self._skip(match_id, f"error {type(err).__name__}: {err}"[:200])

    def _accept(self, match: dict, source: str | None) -> bool:
        """Hook for FocusCrawler: return False to skip a match before its timeline is fetched."""
        return True

    def _stored(self, match: dict, source: str | None) -> None:
        """Hook for FocusCrawler: called after a match was stored."""

    def _process(self, match_id: str, tier: str, source: str | None = None) -> None:
        match = self.client.match(match_id)
        if not match:
            return self._skip(match_id, "not found")
        try:
            check_match(match)
        except SkipMatch as why:
            return self._skip(match_id, str(why))
        accepted = self._accept(match, source)
        # Commit now: never hold the database's write lock during a download (which can
        # include long rate-limit waits), or the player checker can't write.
        self.con.commit()
        if not accepted:
            return self._skip(match_id, "no focus champion")
        timeline = self.client.timeline(match_id)
        if not timeline:
            return self._skip(match_id, "no timeline")
        try:
            parsed = parse(match, timeline)
        except SkipMatch as why:
            return self._skip(match_id, str(why))
        except (KeyError, TypeError, ValueError) as err:
            return self._skip(match_id, f"parse error: {err}"[:200])
        dbm.store_match(self.con, parsed, tier, PARSER_VERSION)
        self.con.execute("DELETE FROM pending WHERE match_id=?", (match_id,))
        self._stored(match, source)
        self.con.commit()
        self.stored += 1

    # -- main loop --------------------------------------------------------------------
    def step(self) -> bool:
        """Do one unit of work. Returns False when there is nothing left to do."""
        row = self.con.execute("SELECT match_id, tier, source FROM pending ORDER BY added LIMIT 1").fetchone()
        pending = self.con.execute("SELECT COUNT(*) FROM pending").fetchone()[0]
        if row and pending >= PENDING_TARGET // 3:
            self.process_one(*row)
            return True
        player = self.next_player()
        if player and pending < PENDING_TARGET:
            self.queue_matches_of(*player)
            return True
        if row:
            self.process_one(*row)
            return True
        if self.seed_next_page():
            return True
        return False

    def run(self, hours: float | None = None, max_matches: int | None = None) -> None:
        start = time.time()
        last_log = 0.0
        self.log("Starting crawler (Ctrl+C to stop; it resumes where it left off).")
        errors = 0
        try:
            self.seed_apex()
            while True:
                if hours and time.time() - start > hours * 3600:
                    self.log("Time limit reached.")
                    break
                if max_matches and self.stored >= max_matches:
                    self.log("Match limit reached.")
                    break
                try:
                    if not self.step():
                        self.log("Nothing left to crawl right now (all players checked recently).")
                        break
                    errors = 0
                except RiotKeyError:
                    raise
                except Exception as err:
                    _rollback(self.con)
                    if not _busy(err):
                        errors += 1
                        report_error(self.log, self.error_log, "crawler", err)
                    time.sleep(2.0 if _busy(err) else min(60, 5 * errors))
                    continue
                if time.time() - last_log > 30:
                    last_log = time.time()
                    mark_key_working(self.con)
                    self.con.commit()
                    c = dbm.counts(self.con)
                    rate = self.stored / max(1e-9, (time.time() - start) / 3600)
                    self.log(f"[{time.strftime('%H:%M:%S')}] stored {self.stored} new "
                             f"({c['matches']} total, ~{rate:.0f}/h) | queued {c['pending']} | "
                             f"players {c['players_crawled']}/{c['players']} | skipped {self.skipped}")
        except KeyboardInterrupt:
            self.log("\nStopped. Run the same command to continue.")
        except RiotKeyError as err:
            self.log(f"\n{err}")
            sys.exit(2)
        finally:
            self.con.commit()
        c = dbm.counts(self.con)
        self.log(f"Done: {c['matches']} matches in the database. Next: python -m cbl build")


# ---------------------------------------------------------------------------------------
# Focus mode: only games with one champion
# ---------------------------------------------------------------------------------------
# Every game costs 2 match requests (the match, to see the champions, then the timeline,
# which has no champions). So the ceiling is 50 games per 2 minutes, reached only if almost
# every match requested has the champion. To get close:
#   1. a player counts only if the champion is in their top 10 by mastery;
#   2. "pinpoint": mastery says when they last played it, so first ask only for the ranked
#      games around that time (1-3 match IDs). A hit confirms a ranked player of it;
#   3. only confirmed players get their full history (up to 100 games) queued; the queue is
#      processed best-players-first, and a player's queue is dropped if fewer than 15% of
#      their checked games had the champion;
#   4. players seen in mid lane in any downloaded game are checked first (Azir is a mid);
#   5. the match budget never sits idle: with nothing better to do, recent games of random
#      Plat+ players are checked, and each game with the champion found confirms a player.
PLUS_TIERS = list(TIER_WEIGHTS)
TOP_MASTERIES = 10
MIN_HIT_RATE = 0.15
MIN_SEEN_FOR_RATE = 8
FOCUS_PENDING_TARGET = 300
FOCUS_ROLE = "MIDDLE"
UNVERIFIED = "UNVERIFIED"     # tier of players met in games, until their rank is checked
EXPLORE_RATE = 0.03           # expected share of random games with the champion
PINPOINT_BEFORE_S = 90 * 60   # games that started up to 90 min before the last play time...
PINPOINT_AFTER_S = 10 * 60    # ... or up to 10 min after
PINPOINT_QUEUE_MAX = 30       # pinpoints only while the queue is short, so results come back fast
EXPAND_PAGES = 3              # read up to 300 ranked games of a confirmed player (100 per page)
FAST_REVISIT_S = 12 * 3600    # players with >= 50% games with the champion: re-check after 12 h
FAST_REVISIT_RATE = 0.5
SCREEN_VERSION = "3"          # bump to re-check players screened by an older rule
POOL_LOG_S = 15 * 60          # print the pool status (cbl/pool.py) every 15 minutes


def weighted_tier_order(rng: random.Random) -> list[str]:
    tiers = list(TIER_WEIGHTS)
    weights = [TIER_WEIGHTS[t] for t in tiers]
    order = []
    while tiers:
        t = rng.choices(tiers, weights=weights)[0]
        i = tiers.index(t)
        order.append(t)
        tiers.pop(i)
        weights.pop(i)
    return order


class Screener:
    """Finds players of the focus champion. Uses only the platform host (euw1)."""

    def __init__(self, client: RiotClient, con: sqlite3.Connection, settings: Settings, focus: int,
                 log=None, rng: random.Random | None = None):
        self.client = client
        self.con = con
        self.focus = focus
        self.rng = rng or random.Random()
        self.log = log or (lambda msg: print(msg, flush=True))
        self.ladder = Crawler(client, con, settings, log=self.log, rng=self.rng)
        self.checked = 0
        # pool status measurements: only when the checker is ahead (see cbl/pool.py)
        self.meter = pool.PoolMeter(client, con, settings, log=self.log)

    def step(self) -> bool:
        """One check. Returns False when there is nobody left to check."""
        if self.meter.step():
            return True
        row = self.con.execute("SELECT puuid FROM players WHERE tier IS NULL LIMIT 1").fetchone()
        if row:
            self.check_rank(row[0])
            return True
        row = self.next_unscreened()
        if row:
            self.check_top(row[0])
            return True
        return False

    def check_rank(self, puuid: str) -> None:
        """Players met in focus games: is their solo queue rank Plat+?"""
        try:
            entries = self.client.league_by_puuid(puuid)
            tier = next((e.get("tier") for e in entries if e.get("queueType") == RANKED_SOLO_QUEUE), None)
        except (RiotHTTPError, AttributeError, TypeError):   # no answer, or an odd one
            tier = None
        self.con.execute("UPDATE players SET tier=? WHERE puuid=?", (tier or "UNRANKED", puuid))
        self.con.commit()

    def next_unscreened(self):
        # Players met in games with the champion first: they are the most likely mains.
        q = ",".join("?" * len(PLUS_TIERS))
        row = self.con.execute(
            f"SELECT puuid, tier FROM players WHERE screened = 0 AND focus_last > 0 AND tier IN ({q})"
            " ORDER BY focus_last DESC LIMIT 1", PLUS_TIERS).fetchone()
        if row:
            return row
        # Then players seen in mid lane in downloaded games (newest first).
        row = self.con.execute(
            "SELECT puuid, tier FROM players WHERE screened = 0 AND mid_seen = 1"
            " ORDER BY rowid DESC LIMIT 1").fetchone()
        if row:
            return row
        for tier in weighted_tier_order(self.rng):
            for _ in range(2):
                row = self.con.execute(
                    "SELECT puuid, tier FROM players WHERE tier = ? AND screened = 0"
                    " ORDER BY RANDOM() LIMIT 1", (tier,)).fetchone()
                if row:
                    return row
                if tier in DIVISION_TIERS and self.ladder.seed_next_page([tier]):
                    continue
                break
        return None

    def check_top(self, puuid: str) -> None:
        """Is the champion in the player's top 5 by mastery? Store points, share, last play."""
        try:
            top = self.client.top_masteries(puuid, TOP_MASTERIES) or []
            total = sum(int(m.get("championPoints", 0) or 0) for m in top)
            entry = next((m for m in top if int(m.get("championId", 0) or 0) == self.focus), None)
            points = int((entry or {}).get("championPoints", 0) or 0)
            last = int((entry or {}).get("lastPlayTime", 0) or 0) // 1000
        except (RiotHTTPError, AttributeError, TypeError, ValueError):   # no answer, or an odd one
            total, entry, points, last = 0, None, 0, 0
        share = points / total if entry and total else 0.0
        self.con.execute(
            "UPDATE players SET screened=1, focus_points=?, focus_share=?, focus_last=MAX(focus_last, ?)"
            " WHERE puuid=?", (points, round(share, 4), last, puuid))
        if entry:
            # A player met in a game whose rank we don't know yet: check it next.
            self.con.execute("UPDATE players SET tier = NULL WHERE puuid = ? AND tier = ?", (puuid, UNVERIFIED))
        self.con.commit()
        self.checked += 1


class FocusCrawler(Crawler):
    def __init__(self, client: RiotClient, con: sqlite3.Connection, settings: Settings,
                 log=None, rng: random.Random | None = None, screener_client: RiotClient | None = None,
                 db_path: Path | None = None, idle_wait: float = 20.0):
        super().__init__(client, con, settings, log, rng)
        if db_path is None:
            raise ValueError("FocusCrawler needs db_path (the screener thread opens its own connection)")
        self.focus = settings.focus_champ
        self.screener_client = screener_client or client
        self.db_path = db_path
        self.idle_wait = idle_wait
        self.error_log = Path(db_path).parent / "crawler_errors.log"
        self.error_wait = 5.0   # seconds to wait after an unexpected error (more if it repeats)
        self.stop = threading.Event()
        self.state = {"exhausted": False, "error": None, "checked": 0}
        self.matches_checked = 0
        self.hits = 0
        self.dropped = 0
        self.explored = 0
        self._rate_hist: list[tuple[float, int]] = []

    def pool_lines(self) -> list[str]:
        return pool.pool_lines(self.con, self.focus, self.settings.crawl_days)

    # -- hooks ---------------------------------------------------------------------------
    def _accept(self, match: dict, source: str | None) -> bool:
        parts = (match.get("info") or {}).get("participants") or []
        has = any(int(p.get("championId", 0)) == self.focus for p in parts)
        # Mid laners of this (Plat+) game: likely players of a mid champion, checked first.
        mids = [(p["puuid"], UNVERIFIED) for p in parts
                if p.get("puuid") and (p.get("teamPosition") or "").upper() == FOCUS_ROLE
                and int(p.get("championId", 0)) != self.focus]
        if mids:
            self.con.executemany("INSERT OR IGNORE INTO players(puuid, tier, mid_seen) VALUES (?, ?, 1)", mids)
            self.con.executemany("UPDATE players SET mid_seen = 1 WHERE puuid = ?", [(m,) for m, _ in mids])
        self.matches_checked += 1
        self.hits += int(has)
        if source:
            self.con.execute("UPDATE players SET focus_seen = focus_seen + 1,"
                             " focus_hits = focus_hits + ? WHERE puuid = ?", (int(has), source))
            if not has:
                seen, hits = self.con.execute(
                    "SELECT focus_seen, focus_hits FROM players WHERE puuid = ?", (source,)).fetchone() or (0, 0)
                if seen >= MIN_SEEN_FOR_RATE and hits < MIN_HIT_RATE * seen:
                    # This player rarely plays it in ranked: drop the rest of their queue.
                    n = self.con.execute("DELETE FROM pending WHERE source = ?", (source,)).rowcount
                    self.dropped += max(0, n)
        return has

    def _stored(self, match: dict, source: str | None) -> None:
        info = match.get("info") or {}
        when = int(info.get("gameCreation", 0) or 0) // 1000
        for p in info.get("participants") or []:
            puuid = p.get("puuid")
            if int(p.get("championId", 0)) != self.focus or not puuid:
                continue
            # This player just played the champion in a ranked game: a confirmed player.
            # New ones get their rank checked by the screener before they are used.
            self.con.execute(
                "INSERT OR IGNORE INTO players(puuid, tier, focus_last, focus_seen, focus_hits)"
                " VALUES (?, NULL, ?, 1, 1)", (puuid, when))
            self.con.execute(
                "UPDATE players SET focus_last = MAX(focus_last, ?), focus_hits = MAX(focus_hits, 1),"
                " focus_seen = MAX(focus_seen, 1) WHERE puuid = ?", (when, puuid))

    # -- choosing players ----------------------------------------------------------------
    def next_expand(self):
        """A confirmed ranked player of the champion whose history should be (re)queued."""
        window = dbm.now() - self.settings.crawl_days * 86400
        cutoff = dbm.now() - self.settings.recrawl_hours * 3600
        fast = dbm.now() - FAST_REVISIT_S
        for tier in weighted_tier_order(self.rng):
            row = self.con.execute(
                "SELECT puuid, tier FROM players WHERE tier = ? AND focus_hits >= 1 AND focus_last >= ?"
                " AND (focus_seen < ? OR focus_hits >= focus_seen * ?)"
                " AND (stage < 2 OR last_crawled < ?"
                "      OR (last_crawled < ? AND focus_hits >= focus_seen * ?))"
                " ORDER BY (stage < 2) DESC, CAST(focus_hits AS REAL) / MAX(focus_seen, 1) DESC,"
                " focus_points DESC LIMIT 1",
                (tier, window, MIN_SEEN_FOR_RATE, MIN_HIT_RATE, cutoff, fast, FAST_REVISIT_RATE)).fetchone()
            if row:
                return row
        return None

    def next_pinpoint(self):
        """A player with the champion in their top 5 who played it lately, not tried yet."""
        window = dbm.now() - self.settings.crawl_days * 86400
        for tier in weighted_tier_order(self.rng):
            row = self.con.execute(
                "SELECT puuid, tier, focus_last FROM players WHERE tier = ? AND stage = 0"
                " AND focus_share > 0 AND focus_last >= ? AND focus_hits = 0"
                " ORDER BY focus_share DESC, focus_last DESC LIMIT 1", (tier, window)).fetchone()
            if row:
                return row
        return None

    def _queue(self, ids, tier: str, source: str) -> int:
        new = 0
        for mid in ids:
            known = self.con.execute(
                "SELECT 1 FROM matches WHERE match_id=? UNION ALL SELECT 1 FROM skipped WHERE match_id=?"
                " UNION ALL SELECT 1 FROM pending WHERE match_id=?", (mid, mid, mid)).fetchone()
            if not known:
                self.con.execute("INSERT OR IGNORE INTO pending(match_id, tier, added, source)"
                                 " VALUES (?,?,?,?)", (mid, tier, dbm.now(), source))
                new += 1
        self.con.commit()
        return new

    def pinpoint(self, puuid: str, tier: str, last: int) -> int:
        try:
            ids = self.client.match_ids(puuid, start_time=last - PINPOINT_BEFORE_S,
                                        end_time=last + PINPOINT_AFTER_S, count=3)
        except RiotHTTPError as err:
            self.log(f"  match list skipped ({err})")
            ids = []
        self.con.execute("UPDATE players SET stage = 1 WHERE puuid = ?", (puuid,))
        return self._queue(ids, tier, puuid)

    def expand(self, puuid: str, tier: str) -> int:
        """Queue a confirmed player's ranked games of the crawl window: 100 per page, up to
        EXPAND_PAGES pages for very active players. Stops at a page with nothing new (on a
        re-check, older pages were already read)."""
        self.con.execute("UPDATE players SET stage = 2, last_crawled = ? WHERE puuid = ?", (dbm.now(), puuid))
        start_time = dbm.now() - self.settings.crawl_days * 86400
        total = 0
        for page in range(EXPAND_PAGES):
            try:
                ids = self.client.match_ids(puuid, start_time=start_time, count=100, start=page * 100)
            except RiotHTTPError as err:
                self.log(f"  match list skipped ({err})")
                break
            new = self._queue(ids, tier, puuid)
            total += new
            if len(ids) < 100 or new == 0:
                break
        self.con.commit()
        return total

    def best_pending(self):
        """Next queued match: from the player most likely to have the champion in his games.
        (hits + 1) / (seen + 2) gives new players 50%; random exploration games come last."""
        return self.con.execute(
            "SELECT p.match_id, p.tier, p.source FROM pending p LEFT JOIN players pl ON pl.puuid = p.source"
            " ORDER BY CASE WHEN p.source IS NULL THEN ?"
            " ELSE (COALESCE(pl.focus_hits, 0) + 1.0) / (COALESCE(pl.focus_seen, 0) + 2.0) END DESC,"
            " p.added, p.rowid"
            " LIMIT 1", (EXPLORE_RATE,)).fetchone()

    def explore(self) -> bool:
        """Nothing better to do: queue recent games of a random Plat+ player."""
        cutoff = dbm.now() - self.settings.recrawl_hours * 3600
        for tier in weighted_tier_order(self.rng):
            row = self.con.execute(
                "SELECT puuid FROM players WHERE tier = ? AND last_crawled < ? AND focus_hits = 0"
                " ORDER BY RANDOM() LIMIT 1", (tier, cutoff)).fetchone()
            if not row:
                continue
            try:
                ids = self.client.match_ids(row[0], start_time=dbm.now() - 7 * 86400, count=20)
            except RiotHTTPError as err:
                self.log(f"  match list skipped ({err})")
                ids = []
            self.con.execute("UPDATE players SET last_crawled = ? WHERE puuid = ?", (dbm.now(), row[0]))
            self._queue(ids, tier, None)
            self.explored += 1
            return True
        return False

    def step_focus(self) -> str:
        """'work' when something was done, 'wait' when waiting for the screener."""
        pending = self.con.execute("SELECT COUNT(*) FROM pending").fetchone()[0]
        if pending >= PINPOINT_QUEUE_MAX:
            self.process_one(*self.best_pending())
            return "work"
        if pending < FOCUS_PENDING_TARGET:
            cand = self.next_expand()
            if cand:
                self.expand(*cand)
                return "work"
        cand = self.next_pinpoint()
        if cand:
            self.pinpoint(*cand)
            return "work"
        if pending:
            self.process_one(*self.best_pending())
            return "work"
        if self.explore():
            return "work"
        return "wait"

    # -- screener thread -----------------------------------------------------------------
    def _screener_loop(self) -> None:
        con = dbm.connect(self.db_path)
        sc = Screener(self.screener_client, con, self.settings, self.focus, log=self.log,
                      rng=random.Random(self.rng.random()))
        errors = 0
        apex_tried = False
        try:
            while not self.stop.is_set():
                try:
                    if not apex_tried:
                        apex_tried = True    # once per run, even if it fails
                        sc.ladder.seed_apex()
                    did = sc.step()
                    errors = 0
                except RiotKeyError:
                    raise
                except Exception as err:
                    _rollback(con)
                    if _busy(err):
                        self.stop.wait(2.0)   # the database is busy for a moment: try again
                        continue
                    # Anything else: note it, wait a little (longer if it repeats), carry on.
                    errors += 1
                    report_error(self.log, self.error_log, "player checker", err)
                    self.stop.wait(min(120, 2 * self.error_wait * errors))
                    continue
                if did:
                    self.state["exhausted"] = False
                    self.state["checked"] = sc.checked
                else:
                    self.state["exhausted"] = True
                    self.stop.wait(self.idle_wait)
        except RiotKeyError as err:
            self.state["error"] = str(err)
        except Exception as err:  # only if reporting the error itself failed
            self.state["error"] = f"The player checker stopped: {err}"
        finally:
            self.state["exhausted"] = True
            con.close()

    def _backlog(self) -> int:
        q = ",".join("?" * len(PLUS_TIERS))
        return self.con.execute(
            f"SELECT COUNT(*) FROM players WHERE tier IS NULL OR (screened = 0 AND tier IN ({q}))"
            " OR (screened = 0 AND mid_seen = 1)", PLUS_TIERS).fetchone()[0]

    def status_line(self, start: float) -> str:
        window = dbm.now() - self.settings.crawl_days * 86400
        q = ",".join("?" * len(PLUS_TIERS))
        confirmed = self.con.execute(
            f"SELECT COUNT(*) FROM players WHERE focus_hits >= 1 AND tier IN ({q})", PLUS_TIERS).fetchone()[0]
        mains = self.con.execute(
            f"SELECT COUNT(*) FROM players WHERE focus_share > 0 AND focus_last >= ? AND tier IN ({q})",
            (window, *PLUS_TIERS)).fetchone()[0]
        checked = self.con.execute("SELECT COUNT(*) FROM players WHERE screened = 1").fetchone()[0]
        total = self.con.execute(
            "SELECT COUNT(DISTINCT match_id) FROM participants WHERE champ = ?", (self.focus,)).fetchone()[0]
        pending = self.con.execute("SELECT COUNT(*) FROM pending").fetchone()[0]
        rate = self.stored / max(1e-9, (time.time() - start) / 3600)
        now = time.time()
        self._rate_hist.append((now, self.stored))
        self._rate_hist = [(t, n) for t, n in self._rate_hist if now - t <= 600]
        t0, n0 = self._rate_hist[0]
        recent = (self.stored - n0) / ((now - t0) / 3600) if now - t0 >= 120 else rate
        hit = f"{self.hits / self.matches_checked:.0%}" if self.matches_checked else "-"
        mids = self.con.execute("SELECT COUNT(*) FROM players WHERE mid_seen = 1 AND screened = 0").fetchone()[0]
        return (f"[{time.strftime('%H:%M:%S')}] stored {self.stored} new ({total} total)"
                f" | last 10 min ~{recent:.0f}/h (since start ~{rate:.0f}/h)"
                f" | hit rate {hit} | queued {pending} | players: {mains} play it, {confirmed} confirmed"
                f" (checked {checked}, mids to check {mids})")

    def _upgrade(self) -> None:
        """First run of this mode or of a newer player rule: clean up what the old one left."""
        changed = False
        if dbm.get_meta(self.con, "focus") != str(self.focus):
            # Match IDs queued by another mode mostly lack the champion; players crawled in
            # that mode should be usable right away (games already stored cost nothing).
            self.con.execute("UPDATE players SET last_crawled = 0")
            dbm.set_meta(self.con, "focus", self.focus)
            changed = True
        if dbm.get_meta(self.con, "screen_version") != SCREEN_VERSION:
            # Players checked with the older "played it lately" rule are checked again with
            # the top-5 rule, and the queue that rule produced is dropped.
            self.con.execute("UPDATE players SET screened = 0 WHERE screened = 1 AND focus_points > 0")
            self.con.execute("UPDATE players SET stage = 0 WHERE focus_hits = 0")
            # Confirmed players whose queue an older, stricter rule dropped: queue them again
            # (games already checked are known and cost nothing).
            self.con.execute("UPDATE players SET last_crawled = 0 WHERE focus_hits >= 1")
            dbm.set_meta(self.con, "screen_version", SCREEN_VERSION)
            changed = True
        if changed:
            self.con.execute("DELETE FROM pending")
        self.con.commit()

    def run(self, hours: float | None = None, max_matches: int | None = None) -> None:
        start = time.time()
        last_log = 0.0
        self.log(f"Starting crawler for games with champion {self.focus} "
                 "(Ctrl+C to stop; it resumes where it left off).")
        self._upgrade()
        thread = threading.Thread(target=self._screener_loop, name="screener", daemon=True)
        thread.start()
        waiting_logged = False
        last_pool = 0.0
        errors = 0
        try:
            while True:
                if self.state["error"]:
                    self.log(f"\n{self.state['error']}")
                    sys.exit(2)
                if hours and time.time() - start > hours * 3600:
                    self.log("Time limit reached.")
                    break
                if max_matches and self.stored >= max_matches:
                    self.log("Match limit reached.")
                    break
                try:
                    result = self.step_focus()
                    if result == "wait":
                        if self.state["exhausted"] and self._backlog() == 0 and self.step_focus() == "wait":
                            self.log("Nothing left to crawl right now (all players checked recently).")
                            break
                        if not waiting_logged:
                            self.log("  waiting for the player checker...")
                            waiting_logged = True
                        time.sleep(1.0)
                    else:
                        waiting_logged = False
                    errors = 0
                except RiotKeyError:
                    raise
                except Exception as err:
                    _rollback(self.con)
                    if _busy(err):
                        time.sleep(2.0)   # the database is busy for a moment: try again
                        continue
                    # Anything else: note it, wait a little (longer if it repeats), carry on.
                    errors += 1
                    report_error(self.log, self.error_log, "crawler", err)
                    time.sleep(min(60, self.error_wait * errors))
                    continue
                if time.time() - last_log > 30:
                    last_log = time.time()
                    try:
                        mark_key_working(self.con)
                        self.con.commit()
                        self.log(self.status_line(start))
                        if time.time() - last_pool >= POOL_LOG_S:
                            last_pool = time.time()
                            for line in self.pool_lines():
                                self.log(line)
                    except Exception as err:   # a status line must never stop the crawler
                        _rollback(self.con)
                        if not _busy(err):
                            report_error(self.log, self.error_log, "status line", err)
        except KeyboardInterrupt:
            self.log("\nStopped. Run the same command to continue.")
        except RiotKeyError as err:
            self.log(f"\n{err}")
            sys.exit(2)
        finally:
            self.stop.set()
            thread.join(timeout=5)
            self.con.commit()
        total = self.con.execute(
            "SELECT COUNT(DISTINCT match_id) FROM participants WHERE champ = ?", (self.focus,)).fetchone()[0]
        self.log(f"Done: {total} games with this champion in the database. Next: python -m cbl build")
