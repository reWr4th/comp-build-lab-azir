"""Turn a Match-V5 match + timeline into the compact records the pipeline stores."""
from __future__ import annotations

from .config import RANKED_SOLO_QUEUE_ID, ROLES, SUMMONERS_RIFT_MAP_ID
from .db import FC, FRAME_COLS

PARSER_VERSION = 1
MIN_DURATION_S = 600  # 10 minutes; shorter games are remakes or broken


class SkipMatch(Exception):
    """The match is not usable (wrong queue, remake, broken data...)."""


def patch_of(game_version: str) -> str:
    parts = (game_version or "").split(".")
    return ".".join(parts[:2]) if len(parts) >= 2 else "unknown"


def _duration_s(info: dict) -> int:
    dur = int(info.get("gameDuration") or 0)
    # Before patch 11.20 gameDuration was in milliseconds.
    return dur // 1000 if dur > 100_000 else dur


def check_match(match: dict) -> None:
    """Cheap checks on the match alone, before spending a request on its timeline."""
    info = (match or {}).get("info") or {}
    if info.get("queueId") != RANKED_SOLO_QUEUE_ID:
        raise SkipMatch("queue")
    if info.get("mapId") not in (None, SUMMONERS_RIFT_MAP_ID):
        raise SkipMatch("map")
    parts = info.get("participants") or []
    if len(parts) != 10:
        raise SkipMatch("players")
    if any(p.get("gameEndedInEarlySurrender") for p in parts):
        raise SkipMatch("remake")
    if _duration_s(info) < MIN_DURATION_S:
        raise SkipMatch("short")
    if (info.get("endOfGameResult") or "GameComplete") not in ("GameComplete",):
        raise SkipMatch("not complete")


def role_of(p: dict) -> str:
    """A participant's role (TOP, JUNGLE, MIDDLE, BOTTOM, UTILITY), or '' if Riot gives none."""
    for key in ("teamPosition", "individualPosition"):
        val = (p.get(key) or "").upper()
        if val in ROLES:
            return val
    return ""


def _perks(p: dict) -> tuple[int, int, str, str]:
    perks = p.get("perks") or {}
    styles = perks.get("styles") or []
    primary = next((s for s in styles if s.get("description") == "primaryStyle"), styles[0] if styles else {})
    sub = next((s for s in styles if s.get("description") == "subStyle"),
               styles[1] if len(styles) > 1 else {})
    sel = [s.get("perk", 0) for s in primary.get("selections", [])][:4]
    sel += [s.get("perk", 0) for s in sub.get("selections", [])][:2]
    sel += [0] * (6 - len(sel))
    stat = perks.get("statPerks") or {}
    shards = [stat.get("offense", 0), stat.get("flex", 0), stat.get("defense", 0)]
    return (int(primary.get("style", 0) or 0), int(sub.get("style", 0) or 0),
            ",".join(str(int(x or 0)) for x in sel), ",".join(str(int(x or 0)) for x in shards))


