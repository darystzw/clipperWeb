import random
import time
from datetime import date, datetime, timedelta

from .config import Config
from .db import DB
from .uploaders import AuthError, QuotaExceeded, is_network_error


def plan_day(cfg: Config, day: date, key: str, per_day=None, windows=None):
    """Posting times for one account on one day, spread across its windows and spaced apart.
    Seeded by date+account so a restart reproduces the same plan."""
    per_day = per_day or cfg.posts_per_day
    wins = [tuple(w) for w in (windows or cfg.post_windows)]
    rng = random.Random("%s-%s" % (day.isoformat(), key))
    total = sum(b - a for a, b in wins)
    slots = []
    for a, b in wins:
        for _ in range(round(per_day * (b - a) / total)):
            minute = rng.uniform(a * 60, b * 60 - 1)
            slots.append(datetime(day.year, day.month, day.day) + timedelta(minutes=minute))
    slots.sort()
    gap = timedelta(minutes=cfg.min_post_gap_min)
    for i in range(1, len(slots)):
        if slots[i] - slots[i - 1] < gap:
            slots[i] = slots[i - 1] + gap
    return slots[:per_day]


def _midnight(d: datetime):
    return datetime(d.year, d.month, d.day).timestamp()


class _Safe(dict):
    def __missing__(self, k):
        return "{" + k + "}"


def make_title(acc, clip):
    """An edited title from the review screen wins; then the account's template; then the clip's hook sentence."""
    def field(k):
        try:
            return clip[k]
        except (KeyError, IndexError):
            return None
    if field("title"):
        return field("title")[:2200]
    hook = field("hook") or ""
    tpl = acc.title_template
    if not tpl:
        if hook:
            tpl = "{hook} #Shorts" if acc.platform == "youtube" else "{hook}"
        else:
            tpl = "Highlight #{id} #Shorts" if acc.platform == "youtube" else "Highlight #{id}"
    return tpl.format_map(_Safe(id=clip["id"], source=clip["source"], score="%.1f" % clip["score"], hook=hook))[:2200]


def run_posting(cfg: Config, db: DB, accounts, uploaders, once=False, now_fn=datetime.now, sleep_fn=time.sleep, dry_run=False):
    """Each enabled account posts on its own daily plan. Quota errors pause that account for the day.
    Other failures back it off 10 minutes; after 3 failures in a row the account is paused for the day
    (almost always an expired login or revoked access), so a bad credential can't burn through the queue."""
    accounts = [a for a in accounts if a.enabled]
    blocked_day, backoff, streak = {}, {}, {}
    shadow_acc, shadow_plat, shadow_pinned = {}, {}, set()  # dry run: pretend-posted clips, kept in memory only
    while True:
        now = now_fn()
        did = False
        for acc in accounts:
            if blocked_day.get(acc.id) == now.date() or backoff.get(acc.id, now) > now:
                continue
            pinned = next((sp for sp in db.due_scheduled_posts(now.timestamp(), acc.id) if sp["id"] not in shadow_pinned), None)
            if pinned:
                clip = db.get_clip(pinned["clip_id"])
                if not clip or clip["review"] != "approved":
                    if not dry_run:
                        db.mark_scheduled_post(pinned["id"], "failed", "clip missing or not approved")
                    else:
                        shadow_pinned.add(pinned["id"])
                    continue
            else:
                plan = plan_day(cfg, now.date(), acc.id, acc.posts_per_day, acc.post_windows)
                slots = plan[db.posted_since(acc.id, _midnight(now)) + len(shadow_acc.get(acc.id, [])):]
                if not slots or now < slots[0]:
                    continue
                clip = db.next_clip_for(acc, exclude=shadow_plat.get(acc.platform, ()))
            if not clip:
                continue
            try:
                title = make_title(acc, clip)
                if dry_run:
                    if pinned:
                        shadow_pinned.add(pinned["id"])
                    else:
                        shadow_acc.setdefault(acc.id, []).append(clip["id"])
                    shadow_plat.setdefault(acc.platform, set()).add(clip["id"])
                    print("[%s] DRY RUN: would post%s clip #%d as %r" % (acc.id, " pinned" if pinned else "", clip["id"], title))
                    streak[acc.id] = 0
                    did = True
                    continue
                url = uploaders[acc.id].upload(clip["path"], title, acc.description)
                db.mark_posted(clip["id"], acc, url, when=now.timestamp())
                if pinned:
                    db.mark_scheduled_post(pinned["id"], "posted")
                print("[%s] posted%s clip #%d -> %s" % (acc.id, " pinned" if pinned else "", clip["id"], url))
                streak[acc.id] = 0
                did = True
            except AuthError as e:
                print("[%s] login/permission problem, pausing today: %s  (fix with: clipper accounts auth %s)" % (acc.id, e, acc.id))
                blocked_day[acc.id] = now.date()
            except QuotaExceeded:
                print("[%s] quota exhausted, pausing until tomorrow" % acc.id)
                blocked_day[acc.id] = now.date()
            except Exception as e:
                if is_network_error(e):                      # bad connection, not a bad clip or account: wait and try again
                    print("[%s] network problem while uploading clip #%d (%s). Will retry in 5 minutes." % (acc.id, clip["id"], type(e).__name__))
                    backoff[acc.id] = now + timedelta(minutes=5)
                    continue
                print("[%s] upload failed for #%d: %s" % (acc.id, clip["id"], e))
                db.mark_attempt(clip["id"], acc, cfg.max_attempts)
                backoff[acc.id] = now + timedelta(minutes=10)
                streak[acc.id] = streak.get(acc.id, 0) + 1
                if streak[acc.id] >= 3:
                    print("[%s] 3 failures in a row, pausing today. Check login: clipper accounts auth %s" % (acc.id, acc.id))
                    blocked_day[acc.id] = now.date()
                    streak[acc.id] = 0
        if did:
            continue
        if once:
            return
        sleep_fn(30)
