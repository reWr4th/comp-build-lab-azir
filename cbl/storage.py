"""Keeping the database small.

Only the newest patches are used (the build reads the 2 newest), so games of older patches
are removed, and so are games without the champion in the focus role (FOCUS_ROLE, mid):
by the crawler on its own, and by `python -m cbl prune`, which also gives the freed space
back to the disk. A removed game leaves a small record in `pruned` (its ID, date, rank and
whether it counted as a game with the champion in the focus role), so the crawler never
downloads it again and the pool status still counts it.

SQLite doesn't shrink its file when rows are deleted: the space is reused by new games, so
the file stops growing, but only a VACUUM (in `prune`, with the crawler stopped) makes it
smaller.
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from . import db as dbm
from . import pool
from .config import ROLE_LABELS, Settings, patch_key

ALIVE_KEY = "crawler_alive"
ALIVE_S = 120                  # a crawler that wrote its heartbeat this recently is running
CHUNK = 500                    # games removed per transaction (a running crawler waits less)
PRUNED_KEEP_S = 90 * 86400     # records of removed games are kept this long
MARGIN_S = 2 * 86400           # checked-game IDs are kept this long past the crawl window
GAME_ID = "CAST(substr(match_id, instr(match_id, '_') + 1) AS INTEGER)"
SERVER = "lower(substr(match_id, 1, instr(match_id, '_') - 1))"

# Rough bytes per row on disk, indexes included (measured with SQLite's dbstat).
ROW_BYTES = {"participants": 133, "players": 275, "skipped": 67, "pruned": 45, "derived": 336}


def mark_alive(con: sqlite3.Connection) -> None:
    dbm.set_meta(con, ALIVE_KEY, dbm.now())
    con.commit()


def mark_stopped(con: sqlite3.Connection) -> None:
    try:
        dbm.set_meta(con, ALIVE_KEY, 0)
        con.commit()
    except sqlite3.Error:
        pass


def crawler_running(con: sqlite3.Connection) -> bool:
    return dbm.now() - int(dbm.get_meta(con, ALIVE_KEY, "0") or 0) < ALIVE_S


def keep_count(settings: Settings) -> int:
    """Patches the crawler keeps (0 = keep everything). Never fewer than the build uses."""
    if settings.keep_patches <= 0:
        return 0
    return max(settings.keep_patches, settings.stats_patches)


def patches(con: sqlite3.Connection) -> list[str]:
    return sorted((p for (p,) in con.execute("SELECT DISTINCT patch FROM matches") if p and p != "unknown"),
                  key=patch_key)


def kept_patches(con: sqlite3.Connection, keep: int, live: str | None = None) -> list[str]:
    """The `keep` newest patches, counting `live` (the patch out now, from Data Dragon) even
    with no games of it yet: once the limit (MAX_GAMES) is reached nothing new is stored, so
    a new patch would never show up in the database otherwise."""
    every = set(patches(con)) | ({live} if live and live != "unknown" else set())
    return sorted(every, key=patch_key)[-keep:] if keep > 0 else sorted(every, key=patch_key)


def old_patches(con: sqlite3.Connection, keep: int, live: str | None = None) -> list[str]:
    kept = set(kept_patches(con, keep, live))
    return [p for p in patches(con) if p not in kept]


def limit_line(con: sqlite3.Connection, settings: Settings) -> str | None:
    """'Azir in mid: 40,000 games of 65,536 (61.0%), the limit (MAX_GAMES)'."""
    if not settings.focus_champ:
        return None
    n = pool.focus_games(con, settings.focus_champ, settings.focus_role)
    who = pool.with_role(settings.focus_champ, settings.focus_role)
    if not settings.max_games:
        return f"{who}: {n:,} games (no limit: MAX_GAMES=0)"
    full = " - full: nothing more is collected until prune makes room" if n >= settings.max_games else ""
    return f"{who}: {n:,} games of {settings.max_games:,} ({n / settings.max_games:.1%}), the limit (MAX_GAMES){full}"


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def _remove(con: sqlite3.Connection, ids: list[str], focus: int, role: str, derived: bool) -> int:
    """Remove these games (one transaction); a record of each stays in `pruned`."""
    q = ",".join("?" * len(ids))
    has, hargs = pool.has_focus("m", focus, role)
    con.execute("INSERT OR REPLACE INTO pruned(match_id, created, tier, focus)"
                f" SELECT m.match_id, m.created, m.tier, CASE WHEN {has} THEN ? ELSE 0 END"
                f" FROM matches m WHERE m.match_id IN ({q})", (*hargs, focus, *ids))
    con.execute(f"DELETE FROM participants WHERE match_id IN ({q})", ids)
    if derived:
        con.execute(f"DELETE FROM derived WHERE match_id IN ({q})", ids)
    con.execute(f"DELETE FROM matches WHERE match_id IN ({q})", ids)
    con.commit()
    return len(ids)


def remove_patches(con: sqlite3.Connection, old: list[str], focus: int, role: str = "") -> int:
    """Remove the games of `old` patches."""
    derived = _table_exists(con, "derived")
    total = 0
    for patch in old:
        while True:
            ids = [r[0] for r in con.execute("SELECT match_id FROM matches WHERE patch = ? LIMIT ?", (patch, CHUNK))]
            if not ids:
                break
            total += _remove(con, ids, focus, role, derived)
    return total


def remove_other_roles(con: sqlite3.Connection, focus: int, role: str) -> tuple[int, int]:
    """Remove the games without the champion in `role` (e.g. Azir top, or games without Azir
    brought from the original version). Returns (removed, of which with it in another role)."""
    if not focus or not role:
        return 0, 0
    has, hargs = pool.has_focus("m", focus, role)
    anywhere, aargs = pool.has_focus("m", focus)
    ids = [r[0] for r in con.execute(f"SELECT m.match_id FROM matches m WHERE NOT {has}", hargs)]
    other = con.execute(f"SELECT COUNT(*) FROM matches m WHERE NOT {has} AND {anywhere}",
                        (*hargs, *aargs)).fetchone()[0]
    derived = _table_exists(con, "derived")
    for i in range(0, len(ids), CHUNK):
        _remove(con, ids[i:i + CHUNK], focus, role, derived)
    return len(ids), other


def role_note(focus: int, role: str, removed: int, other: int) -> str:
    name = pool.CHAMP_NAMES.get(focus, f"champion {focus}")
    why = ([f"{other:,} with {name} in another role"] if other else []) + \
          ([f"{removed - other:,} without {name}"] if removed > other else [])
    return f"Removed {removed:,} games without {name} in {ROLE_LABELS[role].lower()} ({', '.join(why)})"


def tidy(con: sqlite3.Connection, crawl_days: int) -> int:
    """Remove bookkeeping no run needs again: IDs of checked games older than the crawl window
    (the crawler never looks that far back) and old records of removed games. Skipped games
    keep no date, but match IDs grow with time on each server, so the newest stored or
    removed game older than the window marks where to cut on that server."""
    cutoff = dbm.now() - crawl_days * 86400 - MARGIN_S
    cuts = con.execute(
        f"SELECT {SERVER}, MAX({GAME_ID}) FROM (SELECT match_id, created FROM matches"
        " UNION ALL SELECT match_id, created FROM pruned) WHERE created < ? GROUP BY 1", (cutoff,)).fetchall()
    removed = 0
    for server, cut in cuts:
        if server and cut:
            removed += con.execute(f"DELETE FROM skipped WHERE {SERVER} = ? AND {GAME_ID} <= ?",
                                   (server, cut)).rowcount
    con.execute("DELETE FROM pruned WHERE created < ?", (dbm.now() - PRUNED_KEEP_S,))
    con.commit()
    return removed


def auto_prune(con: sqlite3.Connection, settings: Settings, log) -> int:
    """What the crawler does on its own (at the start and every few hours)."""
    total = 0
    focus, role = settings.focus_champ, settings.focus_role
    removed, other = remove_other_roles(con, focus, role)
    if removed:
        log(role_note(focus, role, removed, other) + " (FOCUS_ROLE in .env).")
        total += removed
    keep = keep_count(settings)
    old = old_patches(con, keep) if keep else []
    n = remove_patches(con, old, focus, role) if old else 0
    if n:
        log(f"Removed {n:,} games of patch {', '.join(old)} to save space (only the {keep} newest"
            f" patches are kept: KEEP_PATCHES in .env).")
        total += n
    tidy(con, settings.crawl_days)
    return total


def file_sizes(path: Path) -> tuple[int, int]:
    """(database file, write-ahead file) in bytes."""
    path = Path(path)
    wal = Path(f"{path}-wal")
    return (path.stat().st_size if path.exists() else 0), (wal.stat().st_size if wal.exists() else 0)


def compact(path: Path) -> str | None:
    """Rewrite the database without its empty space and empty the write-ahead file.
    Returns None if done, else why not."""
    con = sqlite3.connect(str(path), timeout=10)
    try:
        con.execute("VACUUM")
        for _ in range(10):
            busy = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
            if not busy:
                break
            time.sleep(1)
        return None
    except sqlite3.OperationalError as err:
        if "locked" in str(err) or "busy" in str(err):
            return "the database is in use (stop the crawler and the app, then run it again)"
        return str(err)
    finally:
        con.close()


def mb(n: float) -> str:
    return f"{n / 1e6:,.1f} MB" if n < 1e7 else f"{n / 1e6:,.0f} MB"


def report(con: sqlite3.Connection, path: Path) -> list[str]:
    """Where the space goes: exact file sizes and empty space, rough split of the rest."""
    db_size, wal = file_sizes(path)
    page = con.execute("PRAGMA page_size").fetchone()[0]
    free = con.execute("PRAGMA freelist_count").fetchone()[0] * page
    count = lambda t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] if _table_exists(con, t) else 0
    blobs = con.execute("SELECT COALESCE(SUM(LENGTH(frames) + LENGTH(pgold) + LENGTH(pur)), 0),"
                        " COUNT(*) FROM matches").fetchone()
    games = 1.25 * blobs[0] + 200 * blobs[1] + ROW_BYTES["participants"] * count("participants")
    players = ROW_BYTES["players"] * count("players")
    other = ROW_BYTES["skipped"] * count("skipped") + ROW_BYTES["pruned"] * count("pruned")
    build = ROW_BYTES["derived"] * count("derived")
    lines = [f"Storage: {mb(db_size + wal)} on disk (database {mb(db_size)}"
             + (f", of which {mb(free)} is empty space" if free >= 1e6 else "")
             + (f"; write-ahead file {mb(wal)}" if wal >= 1e6 else "") + ")",
             f"  roughly: games {mb(games)} ({blobs[1]:,}), players {mb(players)}, checked games {mb(other)},"
             f" build tables {mb(build)}"]
    removed = count("pruned")
    if removed:
        lines.append(f"  {removed:,} games removed (old patches, or without the champion in its role;"
                     " only their IDs are kept)")
    return lines
