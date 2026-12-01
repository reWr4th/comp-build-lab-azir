# Comp Build Lab for Azir

The Azir version of [Comp Build Lab](https://github.com/reWr4th/comp-build-lab): runes, summoner
spells, starter, boots and a full item build **for Azir against a specific enemy composition**,
built only from Platinum+ EUW ranked games **that have Azir in them**. During the game, the
"threat tower" lets you (or the live game data) move enemies up as they get fed, and the build
updates.

- Personal research project, not a public product.
- Only aggregate statistics; no individual players are profiled or shown.
- Data is stored locally and never shared or sold.

How it works in detail: [DESIGN.md](DESIGN.md).

## Why a separate version

Azir is in about 3% of games, so a normal crawler finds ~45 Azir games per hour. Riot's
match history can't be filtered by champion, and every game costs 2 requests (the match, to
see who played, then the timeline with the item purchases). So the ceiling is **50 Azir games
per 2 minutes (~1,500/hour)**, reached only if almost every match requested has Azir. To get
close, this version:

1. **Finds real Azir players.** A checker looks up the top 10 champions (by mastery) of
   players and keeps the ones with Azir in it. It checks the mid laners seen in downloaded
   games first, then Plat+ ladder players. This uses the `euw1` request budget, which is
   separate from the match budget, so it doesn't slow down match downloads.
2. **Pinpoints before downloading a history.** Mastery says when the player last played
   Azir, so the crawler first asks only for that player's ranked games around that time
   (1-3 matches). If one has Azir, the player is confirmed as a ranked Azir player.
3. **Downloads histories only of confirmed players** (up to 300 games each), processes the
   queue best players first, and drops a player's queue if fewer than 15% of their checked
   games had Azir.
