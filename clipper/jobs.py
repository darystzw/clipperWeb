"""Runs clipper jobs (live / vod / post) as child processes of the web app, with logs you can read in the browser."""
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time

from .config import SETTING_KEYS
from .ranges import parse_ranges, suggestions_from_log

PUBLIC_OPTS = ("source", "name", "captions", "hook_trim", "auto_approve", "threshold", "caption_model",
               "caption_language", "ranges", "suggest", "twitch_chat", "youtube_chat", "dry_run")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,60}$")
MODELS = tuple(SETTING_KEYS["caption_model"]["choices"])


def build_args(kind, o):
    """Turn the web form into CLI arguments. Everything is validated; nothing is passed through a shell."""
    if kind == "post":
        return ["post"] + (["--dry-run"] if o.get("dry_run", True) else []), "posting" + (" (dry run)" if o.get("dry_run", True) else "")
    if kind not in ("live", "vod"):
        raise ValueError("unknown job type")
    src = (o.get("source") or "").strip()
    if not src or src.startswith("-"):
        raise ValueError("enter a video link or file path")
    if kind == "live" and not re.match(r"^https?://", src):
        raise ValueError("a live stream needs a link starting with http:// or https://")
    if kind == "vod" and not (re.match(r"^https?://", src) or os.path.isfile(src)):
        raise ValueError("that isn’t a link or a file on this computer")
    args = [kind, src]
    name = (o.get("name") or "").strip()
    if name:
        if not NAME_RE.match(name):
            raise ValueError("name may only use letters, numbers, dots, dashes and underscores")
        args += ["--name", name]
    for key, flag in (("captions", "captions"), ("hook_trim", "hook-trim"), ("auto_approve", "auto-approve")):
        if key in o and o[key] is not None:
            args.append(("--" if o[key] else "--no-") + flag)
    if o.get("threshold") not in (None, ""):
        t = float(o["threshold"])
        if not 1.0 <= t <= 10.0:
            raise ValueError("threshold must be between 1 and 10")
        args += ["--threshold", str(t)]
    if o.get("caption_model"):
        if o["caption_model"] not in MODELS:
            raise ValueError("unknown Whisper model")
        args += ["--caption-model", o["caption_model"]]
    lang = (o.get("caption_language") or "").strip()
    if lang:
        if not re.match(r"^[A-Za-z-]{2,10}$", lang):
            raise ValueError("language should be a code such as en")
        args += ["--caption-language", lang]
    ranges = (o.get("ranges") or "").strip()
    suggest = bool(o.get("suggest"))
    if suggest and ranges:
        raise ValueError("clear the exact times, or skip Find moments and cut those times directly")
    if suggest:
        if kind != "vod":
            raise ValueError("finding moments first only works on a video, not a live stream")
        args += ["--suggest"]
    elif ranges:
        if kind != "vod":
            raise ValueError("exact times only work on a video, not a live stream")
        parse_ranges(ranges)
        args += ["--ranges", ranges]
    if kind == "live":
        tw = (o.get("twitch_chat") or "").strip().lstrip("#")
        if tw:
            if not re.match(r"^[A-Za-z0-9_]{2,40}$", tw):
                raise ValueError("Twitch channel name looks wrong")
            args += ["--twitch-chat", tw]
        yt = (o.get("youtube_chat") or "").strip()
        if yt:
            from .chat import parse_youtube_id
            parse_youtube_id(yt)                                   # raises ValueError if unusable
            args += ["--youtube-chat", yt]
    kind_name = "Moments" if suggest else {"live": "Live", "vod": "Video"}[kind]
    label = "%s %s" % (kind_name, src if len(src) <= 60 else src[:57] + "…")
    return args, label


class Job:
    def __init__(self, jid, kind, label, args, log_path, proc, opts=None):
        self.id, self.kind, self.label, self.args, self.opts = jid, kind, label, args, dict(opts or {})
        self.log_path, self.proc = log_path, proc
        self.started, self.ended, self.stopped = time.time(), None, False

    @property
    def status(self):
        rc = self.proc.poll()
        if rc is None:
            return "running"
        if self.ended is None:
            self.ended = time.time()
        return "stopped" if self.stopped else ("finished" if rc == 0 else "failed")


def tail(path, n):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(size - 65536, 0))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    lines = [ln.rstrip("\r") for ln in text.splitlines() if ln.strip()]
    return lines[-n:]


