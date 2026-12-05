"""Command line: python -m cbl <command>

  crawl    collect Plat+ ranked games from the Riot API, on every server by default
           (needs RIOT_API_KEY in .env; PLATFORMS=euw1,kr,... picks the servers)
  build    train the win-probability model and compute the stats files
  serve    start the app in your browser (add --lan to open it on your phone)
  status   show what is in the database and how much space it takes
  prune    remove games of old patches and without Azir in mid, and shrink the database file
  demo     create made-up games so you can try the interface right away
"""
from __future__ import annotations

import argparse
import os
import random
import sys
import time
import webbrowser
from pathlib import Path

from . import db as dbm
from .config import Paths, Settings


def _ddragon(paths: Paths):
    from .ddragon import DDragon, ensure
    local = os.environ.get("DDRAGON_DIR")
    folder = Path(local) if local else ensure(paths.ddragon_dir)
    return DDragon(folder)


def cmd_crawl(args, settings: Settings) -> None:
    from .config import REGION_LABELS, REGION_OF, regions_of
    from .crawler import Crawler, FocusCrawler, keep_awake, key_age_note, run_world
    from .riot import RiotClient, RiotKeyError
    paths = Paths.for_mode(False).ensure()
    platforms = settings.platforms or [settings.platform]
    if settings.unknown_platforms:
        print(f"Not servers, left out of PLATFORMS: {', '.join(settings.unknown_platforms)}")
    if settings.unknown_role:
        print(f"FOCUS_ROLE={settings.unknown_role} in .env isn't a role (mid, top, jungle, bot, support, all); using mid.")
    if not platforms:
        sys.exit("PLATFORMS in .env names no known server (for example: PLATFORMS=all or PLATFORMS=euw1,kr,na1).")
    try:
        RiotClient(settings.api_key)      # fails early without a key
    except RiotKeyError as err:
        sys.exit(str(err))
    con = dbm.connect(paths.db)
    dbm.adopt_platforms(con, settings.platform)
    note = key_age_note(con, settings.api_key)
    if note:
        print(note)
    awake = settings.keep_awake and keep_awake(True)
    if awake:
        print("Keeping this PC from going to sleep while the crawler runs (the screen can still turn off).")
    try:
        if settings.focus_champ:
            # One crawler per world region: the servers of a region share its match budget,
            # each server has its own budget for ladders and mastery.
            crawlers = [FocusCrawler(
                RiotClient(settings.api_key, here[0], region), con, settings, platforms=here,
                screener_clients={p: RiotClient(settings.api_key, p, region) for p in here},
                db_path=paths.db, tag=REGION_LABELS[region] if len(platforms) > 1 else "")
                for region, here in regions_of(platforms)]
            run_world(crawlers, hours=args.hours, max_matches=args.max_matches)
        else:
            from .storage import auto_prune
            auto_prune(con, settings, print)
            client = RiotClient(settings.api_key, settings.platform, REGION_OF.get(settings.platform, settings.region))
            crawler = Crawler(client, con, settings)
            crawler.error_log = paths.base / "crawler_errors.log"
            crawler.run(hours=args.hours, max_matches=args.max_matches)
    finally:
        if awake:
            keep_awake(False)


def cmd_build(args, settings: Settings) -> None:
    from .build import run
    paths = Paths.for_mode(args.demo).ensure()
    dd = _ddragon(paths)
    con = dbm.connect(paths.db)
    t0 = time.time()
    run(con, dd, paths, n_patches=args.patches or settings.stats_patches,
        min_games=args.min_games or settings.min_games, focus=settings.focus_champ)
    print(f"Build finished in {time.time() - t0:.0f}s. Start the app with: python -m cbl serve"
          + (" --demo" if args.demo else ""))


def cmd_serve(args, settings: Settings) -> None:
    from .server import App, serve
    paths = Paths.for_mode(args.demo).ensure()
    dd = _ddragon(paths)
    if not (paths.stats_dir / "index.json").exists():
        print("No stats yet." + (" Run: python -m cbl demo" if args.demo else
                                  " Crawl some games and run: python -m cbl build"))
    app = App(dd, paths, settings, demo=args.demo)
    if not args.no_browser:
        try:
            webbrowser.open(f"http://localhost:{args.port}")
        except Exception:
            pass
    serve(app, port=args.port, lan=args.lan)


