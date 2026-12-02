"""SQLite storage.

Raw timelines are ~1 MB each, far too big to keep for hundreds of thousands of games, so
the crawler keeps only what the pipeline needs, packed into small compressed blobs:
- frames: per-minute team counters (gold, xp, kills, towers, ...) for both teams
- pgold:  per-minute total gold of each of the 10 players
- pur:    every item purchase of each player with its time (undo already applied)
"""
from __future__ import annotations

import json
import sqlite3
import time
import zlib
from pathlib import Path

import numpy as np

SCHEMA_VERSION = 1

# Columns of the `frames` blob, one row per timeline frame (~1 per minute).
FRAME_COLS = [
    "ts", "gold100", "gold200", "xp100", "xp200", "kills100", "kills200",
    "towers100", "towers200", "inhibs100", "inhibs200", "dragons100", "dragons200",
    "barons100", "barons200", "elders100", "elders200", "grubs100", "grubs200",
    "heralds100", "heralds200",
]
FC = {name: i for i, name in enumerate(FRAME_COLS)}

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS players (
    puuid TEXT PRIMARY KEY,
    tier TEXT,
    last_crawled INTEGER DEFAULT 0,
    screened INTEGER DEFAULT 0,       -- focus champion mastery checked
    focus_points INTEGER DEFAULT 0,   -- mastery points on the focus champion
    focus_last INTEGER DEFAULT 0,     -- last time they played it (unix seconds)
    focus_seen INTEGER DEFAULT 0,     -- matches checked from their history
    focus_hits INTEGER DEFAULT 0,     -- ... of which had the focus champion
    focus_share REAL DEFAULT 0,       -- its share of the player's top-5 mastery (0 = not in top 5)
    stage INTEGER DEFAULT 0,          -- 0 new, 1 pinpointed, 2 history queued
    mid_seen INTEGER DEFAULT 0,       -- seen playing mid in a downloaded game (checked first)
    platform TEXT DEFAULT 'euw1'      -- the player's server (euw1, kr, na1...)
);
CREATE INDEX IF NOT EXISTS players_crawl ON players(last_crawled);
CREATE INDEX IF NOT EXISTS players_tier ON players(tier, last_crawled);

-- Ladder pages already read, per server. (Older databases had a "ladder" table for one
-- server; adopt_platforms() moves it here.)
CREATE TABLE IF NOT EXISTS ladder_pages (
    platform TEXT, tier TEXT, division TEXT, page INTEGER, fetched INTEGER, n INTEGER,
    PRIMARY KEY (platform, tier, division, page)
);

CREATE TABLE IF NOT EXISTS pending (
    match_id TEXT PRIMARY KEY,
    tier TEXT,
    added INTEGER,
    source TEXT
);

CREATE TABLE IF NOT EXISTS skipped (
    match_id TEXT PRIMARY KEY,
    reason TEXT
);

CREATE TABLE IF NOT EXISTS matches (
    match_id TEXT PRIMARY KEY,
    patch TEXT,
    created INTEGER,
    duration INTEGER,
    winner INTEGER,
    tier TEXT,
    frames BLOB,
    pgold BLOB,
    pur BLOB,
    parser INTEGER
);
CREATE INDEX IF NOT EXISTS matches_patch ON matches(patch);

-- Pool status (cbl/pool.py): size of each Plat+ ladder (division '' for the apex lists) and
-- a sample of ladder players whose wins + losses are read twice, a day apart.
CREATE TABLE IF NOT EXISTS pool_ladder (
    tier TEXT, division TEXT, size INTEGER, last_page INTEGER, measured INTEGER, sampled INTEGER DEFAULT 0,
    PRIMARY KEY (tier, division)
);
CREATE TABLE IF NOT EXISTS pool_activity (
    puuid TEXT PRIMARY KEY, tier TEXT, games0 INTEGER, t0 INTEGER, games1 INTEGER, t1 INTEGER
);

CREATE TABLE IF NOT EXISTS participants (
    match_id TEXT,
    pid INTEGER,
    team INTEGER,
    champ INTEGER,
    role TEXT,
    win INTEGER,
    spells TEXT,
    pstyle INTEGER,
    sstyle INTEGER,
    perks TEXT,
    shards TEXT,
    kills INTEGER, deaths INTEGER, assists INTEGER, gold INTEGER,
    PRIMARY KEY (match_id, pid)
);
CREATE INDEX IF NOT EXISTS participants_champ ON participants(champ, role);

-- Games of old patches removed to save space (cbl/storage.py): their ID, date, rank and
-- whether they had the focus champion, so they are never downloaded again and the pool
-- status still counts them.
CREATE TABLE IF NOT EXISTS pruned (
    match_id TEXT PRIMARY KEY, created INTEGER, tier TEXT, focus INTEGER DEFAULT 0
) WITHOUT ROWID;