class JobManager:
    def __init__(self, log_dir, python=None, db=None):
        self.log_dir = log_dir
        self.python = python or sys.executable
        self.db = db
        self.jobs = {}
        self._next = 1
        self._lock = threading.Lock()
        if db is not None:
            db.mark_running_jobs_stopped()
            rows = db.list_job_rows(1)
            if rows:
                self._next = rows[0]["id"] + 1

    def start(self, kind, o, created_by=None):
        args, label = build_args(kind, o)
        os.makedirs(self.log_dir, exist_ok=True)
        with self._lock:
            if kind == "post" and any(j.kind == "post" and j.status == "running" for j in self.jobs.values()):
                raise ValueError("the posting worker is already running")
            now = time.time()
            if self.db is not None:
                # Reserve id in DB after log_path is known; compute next id safely
                jid = self._next
                self._next += 1
                log_path = os.path.join(self.log_dir, "job_%d_%d.log" % (jid, int(now)))
                db_id = self.db.add_job_row(kind, label, o, log_path, now, created_by=created_by)
                if db_id != jid:
                    jid = db_id
                    self._next = max(self._next, jid + 1)
            else:
                jid = self._next
                self._next += 1
                log_path = os.path.join(self.log_dir, "job_%d_%d.log" % (jid, int(now)))
            env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8",
                       PYTHONPATH=ROOT + os.pathsep + os.environ.get("PYTHONPATH", ""))
            kw = {"start_new_session": True} if os.name != "nt" else {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
            logf = open(log_path, "wb")
            try:
                proc = subprocess.Popen([self.python, "-u", "-m", "clipper.cli"] + args, stdout=logf, stderr=subprocess.STDOUT,
                                        stdin=subprocess.DEVNULL, env=env, cwd=os.getcwd(), **kw)
            finally:
                logf.close()
            job = self.jobs[jid] = Job(jid, kind, label, args, log_path, proc, o)
            job.started = now
            job._synced = False
        return self.describe(job)

    def retry(self, jid):
        """Start the same job again (a download resumes from its partial file)."""
        job = self.jobs.get(jid)
        if job:
            if job.status == "running":
                raise ValueError("that job is still running")
            return self.start(job.kind, job.opts)
        if self.db is not None:
            row = self.db.get_job_row(jid)
            if row:
                return self.start(row["kind"], json.loads(row["opts"]))
        raise KeyError(jid)

    def _sync_job(self, job):
        st = job.status
        if self.db is not None and st != "running" and not getattr(job, "_synced", False):
            self.db.update_job_row(job.id, st, job.proc.poll(), job.ended)
            job._synced = True
        return st

    def describe(self, job, lines=12):
        st = self._sync_job(job)
        log_lines = tail(job.log_path, 100 if job.opts.get("suggest") else lines)
        shown = log_lines[-lines:]
        sugg = suggestions_from_log(log_lines) if job.opts.get("suggest") else []
        opts = {k: job.opts[k] for k in PUBLIC_OPTS if k in job.opts and job.opts[k] not in (None, "")}
        return {"id": job.id, "kind": job.kind, "label": job.label, "status": st, "started": job.started,
                "ended": job.ended, "returncode": job.proc.poll(), "tail": shown, "suggest": bool(job.opts.get("suggest")),
                "suggestions": sugg, "opts": opts}

    def _describe_row(self, row, lines=12):
        opts_raw = json.loads(row["opts"])
        suggest = bool(opts_raw.get("suggest"))
        log_lines = tail(row["log_path"], 100 if suggest else lines)
        shown = log_lines[-lines:]
        sugg = suggestions_from_log(log_lines) if suggest else []
        opts = {k: opts_raw[k] for k in PUBLIC_OPTS if k in opts_raw and opts_raw[k] not in (None, "")}
        return {"id": row["id"], "kind": row["kind"], "label": row["label"], "status": row["status"],
                "started": row["started"], "ended": row["ended"], "returncode": row["returncode"],
                "tail": shown, "suggest": suggest, "suggestions": sugg, "opts": opts}

    def list(self):
        with self._lock:
            live = dict(self.jobs)
        out = {jid: self.describe(j) for jid, j in live.items()}
        if self.db is not None:
            for row in self.db.list_job_rows(50):
                if row["id"] not in out:
                    out[row["id"]] = self._describe_row(row)
        return [out[jid] for jid in sorted(out, reverse=True)]

    def log(self, jid, n=300):
        job = self.jobs.get(jid)
        if job:
            return tail(job.log_path, n)
        if self.db is not None:
            row = self.db.get_job_row(jid)
            if row:
                return tail(row["log_path"], n)
        raise KeyError(jid)

    def stop(self, jid):
        job = self.jobs.get(jid)
        if not job:
            raise KeyError(jid)
        if job.proc.poll() is None:
            job.stopped = True
            _kill_tree(job.proc)
        return self.describe(job)

    def stop_all(self):
        for job in list(self.jobs.values()):
            if job.proc.poll() is None:
                job.stopped = True
                _kill_tree(job.proc)


def _kill_tree(proc):
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        proc.wait(timeout=8)
    except subprocess.TimeoutExpired:
        try:
            if os.name != "nt":
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            proc.wait(timeout=5)
        except Exception:
            pass
    except (ProcessLookupError, PermissionError):
        pass