def cmd_status(args, settings: Settings) -> None:
    paths = Paths.for_mode(args.demo)
    if not paths.db.exists():
        print("No database yet. Start with: python -m cbl crawl")
        return
    con = dbm.connect(paths.db)
    c = dbm.counts(con)
    print(f"Matches stored:   {c['matches']}")
    print(f"Matches queued:   {c['pending']}   (skipped: {c['skipped']})")
    print(f"Players known:    {c['players']}   (match lists checked: {c['players_crawled']})")
    print(f"Ladder pages:     {c['ladder_pages']}")
    from .storage import report
    for line in report(con, paths.db):
        print(line)
    print("Matches per patch:")
    for patch, n in con.execute("SELECT patch, COUNT(*) FROM matches GROUP BY patch ORDER BY created DESC"):
        print(f"  {patch:>8}: {n}")
    print("Matches per seed tier:")
    for tier, n in con.execute("SELECT tier, COUNT(*) FROM matches GROUP BY tier ORDER BY 2 DESC"):
        print(f"  {tier:>12}: {n}")
    f = settings.focus_champ
    if f:
        n = con.execute("SELECT COUNT(DISTINCT match_id) FROM participants WHERE champ = ?", (f,)).fetchone()[0]
        print(f"Games with champion {f}: {n}")
        for role, k in con.execute("SELECT role, COUNT(*) FROM participants WHERE champ = ? GROUP BY role"
                                   " ORDER BY 2 DESC", (f,)):
            print(f"  {role or '(no role)':>12}: {k}")
        from .storage import limit_line
        print(limit_line(con, settings))
        window = int(time.time()) - settings.crawl_days * 86400
        found = con.execute("SELECT COUNT(*) FROM players WHERE focus_last >= ? AND tier IN"
                            " ('PLATINUM','EMERALD','DIAMOND','MASTER','GRANDMASTER','CHALLENGER')",
                            (window,)).fetchone()[0]
        checked = con.execute("SELECT COUNT(*) FROM players WHERE screened = 1").fetchone()[0]
        print(f"Players who played it lately: {found} (players checked: {checked})")
        from .crawler import world_lines
        dbm.adopt_platforms(con, settings.platform)
        for line in world_lines(con, settings, settings.platforms or [settings.platform]):
            print(line)


def cmd_demo(args, settings: Settings) -> None:
    from .build import run
    from .parse import PARSER_VERSION, SkipMatch, parse
    from .synth import Focus, build_pools, make_game, random_effects
    paths = Paths.for_mode(True).ensure()
    dd = _ddragon(paths)
    if paths.db.exists():
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(paths.db) + suffix)
            if p.exists():
                p.unlink()
    con = dbm.connect(paths.db)
    rng = random.Random(args.seed)
    pools = build_pools(dd, rng)
    effects = random_effects(rng, dd, pools)
    version = f"{dd.version.rsplit('.', 1)[0]}.100.1000"
    focus = None
    if settings.focus_champ:
        champ = settings.focus_champ if settings.focus_champ in dd.champions else pools.champs["MIDDLE"][0]
        focus = Focus(champ, "MIDDLE", rate=1.0)
        # make sure the focus champion faces many different enemies in the demo
        for role in pools.champs:
            pools.champ_weights[role] = [1.0] * len(pools.champs[role])
    print(f"Generating {args.matches} made-up games (demo only)...")
    for gid in range(1, args.matches + 1):
        match, timeline = make_game(rng, dd, pools, gid, effects, focus=focus, version=version)
        try:
            dbm.store_match(con, parse(match, timeline), "DEMO", PARSER_VERSION)
        except SkipMatch:
            continue
        if gid % 1000 == 0:
            con.commit()
            print(f"  {gid}/{args.matches}")
    con.commit()
    run(con, dd, paths, n_patches=1, min_games=args.min_games,
        focus=focus.champ if focus else 0)
    print("Demo data ready. Start it with: python -m cbl serve --demo")


