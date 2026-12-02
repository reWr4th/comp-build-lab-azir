"""Riot Games API client with rate limiting.

Riot enforces limits per API key and per routing value (e.g. `euw1` and `europe` have
separate budgets), plus per-endpoint ("method") limits. The real limits are sent back in
the `X-App-Rate-Limit` / `X-Method-Rate-Limit` headers ("20:1,100:120" = 20 per second
and 100 per 2 minutes). This client starts with the personal/development key limits,
updates them from the headers, keeps a little safety margin, and waits for
`Retry-After` when it gets a 429.
"""
from __future__ import annotations

import http.client
import json
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from typing import Callable

DEFAULT_APP_LIMITS = [(20, 1.0), (100, 120.0)]
USER_AGENT = "comp-build-lab/0.1 (personal research)"
MAX_DELAY = 60            # longest wait between two tries of a request
GARBLED_TRIES = 5         # an answer cut off or garbled on the way: try this many times
SERVER_ERROR_TRIES = 10   # Riot server errors (5xx): about 6 minutes of tries
RATE_LIMIT_TRIES = 20     # 429 "wait": honour Retry-After this many times
OFFLINE_TRIES = 64        # no connection: keep trying for about an hour (one try a minute)


_OUT = threading.Lock()


def say(msg: str, err: bool = False) -> None:
    """Print one line. Several threads print at once (one crawler per region, one player
    checker per server): this keeps their lines whole instead of mixed together."""
    stream = sys.stderr if err else sys.stdout
    with _OUT:
        stream.write(f"{msg}\n")
        stream.flush()


class RiotKeyError(RuntimeError):
    """The API key is missing, expired or not allowed (401/403)."""


class RiotHTTPError(RuntimeError):
    def __init__(self, status: int, url: str, body: str = ""):
        super().__init__(f"HTTP {status} for {url} {body[:200]}")
        self.status = status


def parse_limits(header: str | None) -> list[tuple[int, float]]:
    """'20:1,100:120' -> [(20, 1.0), (100, 120.0)]"""
    out = []
    if not header:
        return out
    for part in header.split(","):
        try:
            count, window = part.strip().split(":")
            out.append((int(count), float(window)))
        except ValueError:
            continue
    return out


class SlidingWindowLimiter:
    """Allows at most `limit` calls in any `window` seconds, for several (limit, window) pairs.

    A sliding window is stricter than Riot's fixed windows, so staying under it keeps us
    under Riot's limits too. `margin` keeps a few requests of headroom.
    """

    def __init__(self, limits, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, margin: float = 0.05):
        self.clock = clock
        self.sleep = sleep
        self.margin = margin
        self.calls: deque[float] = deque()
        self.blocked_until = 0.0
        self.lock = threading.Lock()
        self.set_limits(limits)

    def set_limits(self, limits) -> None:
        limits = [(int(c), float(w)) for c, w in limits if c > 0 and w > 0]
        if not limits:
            return
        self.limits = sorted(limits, key=lambda x: x[1])
        self.max_window = max(w for _, w in self.limits)

    def _effective(self, count: int) -> int:
        return max(1, int(count * (1 - self.margin))) if count >= 10 else count

    def wait_time(self) -> float:
        now = self.clock()
        while self.calls and now - self.calls[0] > self.max_window:
            self.calls.popleft()
        wait = max(0.0, self.blocked_until - now)
        for count, window in self.limits:
            eff = self._effective(count)
            inside = [t for t in self.calls if now - t < window]
            if len(inside) >= eff:
                # wait until the oldest call that blocks us leaves the window
                oldest = inside[len(inside) - eff]
                wait = max(wait, oldest + window - now + 0.01)
        return wait

    def acquire(self) -> float:
        """Block until a call is allowed, then record it. Returns seconds waited."""
        waited = 0.0
        while True:
            with self.lock:
                w = self.wait_time()
                if w <= 0:
                    self.calls.append(self.clock())
                    return waited
            self.sleep(w)
            waited += w

    def penalize(self, seconds: float) -> None:
        """After a 429: make the limiter wait `seconds` before the next call."""
        with self.lock:
            self.blocked_until = max(self.blocked_until, self.clock() + seconds)


