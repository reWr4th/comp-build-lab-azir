# Comp Build Lab for Azir — Design

A local app that recommends runes, summoner spells, starter, boots and a full item build
for **Azir** against **a specific enemy composition**, and updates the build during the game
as enemies get fed or fall behind.

Data scope: **all servers, Ranked Solo/Duo (queue 420), Platinum and above, only games with
Azir**, the two most recent patches. The champion is a setting (`FOCUS_CHAMPION`, default 268 =
Azir; 0 = all games, which is the original Comp Build Lab).

## 0. Focus mode: collecting only Azir games

Match-V5 match histories can't be filtered by champion, and Azir is in ~3% of games, so
crawling random players wastes ~97% of the match requests. Instead:

Every game costs 2 match requests (match + timeline; the timeline has no champions, so the
match comes first), so the ceiling is 50 Azir games per 2 minutes. To approach it:

1. **Screener thread** (one per server, on its platform host `euw1`, `kr`..., each with its
   own rate budget): takes Plat+ ladder
   players with the same tier mix as before and fetches their **top 10 champions by mastery**
   (Champion-Mastery-V4 top). A player is an Azir player only if Azir is in that top 10; we
   keep his points, his share of the top-10 points and the last time he played Azir. Order:
   Azir players met in games (rank check first, League-V4 entries by PUUID), then the mid
   laners of downloaded games (rank checked only if Azir is in their top 10), then ladder
   players.
2. **Pinpoint** (the region's work thread, regional host `europe`, `asia`...): for an Azir
   player who played him
   within the crawl window (28 days), ask only for the ranked games that started between 90
   minutes before and 10 minutes after that last play time (1-3 IDs). Each match is
   downloaded; the timeline only if Azir is in it. A hit confirms a ranked Azir player.
3. **Expand**: confirmed players (and Azir players met in stored games) get up to 300 ranked
   match IDs queued (3 pages of 100). The queue is processed best first, by (hits + 1) /
   (checked + 2) of the player it came from. After 8 checked games, a player below a 15% hit
   rate has the rest of his queue dropped and is not revisited; good players are revisited
   after 48 hours (12 hours if at least half of their games have Azir).
4. **Explore when idle**: with no queue and no player to follow, 20 recent ranked games of a
   random Plat+ player are queued (lowest priority). ~3% of random games have Azir, and each
   one stored adds a confirmed Azir player, so the match budget is never wasted waiting.
5. Stats files are built only for Azir (all roles with enough games). The roles of every
   other champion are still recorded, so the app can pre-select your laner.
6. The app has Azir selected and locked as your champion.

**Ranks.** Tiers are picked with fixed weights (Platinum 42%, Emerald 36%, Diamond 16%,
Master 4.5%, Grandmaster 1%, Challenger 0.5%) for ladder checks, expansions, pinpoints and
exploring. Diamond+ is about 13% of Plat+ players (late 2026) but gets 22% because Azir is
played more there; population weights were considered and rejected because they would move
checks from where Azir players are most common to where they are rarest.

**Servers.** Riot's rate limits apply per routing value, so every server's platform host
(ladders, mastery, ranks) and every world region's match host has its own budget. The
crawler runs one work thread per world region (`europe`: EUW, EUNE, TR, RU, ME; `americas`:
NA, BR, LAN, LAS; `asia`: KR, JP; `sea`: OCE, SG, TW, VN) and one player checker per server,
all in parallel (`run_world`). A player's server is stored with him (`players.platform`,
from the ladder or from the match ID `EUW1_...` of the game he was met in); each checker only
takes players of its server, and each work thread only players and queued match IDs of its
region's servers, so every request goes to the host that serves it. One server alone runs
out: after ~18k Azir games on EUW (about half of its Plat+ Azir games of a month) the hit
rate fell to single digits and 50-90 games came in per hour. With all servers the crawler
has four match budgets and a much larger pool. In a simulation (`sim/world_sim.py`, not in
the repository) where EUW alone had fallen to a 3% hit rate and ~30 games per hour, adding 8
other servers gave ~2,500 per hour; the simulated servers were small and fresh, so the real
gain is smaller, but each region used its whole budget. With only EUW the crawler sends
exactly the requests of the one-server version (same simulation, two seeds, identical
results). A server that answers 401/403 while the key
works on the others is left out of the run; refused everywhere means the key itself (the
run stops with the key message). `PLATFORMS` limits the servers; a database from the
one-server version is adopted as `euw1` (`db.adopt_platforms`).

