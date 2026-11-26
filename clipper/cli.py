import argparse
import os

from . import accounts as accts
from .config import Config
from .db import DB
from .pipeline import Pipeline
from .ranges import parse_ranges
from .scheduler import run_posting
from .uploaders import get_uploader


def _ask(prompt, default=None):
    v = input("%s%s: " % (prompt, " [%s]" % default if default else "")).strip()
    return v or default


def _add_interactive(cfg):
    print("Platforms: " + ", ".join(accts.SUPPORTED))
    for k, v in accts.PLANNED.items():
        print("  (%s: %s)" % (k, v))
    platform = _ask("Platform", "youtube")
    label = _ask("Label for this account (e.g. main-channel)")
    per_day = _ask("Posts per day", str(cfg.posts_per_day))
    source = _ask("Only post clips from one stream/video name? (blank = all)", "")
    options = None
    if platform == "tiktok":
        print("TikTok modes: draft = clip lands in your TikTok inbox and you tap Post (works for unaudited apps);")
        print("              direct = posts automatically, but unaudited apps are forced to private.")
        options = {"mode": _ask("TikTok mode", "draft")}
    acc = accts.add(cfg.accounts_path, platform, label, posts_per_day=int(per_day), source=source or None,
                    options=options)
    print("added %s" % acc.id)
    if platform != "dryrun" and _ask("Sign in now? (y/n)", "y").lower().startswith("y"):
        get_uploader(acc, cfg).authorize()
    return acc


def _accounts_cmd(a, cfg):
    if a.action == "list":
        rows = accts.load(cfg.accounts_path)
        if not rows:
            print("no accounts yet; run: clipper setup")
        for r in rows:
            print("%-28s %-8s %s/day  %s%s" % (r.id, "on" if r.enabled else "OFF", r.posts_per_day or cfg.posts_per_day,
                                              r.platform, "  source=%s" % r.source if r.source else ""))
    elif a.action == "add":
        opts = dict(o.split("=", 1) for o in (a.option or [])) or None
        accts.add(cfg.accounts_path, a.platform, a.label, posts_per_day=a.posts_per_day, source=a.source, options=opts)
    elif a.action == "remove":
        accts.remove(cfg.accounts_path, a.id)
    elif a.action in ("enable", "disable"):
        accts.set_enabled(cfg.accounts_path, a.id, a.action == "enable")
    elif a.action == "auth":
        acc = next((x for x in accts.load(cfg.accounts_path) if x.id == a.id), None)
        if not acc:
            raise SystemExit("no account %s" % a.id)
        get_uploader(acc, cfg).authorize()


