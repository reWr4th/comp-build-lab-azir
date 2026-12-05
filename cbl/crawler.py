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
from . import pool, storage
from .config import (APEX_TIERS, DIVISION_TIERS, DIVISIONS, PLATFORM_LABELS, RANKED_SOLO_QUEUE,
                     REGION_OF, ROLE_LABELS, Settings, platform_of)
from .parse import PARSER_VERSION, SkipMatch, check_match, parse, role_of
from .riot import RiotClient, RiotHTTPError, RiotKeyError, say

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
                 log=None, rng: random.Random | None = None, platform: str | None = None):
        self.client = client
        self.con = con
        self.settings = settings
        self.log = log or say
        self.rng = rng or random.Random()
        self.stored = 0
        self.skipped = 0
        self.reject_reason = pool.CHECKED    # set by _accept: why the last match was turned down
        self.limit: GameLimit | None = None  # MAX_GAMES, shared by the regions of a run
        self.error_log: Path | None = None   # where report_error writes the details
        # the server whose ladders this crawler reads (euw1, kr, ...)
        self.platform = platform or getattr(client, "platform", None) or settings.platform
        dbm.adopt_platforms(con, settings.platform)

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
                rows.append((puuid, tier, self.platform))
        self.con.executemany("INSERT OR IGNORE INTO players(puuid, tier, platform) VALUES (?, ?, ?)", rows)
        self.con.commit()
        return len(rows)

    def seed_apex(self) -> None:
        key = f"apex_seeded:{self.platform}"
        last = int(dbm.get_meta(self.con, key, "0") or 0)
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
        dbm.set_meta(self.con, key, dbm.now())
        self.con.commit()

    def _next_page(self, tiers) -> tuple | None:
        """Next unfetched ladder page among `tiers` (page 1 of every division, then page 2...)."""
        done = {(t, d, p) for t, d, p in self.con.execute(
            "SELECT tier, division, page FROM ladder_pages WHERE platform = ?", (self.platform,))}
        exhausted = {(t, d) for t, d in self.con.execute(
            "SELECT tier, division FROM ladder_pages WHERE platform = ? AND n = 0", (self.platform,))}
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
        self.con.execute("INSERT OR REPLACE INTO ladder_pages VALUES (?,?,?,?,?,?)",
                         (self.platform, tier, div, page, dbm.now(), len(entries)))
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
                    "SELECT puuid, tier FROM players WHERE tier = ? AND platform = ? AND last_crawled = 0"
                    " ORDER BY RANDOM() LIMIT 1", (tier, self.platform)).fetchone()
                if row:
                    return row
                if tier in DIVISION_TIERS and self.seed_next_page([tier]):
                    continue
                break
            row = self.con.execute(
                "SELECT puuid, tier FROM players WHERE tier = ? AND platform = ? AND last_crawled < ?"
                " ORDER BY last_crawled LIMIT 1", (tier, self.platform, cutoff)).fetchone()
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
                " UNION ALL SELECT 1 FROM pending WHERE match_id=? UNION ALL SELECT 1 FROM pruned WHERE match_id=?",
                (mid, mid, mid, mid)).fetchone()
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
            return self._skip(match_id, self.reject_reason)
        if self.limit is not None and not self.limit.take():
            return None     # no room (MAX_GAMES): it stays queued until prune makes room
        stored = False
        try:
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
            stored = True
            self.stored += 1
        finally:
            if self.limit is not None:
                self.limit.release(stored)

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
                    storage.mark_alive(self.con)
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
            storage.mark_stopped(self.con)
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
PRUNE_EVERY_S = 6 * 3600      # remove games of old patches (KEEP_PATCHES) this often
TOTAL_LINE_S = 60             # the "All servers" line, with several regions