def parse(match: dict, timeline: dict) -> dict:
    check_match(match)
    info = match["info"]
    match_id = match.get("metadata", {}).get("matchId") or f"{info.get('platformId', 'X')}_{info.get('gameId')}"

    parts = sorted(info["participants"], key=lambda p: p.get("participantId", 0))
    team_of: dict[int, int] = {}
    participants = []
    winner = 0
    for p in parts:
        pid = int(p["participantId"])
        team = int(p["teamId"])
        team_of[pid] = team
        win = 1 if p.get("win") else 0
        if win:
            winner = team
        pstyle, sstyle, perks, shards = _perks(p)
        s1, s2 = int(p.get("summoner1Id", 0)), int(p.get("summoner2Id", 0))
        participants.append({
            "pid": pid, "team": team, "champ": int(p["championId"]), "role": role_of(p),
            "win": win, "spells": ",".join(str(x) for x in sorted((s1, s2))),
            "pstyle": pstyle, "sstyle": sstyle, "perks": perks, "shards": shards,
            "kills": int(p.get("kills", 0)), "deaths": int(p.get("deaths", 0)),
            "assists": int(p.get("assists", 0)), "gold": int(p.get("goldEarned", 0)),
        })
    if sorted(team_of) != list(range(1, 11)):
        raise SkipMatch("participant ids")
    if not winner:
        for t in info.get("teams", []):
            if t.get("win"):
                winner = int(t["teamId"])
    if winner not in (100, 200):
        raise SkipMatch("no winner")

    tl_info = (timeline or {}).get("info") or {}
    frames = tl_info.get("frames") or []
    if len(frames) < 6:
        raise SkipMatch("timeline")

    # Timeline participant ids normally match the match ones; map by puuid to be safe.
    puuid_to_pid = {p.get("puuid"): int(p["participantId"]) for p in info["participants"]}
    tl_map = {}
    for tp in tl_info.get("participants") or []:
        pid_match = puuid_to_pid.get(tp.get("puuid"))
        tl_map[int(tp["participantId"])] = pid_match or int(tp["participantId"])
    remap = lambda pid: tl_map.get(int(pid), int(pid)) if pid else 0

    events = []
    for fr in frames:
        events.extend(fr.get("events") or [])
    events.sort(key=lambda e: e.get("timestamp", 0))

    # Per-player purchases with ITEM_UNDO applied.
    purchases: dict[int, list[list[int]]] = {pid: [] for pid in range(1, 11)}
    # Cumulative counters as (timestamp, column) increments.
    increments: list[tuple[int, int]] = []

    def other(team: int) -> int:
        return 200 if team == 100 else 100

    for e in events:
        etype = e.get("type")
        ts = int(e.get("timestamp", 0))
        if etype == "ITEM_PURCHASED":
            pid = remap(e.get("participantId"))
            if pid in purchases and e.get("itemId"):
                purchases[pid].append([int(e["itemId"]), ts // 1000])
        elif etype == "ITEM_UNDO":
            pid = remap(e.get("participantId"))
            before = int(e.get("beforeId") or 0)
            if pid in purchases and before:
                lst = purchases[pid]
                for i in range(len(lst) - 1, -1, -1):
                    if lst[i][0] == before:
                        del lst[i]
                        break
        elif etype == "CHAMPION_KILL":
            victim = remap(e.get("victimId"))
            if victim in team_of:
                increments.append((ts, FC[f"kills{other(team_of[victim])}"]))
        elif etype == "BUILDING_KILL":
            owner = e.get("teamId")
            if owner not in (100, 200):
                killer = remap(e.get("killerId"))
                if killer not in team_of:
                    continue
                destroyer = team_of[killer]
            else:
                destroyer = other(int(owner))
            btype = e.get("buildingType")
            if btype == "TOWER_BUILDING":
                increments.append((ts, FC[f"towers{destroyer}"]))
            elif btype == "INHIBITOR_BUILDING":
                increments.append((ts, FC[f"inhibs{destroyer}"]))
        elif etype == "ELITE_MONSTER_KILL":
            team = e.get("killerTeamId")
            if team not in (100, 200):
                killer = remap(e.get("killerId"))
                team = team_of.get(killer)
            if team not in (100, 200):
                continue
            mtype = e.get("monsterType")
            if mtype == "DRAGON":
                col = "elders" if e.get("monsterSubType") == "ELDER_DRAGON" else "dragons"
                increments.append((ts, FC[f"{col}{team}"]))
            elif mtype == "BARON_NASHOR":
                increments.append((ts, FC[f"barons{team}"]))
            elif mtype == "HORDE":
                increments.append((ts, FC[f"grubs{team}"]))
            elif mtype == "RIFTHERALD":
                increments.append((ts, FC[f"heralds{team}"]))

    increments.sort()
    frame_rows = []
    pgold_rows = []
    counters = [0] * len(FRAME_COLS)
    j = 0
    for fr in frames:
        fts = int(fr.get("timestamp", 0))
        while j < len(increments) and increments[j][0] <= fts:
            counters[increments[j][1]] += 1
            j += 1
        pf = fr.get("participantFrames") or {}
        gold = {100: 0, 200: 0}
        xp = {100: 0, 200: 0}
        pg = [0] * 10
        for key, val in pf.items():
            pid = remap(val.get("participantId") or key)
            if pid not in team_of:
                continue
            tg = int(val.get("totalGold", 0))
            gold[team_of[pid]] += tg
            xp[team_of[pid]] += int(val.get("xp", 0))
            pg[pid - 1] = tg
        row = list(counters)
        row[FC["ts"]] = fts // 1000
        row[FC["gold100"]], row[FC["gold200"]] = gold[100], gold[200]
        row[FC["xp100"]], row[FC["xp200"]] = xp[100], xp[200]
        frame_rows.append(row)
        pgold_rows.append(pg)

    return {
        "match": {
            "match_id": match_id,
            "patch": patch_of(info.get("gameVersion", "")),
            "created": int(info.get("gameCreation", 0)) // 1000,
            "duration": _duration_s(info),
            "winner": winner,
            "frames": frame_rows,
            "pgold": pgold_rows,
            "purchases": {str(k): v for k, v in purchases.items()},
        },
        "participants": participants,
    }