4. Azir players met in any downloaded game are added too (after checking they're Plat+).
5. **Never sits idle:** when there's no Azir player to follow, it checks recent games of
   random Plat+ players; every Azir game found there confirms another Azir player.

The status line shows the **hit rate** (share of downloaded matches that had Azir) and the
games per hour. It starts slower for the first minutes, while the first Azir players are
found and confirmed.

---

## Setup (once)

You need **Python 3.10 or newer**. Download this repository (green **Code** button, then
**Download ZIP**, then extract it; or `git clone https://github.com/reWr4th/comp-build-lab-azir`),
open a terminal in the folder and run:

```
pip install -r requirements.txt
```

Create your settings file and put your Riot API key in it:

```
Copy-Item .env.example .env
notepad .env
```

> On Windows, if `python` doesn't work, use `py` instead (e.g. `py -m cbl demo`).

### Bring your games from the original version (optional)

Your old database already has some Azir games, and its other games still help the
win-probability model. Stop the old crawler (Ctrl+C), then copy `data\cbl.db` from the old
folder into a `data` folder inside this one (also copy `cbl.db-wal` and `cbl.db-shm` if they
exist). The new crawler upgrades it automatically and continues from there.

## Try the interface first (made-up data)

```
python -m cbl demo
python -m cbl serve --demo
```

## Collect Azir games

```
python -m cbl crawl
```

At first it prints `looking for players of this champion...` while it checks ladder players;
then the Azir games start coming in. A good run shows a hit rate well above 50%. Stop it any time with **Ctrl+C** and run it again to
continue. Check progress with:

```
python -m cbl status
```

It shows how many games with Azir you have, per role, and how many Azir players were found.

### Ranks

The player checker and the crawler split their picks between tiers: Platinum 42%, Emerald
36%, Diamond 16%, Master+ 6%. Diamond and Master+ get more than their share of Plat+ players
(about 11% and 2% in late 2026) because Azir is played more there. Master, Grandmaster and
Challenger are each one list, downloaded whole when the crawler starts (every 3 days), so
during a run you only see `ladder ... page N` lines for Platinum, Emerald and Diamond, and
fewer for Diamond because it is smaller.

### Pool status

Every 15 minutes the crawler prints a pool status, for example:

```
Pool status: 1.84% of the total matches pool have already been analyzed (61,200 of ~3,330,000 Plat+ ranked games from the last 28 days, 9,870 of them with Azir; likely 1.67% to 2.05%)
  Azir games by rank: Plat 38%, Emerald 35%, Diamond 20%, Master+ 7% | all Plat+ games: Plat 47%, Emerald 37%, Diamond 13%, Master+ 3%
```

The pool is every Plat+ EUW ranked game of the last 28 days. "Analyzed" means the crawler
downloaded the game and checked it for Azir; games without Azir are skipped. The percentage
stays small on purpose, because the crawler only opens games that are likely to have Azir.
Riot can't count games by rank, so the size of the pool is estimated from two measurements:

- **players per rank**: the player checker counts every Plat+ ladder (it looks for the last
  page of each division);
- **games per day**: it reads the wins + losses of a random sample of ladder players, and
  again a day later.

It never uses the match requests, and the player checker only spends time on it while Azir
players it found are already waiting for the crawler, so it doesn't slow the crawler down.
The first number appears after about a day (the second reading of the sample); until then
the line says what is still being measured. `python -m cbl status` shows it too.

What share of *all* Azir games you have can't be measured this way: the crawler skips games
it already has, so the games it downloads contain fewer Azir games than average. Only random
games would show the true share, and those cost match requests.

**API keys:** the *development key* on the developer.riotgames.com dashboard stops working
24 hours after you create it: when the crawler stops with a key error, regenerate it, paste it
into `.env`, and start again. A *personal key* (on the page of your approved app) doesn't
expire, so with it there is nothing to renew.

### Leaving it running overnight

The crawler handles the usual night-time problems by itself:

- A download that arrives cut off or garbled is downloaded again (up to 5 times); if it
  still fails, only that game is skipped.
- If the internet drops (Wi-Fi, router restart), it waits and carries on when the connection
  is back. Riot server errors are retried for about 6 minutes.
- Anything unexpected is written to `data/crawler_errors.log` and the crawl carries on.
- On Windows it tells the PC not to fall asleep while it runs (like a video player does
  during a film). The screen still turns off after its usual time, which is fine: the
  crawler keeps going. When the crawler stops, sleep works as before. `KEEP_AWAKE=0` in
  `.env` turns this off.

What it can't prevent is something switching the PC off. Before you go to bed:

1. **Key:** a personal key needs nothing. With the dashboard's development key, create a new
   one and put it in `.env` (the crawler also warns you when the key might run out tonight).
2. **Laptop:** plug the charger in, and leave the lid open (or set *Control Panel > Power
   Options > Choose what closing the lid does* to *Do nothing* when plugged in).
3. **Windows Update:** if an update is waiting to restart the PC, Windows may do it at
   night. Install it and restart before you start, or use *Settings > Windows Update >
   Pause updates*.
4. Start `python -m cbl crawl` and check that it says `Keeping this PC from going to sleep`.
5. Leave the window open: minimizing it is fine, closing it stops the crawler. Don't choose
   *Sleep* or *Shut down*; you can turn the monitor off.

In the morning, if the status lines are still coming, it ran all night. Stop it with
**Ctrl+C**. If you see `unexpected error` lines, the details are in `data/crawler_errors.log`.

## Build the stats and open the app

```
python -m cbl build
python -m cbl serve
```

`build` trains the win-probability model and writes the Azir stats (each role needs at least
150 games; change it with `--min-games`). The build only starts to change with the enemy
team at around **15,000 Azir games**; before that the app tells you it's showing the general
Azir build (see DESIGN.md for why). Run it again after collecting more games, then
refresh the page. You can keep the crawler running in another terminal while you do this.

The app opens at http://localhost:8000 with Azir already selected and your usual role picked:
choose the 5 enemies and press **Optimize my build and runes for this game**.

- **On your phone (same Wi-Fi):** `python -m cbl serve --lan`, then open the address it prints.
- **Live updates:** during a game, turn on "Live updates from the game". The app reads the
  scoreboard from the game client on your PC (no key needed) and orders the threat tower itself.

## Commands

| Command | What it does |
|---|---|
| `python -m cbl crawl` | Collect Plat+ EUW ranked games with Azir (`--hours 8`, `--max-matches 5000`) |
| `python -m cbl status` | Games stored, games with Azir per role, Azir players found, pool status |
| `python -m cbl build` | Train the model and compute the Azir stats (`--patches 2`, `--min-games 150`) |
| `python -m cbl serve` | Start the app (`--lan` for your phone, `--port 8000`) |
| `python -m cbl demo` | Create made-up Azir games to try the interface |

Tests: `python -m unittest discover -s tests -t .`

## Settings (`.env`)

| Setting | Default | Meaning |
|---|---|---|
| `RIOT_API_KEY` | | Your key from developer.riotgames.com |
| `FOCUS_CHAMPION` | 268 (Azir) | Champion id to collect games for; `0` = all games, like the original |
| `CRAWL_DAYS` | 28 | Only collect games from the last N days (about 2 patches) |
| `STATS_PATCHES` | 2 | Build stats from the N most recent patches |
| `MIN_GAMES` | 150 | Games needed before a role gets stats |
| `PLATFORM` / `REGION` | `euw1` / `europe` | Server for ladders / match data |
| `LIVE_INSECURE_LOCALHOST` | 0 | Set to 1 only if the live connection to the game fails with a certificate error |

---

Comp Build Lab isn't endorsed by Riot Games and doesn't reflect the views or opinions of Riot Games or anyone officially involved in producing or managing Riot Games properties. Riot Games, and all associated properties are trademarks or registered trademarks of Riot Games, Inc.

Fonts: Big Shoulders Display and Atkinson Hyperlegible, SIL Open Font License (see `web/fonts/`).