class GameLimit:
    """MAX_GAMES: how many games with the champion (in the focus role) the database may hold.
    Shared by all regions of a run. A slot is reserved before a game's timeline is downloaded
    and kept only if the game is stored, so together the regions stop exactly at the limit."""

    def __init__(self, limit: int, stored: int):
        self.limit = max(0, int(limit or 0))     # 0 = no limit
        self.stored = stored                     # games in the database (counted at the start)
        self.reserved = 0                        # games being downloaded right now
        self.lock = threading.Lock()

    def full(self) -> bool:
        return bool(self.limit) and self.stored >= self.limit

    def room(self) -> bool:
        """A slot is free now (all of them may be reserved by other regions for a moment)."""
        return not self.limit or self.stored + self.reserved < self.limit

    def take(self) -> bool:
        with self.lock:
            if not self.room():
                return False
            self.reserved += 1
            return True

    def release(self, stored: bool) -> None:
        with self.lock:
            self.reserved -= 1
            self.stored += int(stored)

    def progress(self, total: int | None = None) -> str:
        """'40,000 of 65,536 in total (61.0%)'."""
        total = self.stored if total is None else total
        if not self.limit:
            return f"{total:,} total"
        return f"{total:,} of {self.limit:,} in total ({total / self.limit:.1%})"


