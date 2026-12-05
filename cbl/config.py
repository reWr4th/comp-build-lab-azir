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
_ROLE_NAMES = {"mid": "MIDDLE", "middle": "MIDDLE", "top": "TOP", "jungle": "JUNGLE", "jg": "JUNGLE",
               "bot": "BOTTOM", "bottom": "BOTTOM", "adc": "BOTTOM", "support": "UTILITY", "sup": "UTILITY",
               "utility": "UTILITY", "all": "", "any": ""}


def parse_role(raw) -> tuple[str, str | None]:
    """FOCUS_ROLE from .env: a role name (mid, top, jungle, bot, support) or 'all'.
    Returns (role as in Riot's data or '' for all roles, the raw value if it's no role)."""
    if raw is None or not str(raw).strip():
        return "MIDDLE", None
    role = _ROLE_NAMES.get(str(raw).strip().lower())
    return ("MIDDLE", str(raw).strip()) if role is None else (role, None)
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

# Servers ("platforms": ladders, mastery) and the world region whose host serves their match
# data. Each host has its own request budget, so servers of different regions are crawled
# side by side without slowing each other down. (PH2 and TH2 were merged into SG2.)
REGION_OF = {
    "euw1": "europe", "eun1": "europe", "tr1": "europe", "ru": "europe", "me1": "europe",
    "na1": "americas", "br1": "americas", "la1": "americas", "la2": "americas",
    "kr": "asia", "jp1": "asia",
    "oc1": "sea", "sg2": "sea", "tw2": "sea", "vn2": "sea",
}
ALL_PLATFORMS = list(REGION_OF)
REGION_LABELS = {"europe": "Europe", "americas": "Americas", "asia": "Asia", "sea": "SEA"}
PLATFORM_LABELS = {"euw1": "EUW", "eun1": "EUNE", "tr1": "TR", "ru": "RU", "me1": "ME", "na1": "NA",
                   "br1": "BR", "la1": "LAN", "la2": "LAS", "kr": "KR", "jp1": "JP", "oc1": "OCE",
                   "sg2": "SG", "tw2": "TW", "vn2": "VN"}
_PLATFORM_NAMES = {label.lower(): p for p, label in PLATFORM_LABELS.items()} | {"sg": "sg2", "oce": "oc1"}


def parse_platforms(raw: str | None) -> tuple[list[str], list[str]]:
    """PLATFORMS from .env: 'all', or a list of servers and world regions like
    'euw1,kr,na1', 'EUW, KR, NA' or 'europe, asia'.
    Returns (platforms, names that are not a server or region)."""
    raw = (raw or "all").strip().lower()
    if raw in ("", "all", "*"):
        return list(ALL_PLATFORMS), []
    out, bad = [], []
    for name in raw.replace(";", ",").replace(" ", ",").split(","):
        name = name.strip()
        if not name:
            continue
        if name in REGION_LABELS:
            found = [p for p in ALL_PLATFORMS if REGION_OF[p] == name]
        else:
            p = name if name in REGION_OF else _PLATFORM_NAMES.get(name)
            found = [p] if p else []
        if not found:
            bad.append(name)
        out += [p for p in found if p not in out]
    return out, bad


def regions_of(platforms) -> list[tuple[str, list[str]]]:
    """[(region, its servers among `platforms`), ...]: one crawler per world region, since
    the servers of a region share that region's match budget."""
    return [(region, [p for p in platforms if REGION_OF.get(p) == region]) for region in REGION_LABELS
            if any(REGION_OF.get(p) == region for p in platforms)]


def platform_of(match_id: str | None) -> str | None:
    """'EUW1_7234567890' -> 'euw1' (match IDs start with their server)."""
    if not match_id or "_" not in match_id:
        return None
    return match_id.split("_", 1)[0].lower()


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
    crawl_days: int = 28           # only fetch matches from the last N days (~2 patches)
    recrawl_hours: int = 48        # re-check a player's match list after N hours
    ladder_pages: int = 60         # max ladder pages per tier/division
    stats_patches: int = 2         # build stats from the N most recent patches
    keep_patches: int = 3          # the crawler removes games of older patches (0 = keep all)
    focus_role: str = "MIDDLE"     # keep only games with the champion in this role ("" = any)
    max_games: int = 65536         # stop collecting at this many games with the champion (0 = no limit)
    unknown_role: str | None = None
    min_games: int = 150           # min games for a champion-role to get a stats file
    live_insecure: bool = False    # skip cert check for the local game client (127.0.0.1 only)
    keep_awake: bool = True        # Windows: keep the PC from sleeping while the crawler runs
    platforms: list | None = None  # servers to crawl (None = only `platform`)
    unknown_platforms: list = field(default_factory=list)

    @classmethod
    def from_env(cls) -> "Settings":
        load_env()
        platforms, unknown = parse_platforms(os.environ.get("PLATFORMS"))
        role, bad_role = parse_role(os.environ.get("FOCUS_ROLE"))
        return cls(
            platforms=platforms,
            unknown_platforms=unknown,
            focus_role=role,
            unknown_role=bad_role,
            api_key=os.environ.get("RIOT_API_KEY", "").strip(),
            platform=os.environ.get("PLATFORM", "euw1").strip().lower(),
            focus_champ=_int("FOCUS_CHAMPION", AZIR),
            region=os.environ.get("REGION", "europe").strip().lower(),
            crawl_days=_int("CRAWL_DAYS", 28),
            recrawl_hours=_int("RECRAWL_HOURS", 48),
            ladder_pages=_int("LADDER_PAGES", 60),
            stats_patches=_int("STATS_PATCHES", 2),
            keep_patches=_int("KEEP_PATCHES", 3),
            max_games=_int("MAX_GAMES", 65536),
            min_games=_int("MIN_GAMES", 150),
            live_insecure=os.environ.get("LIVE_INSECURE_LOCALHOST", "0").strip() == "1",
            keep_awake=os.environ.get("KEEP_AWAKE", "1").strip() != "0",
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