def main():
    from . import __version__
    ap = argparse.ArgumentParser(prog="clipper")
    ap.add_argument("--version", action="version", version="clipper %s\nrunning from: %s" % (
        __version__, os.path.dirname(os.path.abspath(__file__))))
    sub = ap.add_subparsers(dest="cmd", required=True)

    def source_args(p):
        p.add_argument("--name", default=None)
        p.add_argument("--threshold", type=float, default=None)
        p.add_argument("--captions", action=argparse.BooleanOptionalAction, default=None, help="burn in Whisper captions")
        p.add_argument("--caption-model", default=None, help="tiny|base|small|medium|large-v3")
        p.add_argument("--caption-language", default=None, help="e.g. en (default: auto)")
        p.add_argument("--hook-trim", action=argparse.BooleanOptionalAction, default=None, help="start each clip on its strongest sentence (needs Whisper)")
        p.add_argument("--auto-approve", action=argparse.BooleanOptionalAction, default=None, help="skip the review queue (clips post without you watching them)")

    lv = sub.add_parser("live", help="clip a live stream while it is running")
    lv.add_argument("url")
    lv.add_argument("--twitch-chat", default=None, metavar="CHANNEL")
    lv.add_argument("--youtube-chat", default=None, metavar="VIDEO_URL_OR_ID")
    source_args(lv)

    vd = sub.add_parser("vod", help="clip an old stream/video (URL or local file)")
    vd.add_argument("source")
    vd.add_argument("--ranges", default=None,
                    help="exact cuts, e.g. 1:02-1:40, 12:00-12:45. Omit this and moments are found automatically")
    vd.add_argument("--suggest", action="store_true",
                    help="print recommended cut times and do not cut")
    source_args(vd)

    sub.add_parser("setup", help="choose which accounts and platforms to post on")
    ac = sub.add_parser("accounts", help="manage posting accounts")
    ac.add_argument("action", choices=["list", "add", "remove", "enable", "disable", "auth"])
    ac.add_argument("id", nargs="?")
    ac.add_argument("--platform", default="youtube")
    ac.add_argument("--label", default="main")
    ac.add_argument("--posts-per-day", type=int, default=None)
    ac.add_argument("--source", default=None)
    ac.add_argument("--option", action="append", metavar="KEY=VALUE", help="platform option, e.g. mode=draft")

    ps = sub.add_parser("post", help="post ready clips on each account's schedule")
    ps.add_argument("--once", action="store_true")
    ps.add_argument("--dry-run", action="store_true", help="never upload; just print what would post")
    ps.add_argument("--account", default=None, help="only this account id")
    dm = sub.add_parser("daemon", help="run scheduled jobs and posting worker headless")
    dm.add_argument("--dry-run", action="store_true", help="never upload; just print what would post")
    dm.add_argument("--account", default=None, help="only this account id")
    sub.add_parser("status")
    for nm, hp in (("web", "open the web app (run jobs, review, accounts, posting, settings)"),
                   ("review", "open the web app on the review screen")):
        rv = sub.add_parser(nm, help=hp)
        rv.add_argument("--port", type=int, default=None)
        rv.add_argument("--no-browser", action="store_true")
    sub.add_parser("queue", help="list clips waiting for review")
    for name in ("approve", "reject"):
        x = sub.add_parser(name, help="%s clips by id" % name)
        x.add_argument("ids", nargs="+", type=int)
    a = ap.parse_args()

    cfg = Config.load()
    if a.cmd == "setup":
        print("Let's set up where clips get posted. Ctrl+C to stop.")
        while True:
            _add_interactive(cfg)
            if not _ask("Add another account? (y/n)", "n").lower().startswith("y"):
                break
        _accounts_cmd(argparse.Namespace(action="list"), cfg)
        return
    if a.cmd == "accounts":
        try:
            _accounts_cmd(a, cfg)
        except ValueError as e:
            raise SystemExit(str(e))
        return

    db = DB(cfg.db_path)
    if a.cmd == "status":
        print(db.stats())
        return
    if a.cmd in ("web", "review"):
        from .web import serve
        serve(db, a.port or cfg.review_port, open_browser=not a.no_browser, page="review" if a.cmd == "review" else "")
        return
    if a.cmd == "queue":
        rows = db.list_clips("pending")
        for r in rows:
            print("#%-5d %-18s %3.0fs  score %5.1f  %s" % (r["id"], r["source"], r["end_s"] - r["start_s"], r["score"],
                                                          r["hook"] or ""))
        print("%d pending. Review them with: clipper review" % len(rows))
        return
    if a.cmd in ("approve", "reject"):
        state = "approved" if a.cmd == "approve" else "rejected"
        for cid in a.ids:
            print("#%d %s" % (cid, state if db.set_review(cid, state) else "not found"))
        return
    if a.cmd in ("post", "daemon"):
        rows = [r for r in accts.load(cfg.accounts_path) if not a.account or r.id == a.account]
        if not rows and a.cmd == "post":
            raise SystemExit("no accounts configured; run: clipper setup")
        ups = {}
        for r in rows:
            if a.dry_run:
                from .uploaders import DryRunUploader
                ups[r.id] = DryRunUploader()
            else:
                ups[r.id] = get_uploader(r, cfg)
        if a.cmd == "daemon":
            import threading
            from .agenda import fire_due
            from .jobs import JobManager
            db.release_starting()
            jm = JobManager(os.path.join(cfg.work_dir, "jobs"))
            stop = threading.Event()
            def _sched():
                while not stop.wait(20):
                    try:
                        fire_due(db, jm)
                    except Exception as e:
                        print("schedule error: %s" % e, flush=True)
            threading.Thread(target=_sched, daemon=True).start()
            print("Clipper daemon running (schedules + posting). Ctrl+C to stop.", flush=True)
            try:
                if rows:
                    run_posting(cfg, db, rows, ups, dry_run=a.dry_run)
                else:
                    while not stop.wait(60):
                        pass
            except KeyboardInterrupt:
                pass
            finally:
                stop.set()
                jm.stop_all()
            return
        waiting = db.review_counts().get("pending", 0)
        if waiting:
            print("%d clips are waiting for review and will not post until approved: clipper review" % waiting)
        run_posting(cfg, db, rows, ups, once=a.once, dry_run=a.dry_run)
        return

    from .ingest import require_ffmpeg
    require_ffmpeg()
    if a.threshold:
        cfg.threshold = a.threshold
    if a.captions is not None:
        cfg.captions = a.captions
    if a.hook_trim is not None:
        cfg.hook_trim = a.hook_trim
    if a.auto_approve is not None:
        cfg.require_review = not a.auto_approve
    if a.caption_model:
        cfg.caption_model = a.caption_model
    if a.caption_language:
        cfg.caption_language = a.caption_language

    if a.cmd == "vod":
        from .ingest import download_vod
        if os.path.exists(a.source):
            path = a.source
        else:
            print("Downloading %s…" % ("audio" if a.suggest else "video"), flush=True)
            path = download_vod(a.source, os.path.join(cfg.work_dir, "vod"), retries=cfg.download_retries,
                                wait_minutes=cfg.network_wait_minutes, audio_only=bool(a.suggest))
            print("Downloaded: %s" % path, flush=True)
        name = a.name or os.path.splitext(os.path.basename(path))[0]
        pipe = Pipeline(cfg, db, name)
        if a.ranges and a.suggest:
            raise SystemExit("use either --ranges or --suggest")
        try:
            ranges = parse_ranges(a.ranges) if a.ranges else []
        except ValueError as e:
            raise SystemExit(str(e))
        if a.suggest:
            pipe.run_suggest(path)
        elif ranges:
            pipe.run_ranges(path, ranges)
        else:
            pipe.run_vod(path)
    else:
        from .chat import CombinedChat, TwitchChatCounter, YouTubeChatCounter
        from .ingest import live_segments
        name = a.name or "live"
        seg_dir = os.path.join(cfg.work_dir, "live_" + name)
        counters = []
        if a.twitch_chat:
            counters.append(TwitchChatCounter(a.twitch_chat).start())
        if a.youtube_chat:
            counters.append(YouTubeChatCounter(a.youtube_chat).start())
        chat = CombinedChat(counters) if counters else None
        segs = live_segments(a.url, seg_dir, cfg.seg_seconds, cfg.live_reconnect_minutes)
        try:
            Pipeline(cfg, db, name).run_live(segs, chat)
        finally:
            segs.close()
            if chat:
                chat.stop()


if __name__ == "__main__":
    main()