def limit_message(limit: int, who: str) -> str:
    return (f"Reached the limit of {limit:,} games with {who} (MAX_GAMES in .env): nothing more is"
            " collected until there's room. When a new patch comes out, run python -m cbl prune to"
            " remove the oldest one (or python -m cbl prune --keep 2 to make room now).")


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
    """Finds players of the focus champion on one server. Uses only that server's own host
    (euw1, kr...), whose request budget is separate from the match data host's."""

    def __init__(self, client: RiotClient, con: sqlite3.Connection, settings: Settings, focus: int,
                 log=None, rng: random.Random | None = None, platform: str | None = None):
        self.client = client
        self.con = con
        self.focus = focus
        self.rng = rng or random.Random()
        self.log = log or say
        self.platform = platform or getattr(client, "platform", None) or settings.platform
        self.ladder = Crawler(client, con, settings, log=self.log, rng=self.rng, platform=self.platform)
        self.checked = 0
        # pool status measurements, for the home server only (see cbl/pool.py)
        self.meter = (pool.PoolMeter(client, con, settings, log=self.log, platform=self.platform)
                      if self.platform == settings.platform else None)

    def step(self) -> bool:
        """One check. Returns False when there is nobody left to check."""
        if self.meter and self.meter.step():
            return True
        row = self.con.execute("SELECT puuid FROM players WHERE tier IS NULL AND platform = ? LIMIT 1",
                               (self.platform,)).fetchone()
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
            " AND platform = ? ORDER BY focus_last DESC LIMIT 1", (*PLUS_TIERS, self.platform)).fetchone()
        if row:
            return row
        # Then players seen in mid lane in downloaded games (newest first).
        row = self.con.execute(
            "SELECT puuid, tier FROM players WHERE screened = 0 AND mid_seen = 1 AND platform = ?"
            " ORDER BY rowid DESC LIMIT 1", (self.platform,)).fetchone()
        if row:
            return row
        for tier in weighted_tier_order(self.rng):
            for _ in range(2):
                row = self.con.execute(
                    "SELECT puuid, tier FROM players WHERE tier = ? AND platform = ? AND screened = 0"
                    " ORDER BY RANDOM() LIMIT 1", (tier, self.platform)).fetchone()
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
    """Crawls the servers of one world region, which share that region's match budget: a work
    loop for the matches, plus one player checker thread per server (each server has its own
    budget for ladders and mastery). run_world() runs several regions side by side."""

    def __init__(self, client: RiotClient, con: sqlite3.Connection, settings: Settings,
                 log=None, rng: random.Random | None = None, screener_client: RiotClient | None = None,
                 db_path: Path | None = None, idle_wait: float = 20.0, platforms: list | None = None,
                 screener_clients: dict | None = None, tag: str = ""):
        platforms = list(platforms or [settings.platform])
        super().__init__(client, con, settings, log, rng, platform=platforms[0])
        if db_path is None:
            raise ValueError("FocusCrawler needs db_path (each thread opens its own connection)")
        self.focus = settings.focus_champ
        self.role = settings.focus_role          # MIDDLE: only games with the champion in mid
        self.scout_role = self.role or FOCUS_ROLE
        self.platforms = platforms
        self.region = REGION_OF.get(platforms[0], settings.region)
        self.prefixes = [p.upper() for p in platforms]          # match IDs start with the server
        self.screener_clients = screener_clients or {p: (screener_client or client) for p in platforms}
        self.tag = tag                  # region name in multi-region runs ("" with one region)
        self.db_path = db_path
        self.idle_wait = idle_wait
        self.error_log = Path(db_path).parent / "crawler_errors.log"
        self.error_wait = 5.0   # seconds to wait after an unexpected error (more if it repeats)
        self.stop = threading.Event()
        self.state = {"exhausted": False, "error": None}
        self.checker_idle = {p: False for p in platforms}
        self.finished = False
        # shared by all regions of a run (run_world): every client, and servers refusing the key
        self.world = {"clients": [client, *self.screener_clients.values()], "refused": set(),
                      "servers": len(platforms)}
        self.status_every = 30.0       # seconds between status lines
        self.matches_checked = 0
        self.hits = 0
        self.dropped = 0
        self.explored = 0
        self._rate_hist: list[tuple[float, int]] = []

    def pool_lines(self) -> list[str]:
        return pool.pool_lines(self.con, self.focus, self.settings.crawl_days, platform=self.settings.platform,
                               role=self.role)

    def _focus_total(self, where: str = "1", args: tuple = ()) -> int:
        """Stored games with the champion (in the focus role)."""
        role = " AND role = ?" if self.role else ""
        return self.con.execute(
            f"SELECT COUNT(DISTINCT match_id) FROM participants WHERE champ = ?{role} AND {where}",
            (self.focus, *((self.role,) if self.role else ()), *args)).fetchone()[0]

    # -- this region's rows ----------------------------------------------------------------
    def _servers(self) -> tuple[str, list]:
        """SQL condition: a player of this region's servers."""
        return f"platform IN ({','.join('?' * len(self.platforms))})", list(self.platforms)

    def _matches_here(self, col: str = "match_id") -> tuple[str, list]:
        """SQL condition: a match ID of this region's servers (EUW1_..., KR_...)."""
        return (f"substr({col}, 1, instr({col}, '_') - 1) IN ({','.join('?' * len(self.prefixes))})",
                list(self.prefixes))

    def _pending_count(self) -> int:
        cond, args = self._matches_here()
        return self.con.execute(f"SELECT COUNT(*) FROM pending WHERE {cond}", args).fetchone()[0]

    # -- hooks ---------------------------------------------------------------------------
    def _accept(self, match: dict, source: str | None) -> bool:
        parts = (match.get("info") or {}).get("participants") or []
        mine = [p for p in parts if int(p.get("championId", 0)) == self.focus]
        # Only games with the champion in the focus role count (Riot's match lists can't be
        # filtered, so this is decided here, before the timeline is downloaded).
        has = any(not self.role or role_of(p) == self.role for p in mine)
        self.reject_reason = pool.OTHER_ROLE if mine and not has else pool.CHECKED
        server = platform_of((match.get("metadata") or {}).get("matchId")) or self.platform
        # Mid laners of this (Plat+) game: likely players of a mid champion, checked first.
        mids = [(p["puuid"], UNVERIFIED, server) for p in parts
                if p.get("puuid") and (p.get("teamPosition") or "").upper() == self.scout_role
                and int(p.get("championId", 0)) != self.focus]
        if mids:
            self.con.executemany(
                "INSERT OR IGNORE INTO players(puuid, tier, mid_seen, platform) VALUES (?, ?, 1, ?)", mids)
            self.con.executemany("UPDATE players SET mid_seen = 1 WHERE puuid = ?", [(m[0],) for m in mids])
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
        server = platform_of((match.get("metadata") or {}).get("matchId")) or self.platform
        for p in info.get("participants") or []:
            puuid = p.get("puuid")
            if int(p.get("championId", 0)) != self.focus or not puuid:
                continue
            # This player just played the champion in a ranked game: a confirmed player.
            # New ones get their rank checked by the screener before they are used.
            self.con.execute(
                "INSERT OR IGNORE INTO players(puuid, tier, focus_last, focus_seen, focus_hits, platform)"
                " VALUES (?, NULL, ?, 1, 1, ?)", (puuid, when, server))
            self.con.execute(
                "UPDATE players SET focus_last = MAX(focus_last, ?), focus_hits = MAX(focus_hits, 1),"
                " focus_seen = MAX(focus_seen, 1) WHERE puuid = ?", (when, puuid))

    # -- choosing players ----------------------------------------------------------------
    def next_expand(self):
        """A confirmed ranked player of the champion whose history should be (re)queued."""
        window = dbm.now() - self.settings.crawl_days * 86400
        cutoff = dbm.now() - self.settings.recrawl_hours * 3600
        fast = dbm.now() - FAST_REVISIT_S
        servers, sargs = self._servers()
        for tier in weighted_tier_order(self.rng):
            row = self.con.execute(
                f"SELECT puuid, tier FROM players WHERE tier = ? AND {servers} AND focus_hits >= 1"
                " AND focus_last >= ? AND (focus_seen < ? OR focus_hits >= focus_seen * ?)"
                " AND (stage < 2 OR last_crawled < ?"
                "      OR (last_crawled < ? AND focus_hits >= focus_seen * ?))"
                " ORDER BY (stage < 2) DESC, CAST(focus_hits AS REAL) / MAX(focus_seen, 1) DESC,"
                " focus_points DESC LIMIT 1",
                (tier, *sargs, window, MIN_SEEN_FOR_RATE, MIN_HIT_RATE, cutoff, fast,
                 FAST_REVISIT_RATE)).fetchone()
            if row:
                return row
        return None

    def next_pinpoint(self):
        """A player with the champion in their top 5 who played it lately, not tried yet."""
        window = dbm.now() - self.settings.crawl_days * 86400
        servers, sargs = self._servers()
        for tier in weighted_tier_order(self.rng):
            row = self.con.execute(
                f"SELECT puuid, tier, focus_last FROM players WHERE tier = ? AND {servers} AND stage = 0"
                " AND focus_share > 0 AND focus_last >= ? AND focus_hits = 0"
                " ORDER BY focus_share DESC, focus_last DESC LIMIT 1", (tier, *sargs, window)).fetchone()
            if row:
                return row
        return None

    def _queue(self, ids, tier: str, source: str) -> int:
        new = 0
        for mid in ids:
            known = self.con.execute(
                "SELECT 1 FROM matches WHERE match_id=? UNION ALL SELECT 1 FROM skipped WHERE match_id=?"
                " UNION ALL SELECT 1 FROM pending WHERE match_id=? UNION ALL SELECT 1 FROM pruned WHERE match_id=?",
                (mid, mid, mid, mid)).fetchone()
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
        self.con.commit()    # never hold the write lock during a download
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
        """Next queued match of this region: from the player most likely to have the champion
        in his games. (hits + 1) / (seen + 2) gives new players 50%; random exploration games
        come last."""
        here, hargs = self._matches_here("p.match_id")
        return self.con.execute(
            "SELECT p.match_id, p.tier, p.source FROM pending p LEFT JOIN players pl ON pl.puuid = p.source"
            f" WHERE {here}"
            " ORDER BY CASE WHEN p.source IS NULL THEN ?"
            " ELSE (COALESCE(pl.focus_hits, 0) + 1.0) / (COALESCE(pl.focus_seen, 0) + 2.0) END DESC,"
            " p.added, p.rowid"
            " LIMIT 1", (*hargs, EXPLORE_RATE)).fetchone()

    def explore(self) -> bool:
        """Nothing better to do: queue recent games of a random Plat+ player."""
        cutoff = dbm.now() - self.settings.recrawl_hours * 3600
        servers, sargs = self._servers()
        for tier in weighted_tier_order(self.rng):
            row = self.con.execute(
                f"SELECT puuid FROM players WHERE tier = ? AND {servers} AND last_crawled < ? AND focus_hits = 0"
                " ORDER BY RANDOM() LIMIT 1", (tier, *sargs, cutoff)).fetchone()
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
        pending = self._pending_count()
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

    # -- player checker threads (one per server) ---------------------------------------------
    def _screener_loop(self, platform: str | None = None, seed: float | None = None) -> None:
        platform = platform or self.platforms[0]
        name = PLATFORM_LABELS.get(platform, platform)
        log = (lambda msg: self.log(f"  [{name}] {msg.strip()}")) if self.tag else self.log
        con = None
        errors = 0
        apex_tried = False
        try:
            con = dbm.connect(self.db_path)
            sc = Screener(self.screener_clients[platform], con, self.settings, self.focus, log=log,
                          rng=random.Random(seed if seed is not None else self.rng.random()), platform=platform)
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
                    report_error(log, self.error_log, "player checker", err)
                    self.stop.wait(min(120, 2 * self.error_wait * errors))
                    continue
                self.checker_idle[platform] = not did
                self.state["exhausted"] = all(self.checker_idle.values())
                if not did:
                    self.stop.wait(self.idle_wait)
        except RiotKeyError as err:
            if self._only_this_server(platform):
                log("Riot refuses this server's requests, though the key works on the others:"
                    f" leaving {name} out of this run (PLATFORMS in .env picks the servers).")
            else:
                self.state["error"] = str(err)
        except Exception as err:  # only if reporting the error itself failed
            self.state["error"] = f"The player checker ({name}) stopped: {err}"
        finally:
            self.checker_idle[platform] = True
            self.state["exhausted"] = all(self.checker_idle.values())
            if con is not None:
                con.close()

    def _only_this_server(self, platform: str, wait: float = 30.0) -> bool:
        """After Riot refused the key (401/403) on one server: True if the key works on the
        other servers, so only this one refuses it (it's left out); False if it's the key
        itself (refused everywhere, or no other server to compare with)."""
        world = self.world
        world["refused"].add(platform)
        mine = self.screener_clients.get(platform)
        deadline = time.time() + wait
        while world["servers"] > len(world["refused"]):
            if any(getattr(c, "accepted", 0) for c in world["clients"] if c is not mine):
                return True
            if self.stop.is_set() or time.time() > deadline:
                break
            self.stop.wait(0.5)
        return False

    def _backlog(self) -> int:
        q = ",".join("?" * len(PLUS_TIERS))
        servers, sargs = self._servers()
        return self.con.execute(
            f"SELECT COUNT(*) FROM players WHERE {servers} AND (tier IS NULL"
            f" OR (screened = 0 AND tier IN ({q})) OR (screened = 0 AND mid_seen = 1))",
            (*sargs, *PLUS_TIERS)).fetchone()[0]

    def status_line(self, start: float) -> str:
        window = dbm.now() - self.settings.crawl_days * 86400
        q = ",".join("?" * len(PLUS_TIERS))
        servers, sargs = self._servers()
        confirmed = self.con.execute(
            f"SELECT COUNT(*) FROM players WHERE {servers} AND focus_hits >= 1 AND tier IN ({q})",
            (*sargs, *PLUS_TIERS)).fetchone()[0]
        mains = self.con.execute(
            f"SELECT COUNT(*) FROM players WHERE {servers} AND focus_share > 0 AND focus_last >= ? AND tier IN ({q})",
            (*sargs, window, *PLUS_TIERS)).fetchone()[0]
        checked = self.con.execute(f"SELECT COUNT(*) FROM players WHERE {servers} AND screened = 1",
                                   sargs).fetchone()[0]
        here, hargs = self._matches_here()
        total = self._focus_total(here, tuple(hargs))
        pending = self._pending_count()
        recent, rate = _rates(self._rate_hist, self.stored, start)
        hit = f"{self.hits / self.matches_checked:.0%}" if self.matches_checked else "-"
        mids = self.con.execute(f"SELECT COUNT(*) FROM players WHERE {servers} AND mid_seen = 1 AND screened = 0",
                                sargs).fetchone()[0]
        where = f" {self.tag}:" if self.tag else ""
        if not self.tag and self.limit is not None and self.limit.limit:
            total = f", {self.limit.progress()}"         # one region: its total is everything
        else:
            total = f" ({total} total)"
        return (f"[{time.strftime('%H:%M:%S')}]{where} stored {self.stored} new{total}"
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

    # -- the work loop of this region (its own thread in run_world) -------------------------
    def _work_loop(self, start: float) -> None:
        outer = self.con
        where = f"{self.tag}: " if self.tag else ""
        waiting_logged = False
        errors = 0
        last_log = 0.0
        try:
            self.con = dbm.connect(self.db_path)       # each thread uses its own connection
            while not self.stop.is_set():
                if self.limit is not None and not self.limit.room():
                    if self.limit.full():
                        break                          # MAX_GAMES reached: run_world says so
                    self.stop.wait(1.0)                # the last slots are being downloaded
                    continue
                try:
                    result = self.step_focus()
                    if result == "wait":
                        if self.state["exhausted"] and self._backlog() == 0 and self.step_focus() == "wait":
                            self.log(f"{where}Nothing left to crawl right now (all players checked recently).")
                            break
                        if not waiting_logged:
                            self.log(f"  {where}waiting for the player checker...")
                            waiting_logged = True
                        self.stop.wait(1.0)
                    else:
                        waiting_logged = False
                    errors = 0
                except RiotKeyError as err:
                    self.state["error"] = str(err)
                    break
                except Exception as err:
                    _rollback(self.con)
                    if _busy(err):
                        self.stop.wait(2.0)   # the database is busy for a moment: try again
                        continue
                    # Anything else: note it, wait a little (longer if it repeats), carry on.
                    errors += 1
                    report_error(self.log, self.error_log, f"{where}crawler", err)
                    self.stop.wait(min(60, self.error_wait * errors))
                    continue
                if time.time() - last_log > self.status_every:
                    last_log = time.time()
                    try:
                        mark_key_working(self.con)
                        self.con.commit()
                        self.log(self.status_line(start))
                    except Exception as err:   # a status line must never stop the crawler
                        _rollback(self.con)
                        if not _busy(err):
                            report_error(self.log, self.error_log, "status line", err)
        except Exception as err:  # only if reporting the error itself failed
            self.state["error"] = f"The crawler ({where.strip(': ') or 'main'}) stopped: {err}"
        finally:
            if self.con is not outer:
                try:
                    self.con.commit()
                    self.con.close()
                except sqlite3.Error:
                    pass
            self.con = outer             # the caller's connection again
            self.finished = True

    def run(self, hours: float | None = None, max_matches: int | None = None) -> None:
        run_world([self], hours=hours, max_matches=max_matches, log=self.log)


def _rates(hist: list, stored: int, start: float) -> tuple[float, float]:
    """(games per hour over the last 10 minutes, games per hour since the start); `hist`
    keeps the (time, count) points of the last 10 minutes between calls."""
    now = time.time()
    rate = stored / max(1e-9, (now - start) / 3600)
    hist.append((now, stored))
    hist[:] = [(t, n) for t, n in hist if now - t <= 600]
    t0, n0 = hist[0]
    return ((stored - n0) / ((now - t0) / 3600) if now - t0 >= 120 else rate), rate


def world_lines(con: sqlite3.Connection, settings: Settings, platforms: list) -> list[str]:
    """The 15-minute block: the home server's pool status and, with several servers, how many
    games with the champion each one gave."""
    lines = []
    role = settings.focus_role
    if settings.platform in platforms:
        lines += pool.pool_lines(con, settings.focus_champ, settings.crawl_days, platform=settings.platform,
                                 role=role)
    if len(platforms) > 1:
        by = pool.games_by_server(con, settings.focus_champ, dbm.now() - settings.crawl_days * 86400, role=role)
        name = pool.CHAMP_NAMES.get(settings.focus_champ, f"champion {settings.focus_champ}")
        if role:
            name += f" {ROLE_LABELS[role].lower()}"        # "Azir mid games by server"
        have = sorted((p for p in platforms if by.get(p)), key=lambda p: -by[p])
        line = (f"  {name} games by server (last {settings.crawl_days} days): "
                + (", ".join(f"{PLATFORM_LABELS.get(p, p.upper())} {by[p]:,}" for p in have) or "none yet"))
        if have and len(have) < len(platforms):
            rest = len(platforms) - len(have)
            line += f" (none yet on {rest} other server{'s' if rest > 1 else ''})"
        lines.append(line)
    return lines


_focus_games = pool.focus_games


def run_world(crawlers: list, hours: float | None = None, max_matches: int | None = None, log=None) -> None:
    """Run region crawlers side by side: each region's work loop and each server's player
    checker in its own thread. This thread prints the 15-minute block and handles Ctrl+C."""
    first = crawlers[0]
    log = log or first.log
    start = time.time()
    platforms = [p for c in crawlers for p in c.platforms]
    names = ", ".join(PLATFORM_LABELS.get(p, p.upper()) for p in platforms)
    log(f"Starting crawler for games with champion {first.focus}"
        + (f" on {len(platforms)} servers ({names})" if len(platforms) > 1 else "")
        + " (Ctrl+C to stop; it resumes where it left off).")
    con = first.con              # this thread's connection (the work loops open their own)
    first._upgrade()
    storage.mark_alive(con)
    storage.auto_prune(con, first.settings, log)
    who = pool.with_role(first.focus, first.role)
    limit = GameLimit(first.settings.max_games, _focus_games(con, first.focus, first.role))
    if limit.full():
        log(limit_message(limit.limit, who))
        storage.mark_stopped(con)
        log(f"Done: {limit.stored} games with {who} in the database. Next: python -m cbl build")
        return
    stop = threading.Event()
    world = {"clients": [x for c in crawlers for x in (c.client, *c.screener_clients.values())],
             "refused": set(), "servers": len(platforms)}
    checkers, workers = [], []
    for c in crawlers:
        c.stop = stop
        c.world = world
        c.limit = limit
        if len(crawlers) > 1:
            c.status_every = 60.0    # one line a minute per region, plus one for all of them
        for p in c.platforms:
            checkers.append(threading.Thread(target=c._screener_loop, args=(p, c.rng.random()),
                                             name=f"checker-{p}", daemon=True))
        workers.append(threading.Thread(target=c._work_loop, args=(start,), name=f"crawler-{c.region}",
                                        daemon=True))
    for t in checkers + workers:
        t.start()
    last_block = 0.0
    last_total = time.time()
    last_alive = last_prune = time.time()
    hist: list = []
    error = None
    try:
        while True:
            error = next((c.state["error"] for c in crawlers if c.state["error"]), None)
            if error or all(c.finished for c in crawlers):
                break
            if hours and time.time() - start > hours * 3600:
                log("Time limit reached.")
                break
            if max_matches and sum(c.stored for c in crawlers) >= max_matches:
                log("Match limit reached.")
                break
            if time.time() - last_alive >= 30:
                last_alive = time.time()
                try:
                    storage.mark_alive(con)      # tells `python -m cbl prune` the crawler runs
                    if time.time() - last_prune >= PRUNE_EVERY_S:
                        last_prune = time.time()
                        storage.auto_prune(con, first.settings, log)
                except Exception as err:   # housekeeping must never stop the crawler
                    _rollback(con)
                    if not _busy(err):
                        report_error(log, first.error_log, "cleanup", err)
            if len(crawlers) > 1 and time.time() - last_total >= TOTAL_LINE_S:
                last_total = time.time()
                try:
                    stored = sum(c.stored for c in crawlers)
                    recent, rate = _rates(hist, stored, start)
                    total = _focus_games(con, first.focus, first.role)
                    what = f", {limit.progress(total)}" if limit.limit else f" ({total:,} total)"
                    log(f"[{time.strftime('%H:%M:%S')}] All servers: stored {stored} new{what}"
                        f" | last 10 min ~{recent:.0f}/h (since start ~{rate:.0f}/h)")
                except Exception as err:   # a status line must never stop the crawler
                    _rollback(con)
                    if not _busy(err):
                        report_error(log, first.error_log, "status line", err)
            if time.time() - last_block >= POOL_LOG_S:
                last_block = time.time()
                try:
                    for line in world_lines(con, first.settings, platforms):
                        log(line)
                except Exception as err:   # a status line must never stop the crawler
                    _rollback(con)
                    if not _busy(err):
                        report_error(log, first.error_log, "pool status", err)
            time.sleep(0.5)
    except KeyboardInterrupt:
        log("\nStopped. Run the same command to continue.")
    finally:
        stop.set()
        deadline = time.time() + 5
        for t in workers + checkers:
            t.join(timeout=max(0.0, deadline - time.time()))
        storage.mark_stopped(con)
    if error:
        log(f"\n{error}")
        sys.exit(2)
    if limit.full():
        log(limit_message(limit.limit, who))
    total = _focus_games(con, first.focus, first.role)
    log(f"Done: {total} games with {who} in the database. Next: python -m cbl build")
