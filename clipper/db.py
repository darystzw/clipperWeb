import json
import sqlite3
import time
from contextlib import closing

SCHEMA = """
CREATE TABLE IF NOT EXISTS clips (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    path TEXT NOT NULL,
    start_s REAL, end_s REAL,
    score REAL NOT NULL,
    title TEXT,
    created_at REAL NOT NULL,
    hook TEXT,
    review TEXT NOT NULL DEFAULT 'approved',    -- pending | approved | rejected
    created_by TEXT,
    reviewed_by TEXT
);
CREATE TABLE IF NOT EXISTS posts (
    clip_id INTEGER NOT NULL,
    account_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    status TEXT NOT NULL,                 -- posted | retry | failed
    url TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    posted_at REAL,
    PRIMARY KEY (clip_id, account_id)
);
CREATE TABLE IF NOT EXISTS schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,                 -- vod | live
    run_at REAL NOT NULL,               -- local unix time to start the job
    opts TEXT NOT NULL,                 -- JSON body accepted by the job starter
    status TEXT NOT NULL DEFAULT 'pending',  -- pending | starting | started | failed | cancelled
    job_id INTEGER,
    error TEXT,
    created_at REAL NOT NULL,
    created_by TEXT,
    repeat TEXT NOT NULL DEFAULT 'once'     -- once | daily | weekdays
);
CREATE TABLE IF NOT EXISTS scheduled_posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clip_id INTEGER NOT NULL,
    account_id TEXT NOT NULL,
    post_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',  -- pending | posted | failed | cancelled
    error TEXT,
    created_at REAL NOT NULL,
    created_by TEXT
);
CREATE TABLE IF NOT EXISTS activity_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS presets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    opts TEXT NOT NULL,
    created_at REAL NOT NULL,
    created_by TEXT
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    label TEXT NOT NULL,
    opts TEXT NOT NULL,
    log_path TEXT NOT NULL,
    status TEXT NOT NULL,
    returncode INTEGER,
    started REAL NOT NULL,
    ended REAL,
    created_by TEXT
);
"""


