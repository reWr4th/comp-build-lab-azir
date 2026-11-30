"""Live Client Data API: the scoreboard of the game running on this PC.

The game serves it at https://127.0.0.1:2999/liveclientdata/ only while a match is in
progress (also in Practice Tool and custom games). No API key is needed. The game uses
a certificate signed by Riot's own root certificate, which is downloaded once into
data/riotgames.pem and used to verify the connection.
"""
from __future__ import annotations

import json
import math
import socket
import ssl
import urllib.error
import urllib.request
from pathlib import Path

from .ddragon import DDragon
from .build import STATE_BEHIND, STATE_FED

LIVE_URL = "https://127.0.0.1:2999/liveclientdata/allgamedata"
RIOT_CERT_URL = "https://static.developer.riotgames.com/docs/lol/riotgames.pem"
TEAM = {"ORDER": 100, "CHAOS": 200}


class LiveError(RuntimeError):
    pass


def ssl_context(cert_path: Path, insecure: bool = False) -> ssl.SSLContext:
    if insecure:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    if not cert_path.exists():
        try:
            req = urllib.request.Request(RIOT_CERT_URL, headers={"User-Agent": "comp-build-lab/0.1"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                cert_path.parent.mkdir(parents=True, exist_ok=True)
                cert_path.write_bytes(resp.read())
        except Exception as err:
            raise LiveError(f"Could not download Riot's root certificate ({err}).") from None
    ctx = ssl.create_default_context(cafile=str(cert_path))
    # The certificate is issued to "localhost"-style names, not to the IP, so only the
    # chain is checked (it must be signed by Riot's root). The address is always 127.0.0.1.
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def game_port_open(timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", 2999), timeout=timeout):
            return True
    except OSError:
        return False


def fetch(cert_path: Path, insecure: bool = False, timeout: float = 2.0) -> dict | None:
    """Raw allgamedata, or None when no game is running."""
    if not game_port_open():
        return None  # no game running: don't touch the certificate at all
    try:
        ctx = ssl_context(cert_path, insecure)
        with urllib.request.urlopen(LIVE_URL, context=ctx, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        if err.code == 404:  # loading screen: the API is up but has no data yet
            return None
        raise LiveError(f"Game client answered HTTP {err.code}.") from None
    except urllib.error.URLError as err:
        reason = getattr(err, "reason", err)
        if isinstance(reason, ssl.SSLError):
            raise LiveError(
                "The game client's certificate could not be verified. If this keeps happening, "
                "add LIVE_INSECURE_LOCALHOST=1 to .env (it only affects the connection to "
                "127.0.0.1, your own PC).") from None
        return None  # connection refused: no game running
    except (ConnectionError, TimeoutError, OSError):
        return None


def _inventory(dd: DDragon, items: list[dict]) -> tuple[int, list[int], int | None]:
    """(gold value, legendary items, tier-2 boots) of a Live Client item list."""
    value = 0
    legend = []
    boots = None
    for it in sorted(items or [], key=lambda x: x.get("slot", 0)):
        iid = int(it.get("itemID", 0))
        count = int(it.get("count", 1) or 1)
        c = dd.canonical(iid)
        info = dd.items.get(c)
        if not info or info["trinket"] or info["consumable"]:
            continue
        value += int(info["gold"]) * count
        if info["legendary"] and c not in legend:
            legend.append(c)
        if info["boots"] and boots is None:
            boots = info["boots"]
    return value, legend, boots


def snapshot(raw: dict, dd: DDragon) -> dict:
    """Summarise allgamedata: me, my enemies with gold estimate, state and threat."""
    players = raw.get("allPlayers") or []
    active = raw.get("activePlayer") or {}
    game = raw.get("gameData") or {}
    t = float(game.get("gameTime", 0) or 0)

    def ident(p):
        return {(p.get("riotId") or "").lower(), (p.get("summonerName") or "").lower(),
                (p.get("riotIdGameName") or "").lower()} - {""}

    me_ids = ident(active)
    me = next((p for p in players if ident(p) & me_ids), None)
    if me is None and len(players) == 1:
        me = players[0]
    if me is None:
        return {"in_game": True, "game_time": t, "error": "Could not find you in the player list."}

    my_team = TEAM.get(me.get("team"), 100)
    out_players = []
    for p in players:
        value, legend, boots = _inventory(dd, p.get("items"))
        sc = p.get("scores") or {}
        out_players.append({
            "champ": dd.champ_key_from_live(p.get("rawChampionName", ""), p.get("championName", "")),
            "name": p.get("championName", ""),
            "team": TEAM.get(p.get("team"), 0),
            "position": (p.get("position") or "").upper(),
            "level": int(p.get("level", 1) or 1),
            "kills": int(sc.get("kills", 0)), "deaths": int(sc.get("deaths", 0)),
            "assists": int(sc.get("assists", 0)), "cs": int(sc.get("creepScore", 0)),
            "value": value, "legendaries": legend, "boots": boots,
            "is_me": p is me,
        })
    mine = next(p for p in out_players if p["is_me"])
    allies = [p for p in out_players if p["team"] == my_team]
    enemies = [p for p in out_players if p["team"] != my_team]
    ally_by_pos = {a["position"]: a for a in allies if a["position"]}
    avg_level = sum(p["level"] for p in out_players) / max(1, len(out_players))
    ally_avg = sum(a["value"] for a in allies) / max(1, len(allies))

    for e in enemies:
        opp = ally_by_pos.get(e["position"]) if e["position"] else None
        base = opp["value"] if opp else ally_avg
        ratio = (e["value"] + 500) / (base + 500)   # +500 so early items don't swing it
        if t < 180:
            state = "even"
        elif ratio >= STATE_FED:
            state = "fed"
        elif ratio <= STATE_BEHIND:
            state = "behind"
        else:
            state = "even"
        kda = (e["kills"] + 0.5 * e["assists"] + 1) / (e["deaths"] + 1)
        e["ratio"] = round(ratio, 3)
        e["state"] = state
        e["threat"] = round(math.log(ratio) + 0.12 * math.log(kda) + 0.08 * (e["level"] - avg_level), 4)
        e["laner"] = bool(mine["position"] and e["position"] == mine["position"])
    enemies.sort(key=lambda e: -e["threat"])
    return {"in_game": True, "game_time": round(t), "mode": game.get("gameMode"),
            "me": mine, "enemies": enemies}