Lowering the app's per-matchup thresholds was the alternative and was rejected: the model
already uses every game, with empirical-Bayes shrinkage towards the general build, so a
lower threshold would only show the same estimates with more noise.

**Pool status** (`cbl/pool.py`, printed every 15 minutes and by `status`): the share of all
Plat+ EUW ranked games (the home server, `PLATFORM`) of the crawl window that the crawler has downloaded and checked
(stored with Azir + skipped without). Skipped games keep no date, but match IDs grow with
time, so the newest stored game older than the window marks the cut among skipped IDs too.
Riot can't list games by rank, so the pool size is estimated per rank group as
`players × ranked games per player per day × days / 10`:

- players: every Plat+ division's size, found by binary search for its last ladder page
  (~20 requests per division), plus the three apex lists; redone every 3 days;
- games per day: 3 random pages per division (and the apex lists) give a sample of players
  with their wins + losses, read again by PUUID a day later (ratio estimate, kept 30 days).

The meter runs in the player checker's thread, sends only platform requests, at most one
every 10 s, and only while at least 10 players found to play Azir wait for the crawler (the
checker is ahead, so the time it takes isn't needed). With the meter off, the crawler sends
exactly the same requests as before (checked in a simulation).

Two ways to estimate the share of all *Azir* games stored were tried and rejected, because
the crawler's own downloads are not a random sample of games: counting how often Azir games
in other players' histories were already stored (capture-recapture) re-finds the crawler's
own neighbourhood and said 99% when the truth was 10%; measuring the Azir share in the
downloaded games misses the Azir games already stored (they are skipped) and came out ~40%
low. A correct share needs random games, which cost match requests.

---

## 1. User flow

### Page 1 — Setup
1. Pick **your champion**, then **your role** (Top, Jungle, Mid, Bot, Support). The app
   shows how many games it has for that champion in that role.
2. Pick the **5 enemy champions**.
3. Next to each enemy there is a **"My laner"** box. The app pre-selects the enemy
   whose main role matches yours; you can change it.
4. Button: **"Optimize my build and runes for this game"**.
5. Optional: **"Load from current game"** fills your champion, role and the enemies from
   the running game (Live Client Data API). Runes are chosen before the game exists,
   so in champ select you fill the page by hand.

### Page 2 — Game plan
**Phase 1 (champ select / start of game)** — your laner counts **double (×2)**,
everyone else ×1:
- Runes: keystone, the 3 primary runes, secondary tree + 2 runes, 3 stat shards
- Summoner spells
- Starter items
- First item
- Boots (and when to buy them)

**Phase 2 (in game) — the tower**
- The 5 enemies are stacked as layers of a tower. Your laner starts **on top**; the
  other 4 start in random order.
- Drag a layer (or use ▲ ▼) to move it. **Higher = more dangerous / fed**, and it
  counts more. Position weights, top to bottom: **1.6, 1.25, 1.0, 0.75, 0.4**.
- Each layer has a state pill: **Even** (default) → **Fed** → **Behind**. The state
  selects which statistics to use for that enemy (items that work against a *fed* Zed
  are not always the ones that work against a Zed who lost lane).
- Every move recalculates the build instantly.
- **Mark items as bought** (click the recommendation or an alternative). Bought items
  are fixed, and only the remaining slots are recalculated.
- **Live mode** (optional): every ~5 s the app reads the scoreboard from the game,
  orders the tower by threat, sets each enemy's state, and marks the items you bought.
  An enemy you move by hand is **locked** (🔒) and live mode won't move it again until
  you unlock it.

**Build order**: items 1 → 6 in order, with boots placed where they are usually bought
(e.g. "after item 1"). Every slot shows the pick plus 2 alternatives, each with the
estimated win-probability gain, the sample size and the main reasons ("vs Zed (fed)
+3.1%").
- **Bot lane**: the 2026 bot-lane role quest moves boots to the role-quest slot, so the
  build is boots + 6 items.
- **Other roles**: boots + items 1–5 fill the inventory; item 6 is the late-game swap for
  boots, or the 6th item if you skip boots.

---

## 2. Statistics

### Outcome per decision
Each option gets a **general value** (how good it is in a typical game) and **matchup effects**
(how much better or worse it does against particular enemies). They use different outcomes:

| Decision | General value | Matchup effects |
|---|---|---|
| Runes, summoner spells, starter | win (0/1) | win probability change over the lane phase (0:00-14:00) |
| First item, items 2-6, boots | full-game WPA: win − WP(at the minute of purchase) | win probability change in the **12 minutes after the purchase** |

The full-game WPA removes the "fed players buy expensive items" bias (a player who is ahead
already has a high WP) and keeps the long-term value of scaling items. For matchups it is too
noisy: one game result is shared by all ~5 items bought in that game. The 12-minute window
gives each purchase its own, much less noisy, measurement; it is conservative (it only counts
the first 12 minutes of an effect).

### Win-probability model (WP)
Logistic regression, one model per 5-minute bucket (0–4, 5–9, …, 35+), trained on match
timelines (one row per match-minute). Features are team differences: gold, XP, kills,
towers, inhibitors, dragons, barons, elder dragons, void grubs, heralds. The build
reports accuracy, log-loss and Brier score per bucket on a held-out 20%.

### Estimates (per champion + role)
For every decision and option `o`:
- **base(o)** = mean outcome with `o` − mean outcome of the decision.
- **Type effects tdev(o, T)**: how the option's matchup outcome changes per enemy of type T,
  compared with the average option. Types are Riot's classes (Assassin, Fighter, Mage,
  Marksman, Support, Tank) plus AP damage; the most common class is the reference (classes add
  up to ~5 per team, so one must be). Items also get "T:fed" / "T:behind" (extra effect per
  fed / behind enemy of that type, at the moment of purchase). Types pool all champions of a
  type, so they need far fewer games than single champions.
- **dev(o, e)** = what's left for champion `e` after its types: a *difference in
  differences* (option o's change when `e` is an enemy vs. without, compared with the average
  option), for items also per state of `e` (behind / even / fed). "Fed" = the enemy has ≥ 12%
  more gold than their lane opponent (≤ 11% less = behind).
- **path(slot, o | first item)** for items 2–3: the build path depends on item 1.

All estimates use **empirical-Bayes shrinkage with a spike-and-slab prior**: most matchup
effects are assumed to be ~0, and a few to be real. The share of real effects and their size
are fitted to the data (maximum marginal likelihood), then each estimate becomes
`P(real | data) × tau² / (tau² + variance) × raw`. Clear, well-sampled effects survive;
noisy ones are pulled to 0. Every estimate carries its sample size and a confidence label
(high ≥ 1000 games, medium ≥ 300, low).

How much data: in simulations with realistic type counters (about ±4% per enemy of a type),
the build starts to change with the enemy comp at about **15,000 games** of your champion in
your role; single-champion counters need much more. Below that, every matchup effect is
"unproven" and the app says it is showing the general build. The tests plant known effects in
synthetic games and check that the pipeline finds them.

Filters: an option is only considered with **pick rate ≥ 0.5%** (of that champion-role's
choices for that decision) **and ≥ 30 games**. Item slots: 1, 2, 3 and "4+" (4–6 pooled).

Items that can't be built together (e.g. two items with the same unique passive) are
detected from the data: two common items that never appear in the same final build.

### Score
```
score(o) = base(o) [or path(o | first item)]
         + Σ_enemies weight(e) · ( Σ_types of e tdev(o, type, state(e)) + dev(o, e, state(e)) )
```
- Phase 1: weight = 2 for your laner, 1 for the others; state = all (no state split).
- Phase 2: weight from tower position; state from the pill (or from live data).

Which games feed which part: base(o) and path(o) use **all** games of your champion in your
role (the general strength of an option); tdev uses all games, through the number of enemies
of each type; dev(o, e) uses only the games with enemy `e` on your enemy team, compared with
the games without `e`. The app shows both numbers: the
games per enemy on each tower floor, and in the header how many games had at least one of
the five enemies.

The build is chosen slot by slot: each slot picks the best-scoring item that isn't
already bought/chosen and isn't exclusive with them.

---

## 3. Riot policy

- Aggregate statistics only. No player is profiled or shown.
- The app always shows **several options with the reasons**; it never forces one choice
  ("Apps that dictate player decisions are not approved").
- In-game data comes only from the official Live Client Data API, i.e. the same
  scoreboard the player sees with Tab.
- Personal API key = personal use, not public. A production key is needed before
  anyone else uses it.
- The legal notice is shown in the app.

---

## 4. Architecture

```
crawler  ──►  SQLite (data/cbl.db)  ──►  build  ──►  data/stats/*.json  ──►  server + web UI
(Riot API)    compact per-match data     WP model,          one file per          (localhost, browser)
                                         stats tables       champion-role          ▲
                                                                                    └── Live Client API (127.0.0.1:2999)
```

- **Crawler** (`python -m cbl crawl`): finds Plat+ Azir players (section 0), fetches their
  ranked match IDs (Match-V5), then each match with Azir + its timeline. It stores only
  what the pipeline needs: participants (champion, role, runes, spells, win), per-minute
  team counters, per-minute gold of each player, and every purchase with its time.
  Resumable; honours Riot's rate-limit headers and `Retry-After`; re-downloads answers that
  arrive cut off, waits out lost connections, and logs (rather than stops on) anything
  unexpected in `data/crawler_errors.log`.
  Role: only games with Azir in `FOCUS_ROLE` (mid) are kept. Match lists can't be
  filtered by champion or role, so the match summary is downloaded and, if Azir is in
  another role, the game is skipped (`focus champion in another role`) before its
  timeline: 1 request instead of 2, and no hit for the player it came from, so players
  who play Azir elsewhere are dropped by the hit-rate rule. The pool status counts such
  games as analyzed, not as Azir mid games.
  Limit: `MAX_GAMES` (65,536 = 2^16, close to the ~60k games the matchup effects need)
  caps the Azir mid games in the database. `GameLimit` is shared by the regions: a slot is
  reserved after a game passes the role check and before its timeline is downloaded, kept
  if the game is stored and given back if not, so the regions stop at exactly the limit
  and nothing is downloaded past it. Full means the run ends; the next run ends at once.
  Room comes from `prune`, which counts the patch Data Dragon says is out as the newest
  even with no games of it (a full database can't store one, so the patch would never
  appear otherwise); the crawler's own cleanup only counts patches in the database.
  Storage (`cbl/storage.py`): a game is ~5 KB (compressed int32 blobs + 10 participant
  rows), ~3 KB more in the build tables while it's in the build's patches. The build reads
  only the `STATS_PATCHES` newest patches, so the crawler deletes games of patches older
  than the `KEEP_PATCHES` (3) newest, and games without Azir in `FOCUS_ROLE`, at the start
  and every 6 hours. A deleted game leaves a
  row in `pruned` (ID, date, rank, had-the-champion), which the queue checks and the pool
  status count, so nothing is downloaded twice and coverage figures don't drop; IDs of
  checked games older than the crawl window are cut per server by game ID. Deleting doesn't
  shrink an SQLite file (freed pages are reused), so `python -m cbl prune` also runs VACUUM
  and empties the write-ahead file, only when the crawler's heartbeat (`meta.crawler_alive`)
  says it isn't running. `journal_size_limit` keeps the write-ahead file from staying at
  its largest size.
- **Build** (`python -m cbl build`): trains the WP model, derives the decision records,
  computes the stats files. Re-run any time; it never needs the Riot API.
- **Server** (`python -m cbl serve`): Python standard library only, serves the web UI and
  a small JSON API. `--lan` makes it reachable from your phone on the same Wi-Fi.
- **Data Dragon**: champion/item/rune/spell data and icons, cached in `data/ddragon/`.
- Dependencies: Python 3.10+ and `numpy`.

### Rate budget (personal key: 20 req/s, 100 req/2 min per routing value)
Each world region's match host (`europe`, `americas`, `asia`, `sea`): ~72k requests/day →
~30k matches/day if the crawler runs 24/7 (2 requests per match), four times that for all
regions. Ladder pages, mastery and ranks use each server's own platform host (separate
budgets).

---

## 5. Later (v2)
- Champ select auto-fill (League Client API: unofficial, so not in v1).
- Ally composition.
- Production key and hosting if it ever goes public.
