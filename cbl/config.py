"""Settings and paths.

Settings come from environment variables, which can be put in a `.env` file in the
project folder (see `.env.example`). The `.env` file is never committed.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
WEB_DIR = ROOT / "web"

ROLES = ["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"]
ROLE_LABELS = {"TOP": "Top", "JUNGLE": "Jungle", "MIDDLE": "Mid", "BOTTOM": "Bot", "UTILITY": "Support"}

RANKED_SOLO_QUEUE_ID = 420
RANKED_SOLO_QUEUE = "RANKED_SOLO_5x5"
SUMMONERS_RIFT_MAP_ID = 11

# This version collects only games with this champion (Azir). Set FOCUS_CHAMPION=0 in .env
# to collect all games like the original Comp Build Lab, or another champion id to switch.
AZIR = 268

# Ladder tiers that are crawled (Platinum and above).
DIVISION_TIERS = ["PLATINUM", "EMERALD", "DIAMOND"]
DIVISIONS = ["I", "II", "III", "IV"]
APEX_TIERS = ["MASTER", "GRANDMASTER", "CHALLENGER"]


def load_env(path: Path | None = None) -> None:
    """Read KEY=VALUE lines from .env into os.environ (existing variables win)."""
    path = path or ROOT / ".env"
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


@dataclass
class Settings:
    api_key: str = ""
    platform: str = "euw1"        # League-V4 host (ladders)
    region: str = "europe"         # Match-V5 host (matches, timelines)
    focus_champ: int = AZIR        # keep only games with this champion (0 = all games)
    crawl_mode: str = "simple"     # simple: random Plat+ games; smart: hunt players of the champion
    crawl_days: int = 28           # only fetch matches from the last N days (~2 patches)
    recrawl_hours: int = 48        # re-check a player's match list after N hours
    ladder_pages: int = 60         # max ladder pages per tier/division
    stats_patches: int = 2         # build stats from the N most recent patches
    min_games: int = 150           # min games for a champion-role to get a stats file
    live_insecure: bool = False    # skip cert check for the local game client (127.0.0.1 only)

    @classmethod
    def from_env(cls) -> "Settings":
        load_env()
        return cls(
            api_key=os.environ.get("RIOT_API_KEY", "").strip(),
            platform=os.environ.get("PLATFORM", "euw1").strip().lower(),
            focus_champ=_int("FOCUS_CHAMPION", AZIR),
            crawl_mode=os.environ.get("CRAWL_MODE", "simple").strip().lower() or "simple",
            region=os.environ.get("REGION", "europe").strip().lower(),
            crawl_days=_int("CRAWL_DAYS", 28),
            recrawl_hours=_int("RECRAWL_HOURS", 48),
            ladder_pages=_int("LADDER_PAGES", 60),
            stats_patches=_int("STATS_PATCHES", 2),
            min_games=_int("MIN_GAMES", 150),
            live_insecure=os.environ.get("LIVE_INSECURE_LOCALHOST", "0").strip() == "1",
        )


@dataclass
class Paths:
    """All files of one workspace (the real data, or the demo data)."""

    base: Path = field(default_factory=lambda: DATA_DIR)

    @classmethod
    def for_mode(cls, demo: bool = False) -> "Paths":
        return cls(DATA_DIR / "demo" if demo else DATA_DIR)

    @property
    def db(self) -> Path:
        return self.base / "cbl.db"

    @property
    def stats_dir(self) -> Path:
        return self.base / "stats"

    @property
    def wp_model(self) -> Path:
        return self.base / "wp_model.json"

    @property
    def ddragon_dir(self) -> Path:
        # Data Dragon is shared between the real and demo workspaces.
        return DATA_DIR / "ddragon"

    @property
    def riot_cert(self) -> Path:
        return DATA_DIR / "riotgames.pem"

    def ensure(self) -> "Paths":
        self.base.mkdir(parents=True, exist_ok=True)
        self.stats_dir.mkdir(parents=True, exist_ok=True)
        self.ddragon_dir.mkdir(parents=True, exist_ok=True)
        return self


def patch_key(patch: str) -> tuple:
    """'16.23' -> (16, 23) so patches sort numerically."""
    out = []
    for part in patch.split("."):
        try:
            out.append(int(part))
        except ValueError:
            out.append(0)
    return tuple(out)