-- The "derived" table is created by the build step (cbl/build.py).
"""


# Columns added after the first version: a database copied from the original Comp Build Lab
# gets them automatically.
MIGRATIONS = {
    "players": [("screened", "INTEGER DEFAULT 0"), ("focus_points", "INTEGER DEFAULT 0"),
                ("focus_last", "INTEGER DEFAULT 0"), ("focus_seen", "INTEGER DEFAULT 0"),
                ("focus_hits", "INTEGER DEFAULT 0"), ("focus_share", "REAL DEFAULT 0"),
                ("stage", "INTEGER DEFAULT 0"), ("mid_seen", "INTEGER DEFAULT 0"),
                ("platform", "TEXT DEFAULT 'euw1'")],
    "pending": [("source", "TEXT")],
}
LATE_INDEXES = """
CREATE INDEX IF NOT EXISTS players_screen ON players(tier, screened);
CREATE INDEX IF NOT EXISTS players_focus ON players(focus_last);
CREATE INDEX IF NOT EXISTS players_mid ON players(mid_seen, screened);
CREATE INDEX IF NOT EXISTS players_platform ON players(platform, tier, screened);
CREATE INDEX IF NOT EXISTS matches_created ON matches(created);
"""


def _migrate(con: sqlite3.Connection) -> None:
    for table, cols in MIGRATIONS.items():
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        for name, decl in cols:
            if name not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    con.executescript(LATE_INDEXES)


def connect(path: Path, timeout: float = 60) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=timeout)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    # The write-ahead file is reused, not shrunk, after its changes are merged into the
    # database: without a limit it stays as big as it ever got.
    con.execute("PRAGMA journal_size_limit=67108864")
    con.executescript(SCHEMA)
    _migrate(con)
    con.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema', ?)", (str(SCHEMA_VERSION),))
    con.commit()
    return con


def adopt_platforms(con: sqlite3.Connection, home: str) -> None:
    """One time, when a database from the one-server crawler meets the multi-server one:
    everything in it came from the server it was crawling (`home`, normally euw1)."""
    if get_meta(con, "multi_platform") == "1":
        return
    if home != "euw1":            # new columns default to euw1
        con.execute("UPDATE players SET platform = ?", (home,))
    if con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ladder'").fetchone():
        con.execute("INSERT OR IGNORE INTO ladder_pages(platform, tier, division, page, fetched, n)"
                    " SELECT ?, tier, division, page, fetched, n FROM ladder", (home,))
        con.execute("DROP TABLE ladder")
    seeded = get_meta(con, "apex_seeded")
    if seeded:
        set_meta(con, f"apex_seeded:{home}", seeded)
    set_meta(con, "multi_platform", "1")
    con.commit()


def get_meta(con: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_meta(con: sqlite3.Connection, key: str, value) -> None:
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, str(value)))


# -- compact blobs -------------------------------------------------------------------
def pack_array(arr) -> bytes:
    a = np.asarray(arr, dtype=np.int32)
    if a.ndim != 2:
        raise ValueError("expected a 2-D array")
    header = np.array(a.shape, dtype=np.int32).tobytes()
    return zlib.compress(header + a.tobytes(), 6)


def unpack_array(blob: bytes) -> np.ndarray:
    raw = zlib.decompress(blob)
    rows, cols = np.frombuffer(raw[:8], dtype=np.int32)
    return np.frombuffer(raw[8:], dtype=np.int32).reshape(int(rows), int(cols))


def pack_json(obj) -> bytes:
    return zlib.compress(json.dumps(obj, separators=(",", ":")).encode("utf-8"), 6)


def unpack_json(blob: bytes):
    return json.loads(zlib.decompress(blob).decode("utf-8"))


# -- writes ----------------------------------------------------------------------------
def store_match(con: sqlite3.Connection, parsed: dict, tier: str, parser_version: int) -> None:
    m = parsed["match"]
    con.execute(
        "INSERT OR REPLACE INTO matches(match_id, patch, created, duration, winner, tier, frames, pgold, pur, parser)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (m["match_id"], m["patch"], m["created"], m["duration"], m["winner"], tier,
         pack_array(m["frames"]), pack_array(m["pgold"]), pack_json(m["purchases"]), parser_version))
    con.executemany(
        "INSERT OR REPLACE INTO participants(match_id, pid, team, champ, role, win, spells, pstyle, sstyle,"
        " perks, shards, kills, deaths, assists, gold) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [(m["match_id"], p["pid"], p["team"], p["champ"], p["role"], p["win"], p["spells"],
          p["pstyle"], p["sstyle"], p["perks"], p["shards"], p["kills"], p["deaths"],
          p["assists"], p["gold"]) for p in parsed["participants"]])


def counts(con: sqlite3.Connection) -> dict:
    q = lambda sql: con.execute(sql).fetchone()[0]
    return {
        "matches": q("SELECT COUNT(*) FROM matches"),
        "pending": q("SELECT COUNT(*) FROM pending"),
        "skipped": q("SELECT COUNT(*) FROM skipped"),
        "players": q("SELECT COUNT(*) FROM players"),
        "players_crawled": q("SELECT COUNT(*) FROM players WHERE last_crawled > 0"),
        "ladder_pages": q("SELECT COUNT(*) FROM ladder_pages"),
    }


def now() -> int:
    return int(time.time())