def cmd_prune(args, settings: Settings) -> None:
    from . import storage
    paths = Paths.for_mode(False)
    if not paths.db.exists():
        print("No database yet. Start with: python -m cbl crawl")
        return
    if args.keep is not None and args.keep < 1:
        sys.exit("--keep must be at least 1.")
    con = dbm.connect(paths.db)
    keep = args.keep or storage.keep_count(settings) or max(3, settings.stats_patches)
    before = sum(storage.file_sizes(paths.db))
    focus, role = settings.focus_champ, settings.focus_role
    if settings.unknown_role:
        print(f"FOCUS_ROLE={settings.unknown_role} in .env isn't a role (mid, top, jungle, bot, support, all); using mid.")
    if focus and role:
        removed, other = storage.remove_other_roles(con, focus, role)
        print(storage.role_note(focus, role, removed, other) + "." if removed
              else f"Every game has {storage.pool.CHAMP_NAMES.get(focus, f'champion {focus}')} in"
                   f" {storage.ROLE_LABELS[role].lower()}: nothing to remove for FOCUS_ROLE.")
    have = storage.patches(con)
    try:            # the patch out now: it counts as the newest even with no games of it yet
        from .ddragon import latest_version
        from .parse import patch_of
        live = patch_of(latest_version())
    except Exception:
        live = None     # offline: only the patches in the database count
    kept = storage.kept_patches(con, keep, live)
    old = storage.old_patches(con, keep, live)
    shown = ", ".join(p if p in have else f"{p} (out now, no games yet)" for p in kept)
    if keep < settings.stats_patches:
        print(f"Note: the build uses the {settings.stats_patches} newest patches (STATS_PATCHES); "
              f"with {keep} kept it will only have {keep}.")
    if old:
        n = storage.remove_patches(con, old, focus, role)
        print(f"Removed {n:,} games of patch {', '.join(old)} (kept: {shown}).")
    else:
        newest = f"; the newest patch is {live}" if live else " (couldn't check for a new patch)"
        print(f"No old patches to remove: the database has {len(have)} ({', '.join(have) or 'none'}),"
              f" and the {keep} newest are kept{newest}.")
    tidy = storage.tidy(con, settings.crawl_days)
    if tidy:
        print(f"Removed {tidy:,} IDs of checked games older than the {settings.crawl_days}-day crawl window.")
    line = storage.limit_line(con, settings)
    if line:
        print(line)
    running = storage.crawler_running(con)
    con.close()
    if running:
        print("The crawler is running, so the file can't be made smaller now (the freed space is reused"
              " by new games, so it won't grow for a while). To shrink it, stop the crawler and run"
              " python -m cbl prune again.")
        return
    print("Making the database file smaller (this can take a minute)...")
    why = storage.compact(paths.db)
    if why:
        print(f"Couldn't make the file smaller: {why}.")
    else:
        print(f"Database: {storage.mb(before)} -> {storage.mb(sum(storage.file_sizes(paths.db)))}.")


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(prog="python -m cbl", description="Comp Build Lab")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("crawl", help="collect games from the Riot API")
    p.add_argument("--hours", type=float, help="stop after this many hours")
    p.add_argument("--max-matches", type=int, help="stop after storing this many new matches")
    p.set_defaults(func=cmd_crawl)

    p = sub.add_parser("build", help="train the model and compute stats")
    p.add_argument("--patches", type=int, help="number of recent patches to use (default 2)")
    p.add_argument("--min-games", type=int, help="min games per champion-role (default 150)")
    p.add_argument("--demo", action="store_true", help="rebuild the demo data")
    p.set_defaults(func=cmd_build)

    p = sub.add_parser("serve", help="start the app")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--lan", action="store_true", help="also reachable from your phone on the same Wi-Fi")
    p.add_argument("--demo", action="store_true", help="use the made-up demo data")
    p.add_argument("--no-browser", action="store_true", help="don't open the browser")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("prune", help="remove games of old patches and of other roles, and shrink the database file")
    p.add_argument("--keep", type=int, help="number of newest patches to keep (default: KEEP_PATCHES, 3)")
    p.set_defaults(func=cmd_prune)

    p = sub.add_parser("status", help="show what is in the database")
    p.add_argument("--demo", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("demo", help="create made-up games to try the interface")
    p.add_argument("--matches", type=int, default=6000)
    p.add_argument("--min-games", type=int, default=80)
    p.add_argument("--seed", type=int, default=1)
    p.set_defaults(func=cmd_demo)

    args = parser.parse_args(argv)
    args.func(args, Settings.from_env())


if __name__ == "__main__":
    main()