class RiotClient:
    def __init__(self, api_key: str, platform: str = "euw1", region: str = "europe",
                 opener: Callable | None = None, sleep: Callable[[float], None] = time.sleep,
                 log: Callable[[str], None] | None = None):
        if not api_key or not api_key.startswith("RGAPI-"):
            raise RiotKeyError(
                "No valid RIOT_API_KEY found. Put your key in the .env file "
                "(RIOT_API_KEY=RGAPI-...).")
        self.api_key = api_key
        self.platform = platform
        self.region = region
        self.opener = opener or urllib.request.urlopen
        self.sleep = sleep
        self.log = log or (lambda msg: say(msg, err=True))
        self.app_limiters: dict[str, SlidingWindowLimiter] = {}
        self.method_limiters: dict[tuple[str, str], SlidingWindowLimiter] = {}
        self.requests_made = 0
        self.accepted = 0            # answers that accepted the key (2xx or 404)
        self.seconds_waited = 0.0

    # -- limiters ---------------------------------------------------------------------
    def _app_limiter(self, host: str) -> SlidingWindowLimiter:
        if host not in self.app_limiters:
            self.app_limiters[host] = SlidingWindowLimiter(DEFAULT_APP_LIMITS, sleep=self.sleep)
        return self.app_limiters[host]

    def _method_limiter(self, host: str, method: str) -> SlidingWindowLimiter | None:
        return self.method_limiters.get((host, method))

    def _update_limits(self, host: str, method: str, headers) -> None:
        app = parse_limits(headers.get("X-App-Rate-Limit"))
        if app:
            self._app_limiter(host).set_limits(app)
        meth = parse_limits(headers.get("X-Method-Rate-Limit"))
        if meth:
            key = (host, method)
            if key not in self.method_limiters:
                limiter = SlidingWindowLimiter(meth, sleep=self.sleep)
                limiter.calls.append(limiter.clock())  # count the request that just happened
                self.method_limiters[key] = limiter
            else:
                self.method_limiters[key].set_limits(meth)

    # -- requests ---------------------------------------------------------------------
    def get(self, host: str, path: str, params: dict | None = None, method: str | None = None):
        """GET https://{host}.api.riotgames.com{path}. Returns parsed JSON, or None on 404.

        Never lets a network problem escape as anything but RiotHTTPError / RiotKeyError:
        - no answer at all (no connection, Wi-Fi drop, PC waking up): waits and tries again
          for about an hour, then gives up on this request only (RiotHTTPError(0)), so one
          request that never gets an answer can't hold up the crawler for longer;
        - an answer cut off or garbled on the way: tries GARBLED_TRIES times, then raises
          RiotHTTPError(0) so the caller skips just this request;
        - Riot server errors: SERVER_ERROR_TRIES tries, then RiotHTTPError."""
        method = method or path
        query = ("?" + urllib.parse.urlencode(params)) if params else ""
        url = f"https://{host}.api.riotgames.com{path}{query}"
        attempt = server_errors = garbled = offline = 0
        offline_since = 0.0
        while True:
            attempt += 1
            self.seconds_waited += self._app_limiter(host).acquire()
            ml = self._method_limiter(host, method)
            if ml:
                self.seconds_waited += ml.acquire()
            req = urllib.request.Request(url, headers={
                "X-Riot-Token": self.api_key, "User-Agent": USER_AGENT,
                "Accept": "application/json"})
            try:
                resp = self.opener(req, timeout=20)
            except urllib.error.HTTPError as err:
                self.requests_made += 1
                status = err.code
                headers = err.headers or {}
                if status == 404:
                    self.accepted += 1
                    return None
                if status in (401, 403):
                    raise RiotKeyError(
                        f"Riot API refused the key (HTTP {status}). The development key on the "
                        "developer.riotgames.com dashboard stops working 24 hours after you create "
                        "it: regenerate it, update RIOT_API_KEY in .env and run the command again. "
                        "(A personal key from an approved app doesn't expire: check that .env "
                        "has exactly that key.)") from None
                if status == 429 and attempt <= RATE_LIMIT_TRIES:
                    retry = float(headers.get("Retry-After") or 5)
                    kind = headers.get("X-Rate-Limit-Type", "unknown")
                    self.log(f"  {host}: rate limited ({kind}), waiting {retry:.0f}s")
                    self._app_limiter(host).penalize(retry)
                    continue
                if 500 <= status < 600:
                    server_errors += 1
                    if server_errors < SERVER_ERROR_TRIES:
                        delay = min(MAX_DELAY, 2 ** server_errors)
                        self.log(f"  {host}: Riot server error {status}, retrying in {delay}s")
                        self.sleep(delay)
                        continue
                body = ""
                try:
                    body = err.read().decode("utf-8", "replace")
                except Exception:
                    pass
                raise RiotHTTPError(status, url, body) from None
            except (http.client.HTTPException, OSError) as err:
                # No answer at all: no connection right now. Wait for it to come back.
                offline += 1
                if offline >= OFFLINE_TRIES:
                    raise RiotHTTPError(0, url, f"no answer after {offline} tries ({err})") from None
                offline_since = offline_since or time.monotonic()
                delay = min(MAX_DELAY, 2 ** min(offline, 6))
                down = (time.monotonic() - offline_since) / 60
                self.log(f"  {host}: network error ({err}), retrying in {delay}s"
                         + (f" (no connection for {down:.0f} min)" if down >= 1 else ""))
                self.sleep(delay)
                continue
            try:
                with resp:
                    self.requests_made += 1
                    self.accepted += 1
                    self._update_limits(host, method, resp.headers)
                    body = resp.read()
                return json.loads(body.decode("utf-8"))
            except (http.client.HTTPException, OSError, ValueError) as err:
                # The answer was cut off or garbled on the way (or the connection broke in
                # the middle of it): try again a few times, then give up on this request only.
                garbled += 1
                if garbled >= GARBLED_TRIES:
                    raise RiotHTTPError(0, url, f"answer cut off or garbled {garbled} times ({err})") from None
                delay = min(MAX_DELAY, 2 ** garbled)
                self.log(f"  {host}: download cut off or garbled ({str(err)[:80]}), retrying in {delay}s")
                self.sleep(delay)
                continue

    # -- endpoints --------------------------------------------------------------------
    def league_entries(self, tier: str, division: str, page: int, queue: str = "RANKED_SOLO_5x5"):
        return self.get(self.platform, f"/lol/league/v4/entries/{queue}/{tier}/{division}",
                        {"page": page}, method="league-entries") or []

    def apex_league(self, tier: str, queue: str = "RANKED_SOLO_5x5"):
        name = {"MASTER": "masterleagues", "GRANDMASTER": "grandmasterleagues",
                "CHALLENGER": "challengerleagues"}[tier]
        return self.get(self.platform, f"/lol/league/v4/{name}/by-queue/{queue}",
                        method=f"league-{name}") or {}

    def summoner_puuid(self, summoner_id: str) -> str | None:
        data = self.get(self.platform, f"/lol/summoner/v4/summoners/{summoner_id}",
                        method="summoner-by-id")
        return (data or {}).get("puuid")

    def mastery(self, puuid: str, champion: int) -> dict | None:
        """Mastery on one champion (points, lastPlayTime in ms). None if never played."""
        return self.get(self.platform,
                        f"/lol/champion-mastery/v4/champion-masteries/by-puuid/{puuid}/by-champion/{int(champion)}",
                        method="mastery-by-champion")

    def top_masteries(self, puuid: str, count: int = 5) -> list:
        """The player's top champions by mastery points (each with championId, points, lastPlayTime)."""
        return self.get(self.platform, f"/lol/champion-mastery/v4/champion-masteries/by-puuid/{puuid}/top",
                        {"count": int(count)}, method="mastery-top") or []

    def league_by_puuid(self, puuid: str) -> list:
        return self.get(self.platform, f"/lol/league/v4/entries/by-puuid/{puuid}",
                        method="league-by-puuid") or []

    def match_ids(self, puuid: str, start_time: int | None = None, count: int = 20,
                  queue: int = 420, end_time: int | None = None, start: int = 0):
        params = {"queue": queue, "type": "ranked", "start": int(start), "count": count}
        if start_time:
            params["startTime"] = int(start_time)
        if end_time:
            params["endTime"] = int(end_time)
        return self.get(self.region, f"/lol/match/v5/matches/by-puuid/{puuid}/ids", params,
                        method="match-ids") or []

    def match(self, match_id: str):
        return self.get(self.region, f"/lol/match/v5/matches/{match_id}", method="match")

    def timeline(self, match_id: str):
        return self.get(self.region, f"/lol/match/v5/matches/{match_id}/timeline",
                        method="timeline")