class DB:
    def __init__(self, path):
        self.path = path
        with closing(self._c()) as c:
            c.executescript(SCHEMA)
            cols = {r["name"] for r in c.execute("PRAGMA table_info(clips)")}
            if "hook" not in cols:                       # databases from earlier versions
                c.execute("ALTER TABLE clips ADD COLUMN hook TEXT")
            if "review" not in cols:                     # old clips predate review: treat as approved
                c.execute("ALTER TABLE clips ADD COLUMN review TEXT NOT NULL DEFAULT 'approved'")
            if "created_by" not in cols:
                c.execute("ALTER TABLE clips ADD COLUMN created_by TEXT")
            if "reviewed_by" not in cols:
                c.execute("ALTER TABLE clips ADD COLUMN reviewed_by TEXT")
            scols = {r["name"] for r in c.execute("PRAGMA table_info(schedules)")}
            if "created_by" not in scols:
                c.execute("ALTER TABLE schedules ADD COLUMN created_by TEXT")
            if "repeat" not in scols:
                c.execute("ALTER TABLE schedules ADD COLUMN repeat TEXT NOT NULL DEFAULT 'once'")
            c.commit()

    def _c(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA busy_timeout=10000")
        return c

    def add_clip(self, source, path, start, end, score, title=None, hook=None, review="approved", created_by=None):
        with closing(self._c()) as c, c:
            cur = c.execute(
                "INSERT INTO clips(source,path,start_s,end_s,score,title,created_at,hook,review,created_by) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (source, path, start, end, score, title, time.time(), hook, review, created_by))
            return cur.lastrowid

    def get_clip(self, clip_id):
        with closing(self._c()) as c:
            return c.execute("SELECT * FROM clips WHERE id=?", (clip_id,)).fetchone()

    def list_clips(self, review=None, limit=500):
        q, args = "SELECT * FROM clips", []
        if review:
            q += " WHERE review=?"
            args.append(review)
        q += " ORDER BY score DESC, id DESC LIMIT ?"
        with closing(self._c()) as c:
            return c.execute(q, args + [limit]).fetchall()

    def set_review(self, clip_id, review, title=None, reviewed_by=None):
        if review not in ("pending", "approved", "rejected"):
            raise ValueError("bad review state %r" % review)
        with closing(self._c()) as c, c:
            if title is None:
                n = c.execute("UPDATE clips SET review=?, reviewed_by=COALESCE(?, reviewed_by) WHERE id=?",
                              (review, reviewed_by, clip_id)).rowcount
            else:
                n = c.execute("UPDATE clips SET review=?, title=?, reviewed_by=COALESCE(?, reviewed_by) WHERE id=?",
                              (review, title.strip() or None, reviewed_by, clip_id)).rowcount
        return n > 0

    def bulk_review(self, clip_ids, review, reviewed_by=None):
        if review not in ("pending", "approved", "rejected"):
            raise ValueError("bad review state %r" % review)
        ids = [int(i) for i in clip_ids]
        if not ids:
            return 0
        q = "UPDATE clips SET review=?, reviewed_by=COALESCE(?, reviewed_by) WHERE id IN (%s)" % ",".join("?" * len(ids))
        with closing(self._c()) as c, c:
            return c.execute(q, [review, reviewed_by] + ids).rowcount

    def purge_rejected(self):
        """Delete rejected clips (that have no posted history) from DB and remove their files from disk."""
        import os
        with closing(self._c()) as c, c:
            rows = c.execute(
                "SELECT id, path FROM clips WHERE review='rejected' "
                "AND NOT EXISTS (SELECT 1 FROM posts p WHERE p.clip_id=clips.id AND p.status='posted')"
            ).fetchall()
            files_removed = 0
            for r in rows:
                if r["path"] and os.path.isfile(r["path"]):
                    try:
                        os.remove(r["path"])
                        files_removed += 1
                    except OSError:
                        pass
                c.execute("DELETE FROM scheduled_posts WHERE clip_id=?", (r["id"],))
                c.execute("DELETE FROM posts WHERE clip_id=?", (r["id"],))
                c.execute("DELETE FROM clips WHERE id=?", (r["id"],))
        return {"deleted": len(rows), "files_removed": files_removed}

    def list_posts(self, limit=100):
        q = ("SELECT p.clip_id,p.account_id,p.platform,p.status,p.url,p.attempts,p.posted_at,c.title,c.hook,c.source "
             "FROM posts p JOIN clips c ON c.id=p.clip_id ORDER BY COALESCE(p.posted_at,0) DESC, p.clip_id DESC LIMIT ?")
        with closing(self._c()) as c:
            return c.execute(q, (limit,)).fetchall()

    def review_counts(self):
        with closing(self._c()) as c:
            return {r["review"]: r["n"] for r in c.execute("SELECT review, COUNT(*) n FROM clips GROUP BY review")}

    def clips_created_since(self, ts):
        with closing(self._c()) as c:
            return c.execute("SELECT COUNT(*) FROM clips WHERE created_at>=?", (ts,)).fetchone()[0]

    def next_clip_for(self, acc, exclude=()):
        """Best-scoring clip this account hasn't handled. A clip goes to at most ONE account per platform
        (two YouTube channels never get the same video) but can be cross-posted to different platforms."""
        q = """SELECT c.* FROM clips c
               WHERE c.review='approved'
                 AND NOT EXISTS (SELECT 1 FROM posts p WHERE p.clip_id=c.id AND p.account_id=?
                                 AND p.status IN ('posted','failed'))
                 AND NOT EXISTS (SELECT 1 FROM posts p WHERE p.clip_id=c.id AND p.platform=?
                                 AND p.status='posted')"""
        args = [acc.id, acc.platform]
        if acc.source:
            q += " AND c.source=?"
            args.append(acc.source)
        if exclude:
            q += " AND c.id NOT IN (%s)" % ",".join("?" * len(exclude))
            args += list(exclude)
        q += " ORDER BY c.score DESC, c.id LIMIT 1"
        with closing(self._c()) as c:
            return c.execute(q, args).fetchone()

    def posted_since(self, account_id, ts):
        with closing(self._c()) as c:
            return c.execute("SELECT COUNT(*) FROM posts WHERE status='posted' AND account_id=? AND posted_at>=?",
                             (account_id, ts)).fetchone()[0]

    def mark_posted(self, clip_id, acc, url, when=None):
        with closing(self._c()) as c, c:
            c.execute("""INSERT INTO posts(clip_id,account_id,platform,status,url,attempts,posted_at)
                         VALUES(?,?,?,'posted',?,1,?)
                         ON CONFLICT(clip_id,account_id) DO UPDATE SET status='posted',url=excluded.url,
                         posted_at=excluded.posted_at""",
                      (clip_id, acc.id, acc.platform, url, when or time.time()))

    def mark_attempt(self, clip_id, acc, max_attempts):
        first = "failed" if 1 >= max_attempts else "retry"
        with closing(self._c()) as c, c:
            c.execute("""INSERT INTO posts(clip_id,account_id,platform,status,attempts) VALUES(?,?,?,?,1)
                         ON CONFLICT(clip_id,account_id) DO UPDATE SET attempts=attempts+1,
                         status=CASE WHEN attempts+1>=? THEN 'failed' ELSE 'retry' END""",
                      (clip_id, acc.id, acc.platform, first, max_attempts))

    def add_schedule(self, kind, run_at, opts, created_by=None, repeat="once"):
        if repeat not in ("once", "daily", "weekdays"):
            raise ValueError("bad repeat %r" % repeat)
        with closing(self._c()) as c, c:
            cur = c.execute(
                "INSERT INTO schedules(kind,run_at,opts,status,created_at,created_by,repeat) VALUES(?,?,?,'pending',?,?,?)",
                (kind, float(run_at), json.dumps(opts), time.time(), created_by, repeat))
            return cur.lastrowid

    def get_schedule(self, sid):
        with closing(self._c()) as c:
            return c.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone()

    def list_schedules(self):
        """Waiting jobs, plus the newest finished ones."""
        q = """SELECT * FROM schedules
               WHERE status IN ('pending','starting')
                  OR id IN (SELECT id FROM schedules WHERE status NOT IN ('pending','starting') ORDER BY id DESC LIMIT 15)
               ORDER BY CASE WHEN status IN ('pending','starting') THEN 0 ELSE 1 END, run_at, id"""
        with closing(self._c()) as c:
            return c.execute(q).fetchall()

    def claim_due(self, now):
        """Mark due pending rows as starting and return them. A second caller will not get the same row."""
        with closing(self._c()) as c, c:
            rows = c.execute(
                "SELECT * FROM schedules WHERE status='pending' AND run_at<=? ORDER BY run_at, id", (now,)).fetchall()
            claimed = []
            for r in rows:
                n = c.execute("UPDATE schedules SET status='starting' WHERE id=? AND status='pending'", (r["id"],)).rowcount
                if n:
                    claimed.append(r)
            return claimed

    def finish_schedule(self, sid, status, job_id=None, error=None):
        with closing(self._c()) as c, c:
            c.execute("UPDATE schedules SET status=?, job_id=?, error=? WHERE id=?", (status, job_id, error, sid))

    def cancel_schedule(self, sid):
        with closing(self._c()) as c, c:
            n = c.execute("UPDATE schedules SET status='cancelled' WHERE id=? AND status='pending'", (sid,)).rowcount
        return n > 0

    def release_starting(self):
        """A crash between claim and start leaves the row 'starting'. Put it back so the next launch runs it."""
        with closing(self._c()) as c, c:
            c.execute("UPDATE schedules SET status='pending' WHERE status='starting'")

    # -- pinned / scheduled posts ------------------------------------
    def add_scheduled_post(self, clip_id, account_id, post_at, created_by=None):
        with closing(self._c()) as c, c:
            cur = c.execute(
                "INSERT INTO scheduled_posts(clip_id,account_id,post_at,status,created_at,created_by) VALUES(?,?,?,'pending',?,?)",
                (int(clip_id), account_id, float(post_at), time.time(), created_by))
            return cur.lastrowid

    def get_scheduled_post(self, spid):
        with closing(self._c()) as c:
            return c.execute("SELECT * FROM scheduled_posts WHERE id=?", (spid,)).fetchone()

    def list_scheduled_posts(self, limit=100):
        q = ("SELECT sp.*, c.title, c.hook, c.source FROM scheduled_posts sp "
             "LEFT JOIN clips c ON c.id=sp.clip_id "
             "ORDER BY CASE WHEN sp.status='pending' THEN 0 ELSE 1 END, sp.post_at, sp.id DESC LIMIT ?")
        with closing(self._c()) as c:
            return c.execute(q, (limit,)).fetchall()

    def due_scheduled_posts(self, now, account_id):
        with closing(self._c()) as c:
            return c.execute(
                "SELECT * FROM scheduled_posts WHERE status='pending' AND account_id=? AND post_at<=? ORDER BY post_at, id",
                (account_id, float(now))).fetchall()

    def mark_scheduled_post(self, spid, status, error=None):
        with closing(self._c()) as c, c:
            c.execute("UPDATE scheduled_posts SET status=?, error=? WHERE id=?", (status, error, spid))

    def cancel_scheduled_post(self, spid):
        with closing(self._c()) as c, c:
            n = c.execute("UPDATE scheduled_posts SET status='cancelled' WHERE id=? AND status='pending'", (spid,)).rowcount
        return n > 0

    # -- activity log ------------------------------------------------
    def log_activity(self, user, action, detail=None):
        with closing(self._c()) as c, c:
            c.execute("INSERT INTO activity_log(user,action,detail,created_at) VALUES(?,?,?,?)",
                      (user or "local", action, detail, time.time()))

    def list_activity(self, limit=50):
        with closing(self._c()) as c:
            return c.execute("SELECT * FROM activity_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    # -- presets & persistent jobs -----------------------------------
    def save_preset(self, name, opts, created_by=None):
        name = (name or "").strip()
        if not name:
            raise ValueError("enter a preset name")
        with closing(self._c()) as c, c:
            c.execute(
                "INSERT INTO presets(name,opts,created_at,created_by) VALUES(?,?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET opts=excluded.opts, created_by=COALESCE(excluded.created_by, presets.created_by)",
                (name, json.dumps(opts), time.time(), created_by))
            return c.execute("SELECT * FROM presets WHERE name=?", (name,)).fetchone()

    def list_presets(self):
        with closing(self._c()) as c:
            return c.execute("SELECT * FROM presets ORDER BY name").fetchall()

    def delete_preset(self, pid):
        with closing(self._c()) as c, c:
            return c.execute("DELETE FROM presets WHERE id=?", (int(pid),)).rowcount > 0

    def add_job_row(self, kind, label, opts, log_path, started, created_by=None):
        with closing(self._c()) as c, c:
            cur = c.execute(
                "INSERT INTO jobs(kind,label,opts,log_path,status,started,created_by) VALUES(?,?,?,?,'running',?,?)",
                (kind, label, json.dumps(opts), log_path, float(started), created_by))
            return cur.lastrowid

    def update_job_row(self, jid, status, returncode=None, ended=None):
        with closing(self._c()) as c, c:
            c.execute("UPDATE jobs SET status=?, returncode=?, ended=? WHERE id=?",
                      (status, returncode, ended, int(jid)))

    def get_job_row(self, jid):
        with closing(self._c()) as c:
            return c.execute("SELECT * FROM jobs WHERE id=?", (int(jid),)).fetchone()

    def list_job_rows(self, limit=50):
        with closing(self._c()) as c:
            return c.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    def mark_running_jobs_stopped(self):
        with closing(self._c()) as c, c:
            c.execute("UPDATE jobs SET status='stopped', ended=COALESCE(ended, ?) WHERE status='running'", (time.time(),))

    def stats(self):
        with closing(self._c()) as c:
            n = c.execute("SELECT COUNT(*) FROM clips").fetchone()[0]
            rows = c.execute("SELECT account_id, status, COUNT(*) n FROM posts GROUP BY account_id,status").fetchall()
            return {"clips": n, "review": self.review_counts(), "posts": {"%s/%s" % (r["account_id"], r["status"]): r["n"] for r in rows}}
