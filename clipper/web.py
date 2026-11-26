"""The clipper web app: one local page that runs jobs, reviews clips, manages accounts, posting and settings.

Security: binds to 127.0.0.1 only, every request needs the random token from the printed URL, and the Host header
must be localhost (blocks DNS-rebinding). Credentials you enter are written to private files on this computer.
"""
import importlib.util
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import traceback
import webbrowser
from dataclasses import asdict
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import __version__
from . import accounts as accts
from .agenda import fire_due, parse_when
from .config import Config, SCHEMA, save_settings, settings_values
from .db import DB
from .jobs import JobManager, build_args
from .scheduler import make_title, plan_day
from .uploaders import get_uploader, token_path

MAX_BODY = 2_000_000
PAGE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webui.html")


class ApiError(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status, self.msg = status, msg


def _spec(mod):
    try:
        return importlib.util.find_spec(mod) is not None
    except (ImportError, ValueError):
        return False


def tool_status():
    pip = "%s -m pip install " % sys.executable
    return [
        {"name": "FFmpeg", "ok": bool(shutil.which("ffmpeg") and shutil.which("ffprobe")),
         "hint": "Windows: winget install Gyan.FFmpeg, then open a new terminal"},
        {"name": "yt-dlp (video links)", "ok": _spec("yt_dlp"), "hint": pip + "yt-dlp"},
        {"name": "streamlink (live streams)", "ok": _spec("streamlink_cli"), "hint": pip + "streamlink"},
        {"name": "Whisper (captions, hook trimming)", "ok": _spec("faster_whisper"), "hint": pip + "faster-whisper"},
        {"name": "YouTube live chat signal", "ok": _spec("pytchat"), "hint": pip + "pytchat"},
        {"name": "YouTube uploads", "ok": _spec("googleapiclient") and _spec("google_auth_oauthlib"),
         "hint": pip + "google-api-python-client google-auth-oauthlib"},
    ]


def _row(r):
    keys = r.keys()
    d = {k: r[k] for k in ("id", "source", "score", "start_s", "end_s", "title", "hook", "review")}
    d["created_at"] = r["created_at"] if "created_at" in keys else None
    d["reviewed_by"] = r["reviewed_by"] if "reviewed_by" in keys else None
    return d


class _Handler(BaseHTTPRequestHandler):
    server_version = "clipper-web"

    def log_message(self, *a):
        pass

    # ------------------------------------------------------------- plumbing
    def _send(self, status, body, ctype="application/json", extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, status=200):
        self._send(status, json.dumps(obj).encode())

    def _body(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        if n > MAX_BODY:
            raise ApiError(413, "request too large")
        try:
            data = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            raise ApiError(400, "bad JSON")
        if not isinstance(data, dict):
            raise ApiError(400, "expected a JSON object")
        return data

    def _guard(self, q):
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
        if host not in ("127.0.0.1", "localhost"):
            raise ApiError(403, "forbidden host")
        tok = (q.get("t") or [self.headers.get("X-Token", "")])[0]
        if not secrets.compare_digest(tok or "", self.server.token):
            raise ApiError(403, "forbidden")

    def _dispatch(self, method):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            self._guard(q)
            self._route(method, u.path, q)
        except ApiError as e:
            self._json({"error": e.msg}, e.status)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:                                   # never leak a traceback to the page
            traceback.print_exc()
            self._json({"error": "%s: %s" % (type(e).__name__, e)}, 500)

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    # ------------------------------------------------------------- helpers
    @property
    def cfg(self):
        return Config.load(self.server.settings_path)

    def _user(self):
        return (self.headers.get("X-User") or "").strip()[:40] or "local"

    def _sched_view(self, r):
        opts = json.loads(r["opts"])
        return {"id": r["id"], "kind": r["kind"], "status": r["status"], "run_at": r["run_at"],
                "source": opts.get("source") or "", "ranges": opts.get("ranges") or "",
                "suggest": bool(opts.get("suggest")), "error": r["error"], "job_id": r["job_id"],
                "created_at": r["created_at"],
                "created_by": r["created_by"] if "created_by" in r.keys() else None,
                "repeat": r["repeat"] if "repeat" in r.keys() else "once"}

    def _acc(self, acc_id):
        for a in accts.load(self.cfg.accounts_path):
            if a.id == acc_id:
                return a
        raise ApiError(404, "no such account")

    def _acc_view(self, a):
        cfg = self.cfg
        needs = a.platform in ("youtube", "tiktok", "x")
        d = asdict(a)
        d.update(needs_credentials=needs, has_credentials=(os.path.exists(a.client_secrets) if needs else True),
                 connected=(a.platform == "dryrun" or os.path.exists(token_path(a, cfg))),
                 platform_help=accts.SUPPORTED.get(a.platform, ""))
        return d

    def _uploader(self, acc):
        return self.server.make_uploader(acc, self.cfg)

    # ------------------------------------------------------------- routes
    def _route(self, m, path, q):
        s, db = self.server, self.server.db
        parts = [p for p in path.split("/") if p]

        if m == "GET" and path == "/":
            with open(PAGE_PATH, encoding="utf-8") as f:
                html = f.read().replace("__TOKEN__", s.token)
            return self._send(200, html.encode(), "text/html; charset=utf-8")

        if m == "GET" and path == "/api/status":
            st = db.stats()
            posted_total = sum(v for k, v in st["posts"].items() if k.endswith("/posted"))
            midnight = datetime.combine(datetime.now().date(), datetime.min.time()).timestamp()
            cfg = self.cfg
            posted_today = sum(db.posted_since(a.id, midnight) for a in accts.load(cfg.accounts_path))
            return self._json({"version": __version__, "cwd": os.getcwd(), "code_dir": os.path.dirname(os.path.abspath(__file__)), "clips": st["clips"], "review": st["review"],
                               "posted_total": posted_total, "posted_today": posted_today, "tools": tool_status(),
                               "accounts": len(accts.load(cfg.accounts_path)),
                               "running_jobs": sum(1 for j in s.jobs.list() if j["status"] == "running")})

        if path == "/api/settings":
            if m == "GET":
                return self._json({"schema": SCHEMA, "values": settings_values(self.cfg)})
            try:
                cfg = save_settings(self._body(), s.settings_path)
            except ValueError as e:
                raise ApiError(400, str(e))
            return self._json({"values": settings_values(cfg)})

        # ---- jobs
        if path == "/api/jobs":
            if m == "GET":
                return self._json(s.jobs.list())
            body = self._body()
            try:
                res = s.jobs.start(body.pop("kind", ""), body, created_by=self._user())
                db.log_activity(self._user(), "start_job", res.get("label"))
                return self._json(res)
            except ValueError as e:
                raise ApiError(400, str(e))

        if path == "/api/schedules":
            if m == "GET":
                return self._json([self._sched_view(r) for r in db.list_schedules()])
            body = self._body()
            try:
                run_at = parse_when(body.pop("run_at", None))
                kind = str(body.pop("kind", ""))
                repeat = str(body.pop("repeat", "once") or "once")
                build_args(kind, body)
                sid = db.add_schedule(kind, run_at, body, created_by=self._user(), repeat=repeat)
                db.log_activity(self._user(), "create_schedule", "%s (%s) %s" % (kind, repeat, body.get("source") or ""))
            except (ValueError, TypeError) as e:
                raise ApiError(400, str(e))
            return self._json(self._sched_view(db.get_schedule(sid)))

        if path == "/api/presets":
            if m == "GET":
                return self._json([{"id": r["id"], "name": r["name"], "opts": json.loads(r["opts"])} for r in db.list_presets()])
            body = self._body()
            try:
                name = str(body.get("name") or "").strip()
                opts = body.get("opts")
                if not isinstance(opts, dict):
                    raise ValueError("invalid preset options")
                r = db.save_preset(name, opts, created_by=self._user())
                db.log_activity(self._user(), "save_preset", name)
            except ValueError as e:
                raise ApiError(400, str(e))
            return self._json({"id": r["id"], "name": r["name"], "opts": json.loads(r["opts"])})
        if m == "POST" and len(parts) == 4 and parts[:2] == ["api", "presets"] and parts[3] == "delete":
            try:
                pid = int(parts[2])
            except ValueError:
                raise ApiError(404, "no such preset")
            if not db.delete_preset(pid):
                raise ApiError(404, "no such preset")
            return self._json({"ok": True})
        if m == "POST" and len(parts) == 4 and parts[:2] == ["api", "schedules"] and parts[3] == "cancel":
            try:
                sid = int(parts[2])
            except ValueError:
                raise ApiError(404, "no such schedule")
            if not db.cancel_schedule(sid):
                raise ApiError(404, "that schedule is not waiting")
            return self._json({"ok": True})
        if len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] in ("log", "stop", "retry"):
            try:
                jid = int(parts[2])
                if parts[3] == "log" and m == "GET":
                    return self._json({"lines": s.jobs.log(jid, int((q.get("n") or ["300"])[0]))})
                if parts[3] == "stop" and m == "POST":
                    return self._json(s.jobs.stop(jid))
                if parts[3] == "retry" and m == "POST":
                    try:
                        return self._json(s.jobs.retry(jid))
                    except ValueError as e:
                        raise ApiError(400, str(e))
            except KeyError:
                raise ApiError(404, "no such job")

        # ---- accounts
        if path == "/api/accounts":
            cfg = self.cfg
            if m == "GET":
                return self._json({"accounts": [self._acc_view(a) for a in accts.load(cfg.accounts_path)],
                                   "platforms": accts.SUPPORTED})
            b = self._body()
            try:
                opts = b.get("options") if isinstance(b.get("options"), dict) else None
                a = accts.add(cfg.accounts_path, str(b.get("platform", "")), str(b.get("label", "")).strip() or "main",
                              posts_per_day=int(b["posts_per_day"]) if b.get("posts_per_day") else None,
                              source=(b.get("source") or "").strip() or None, options=opts)
            except (ValueError, TypeError) as e:
                raise ApiError(400, str(e))
            return self._json(self._acc_view(a))
        if len(parts) >= 3 and parts[:2] == ["api", "accounts"]:
            return self._account_route(m, parts[2], parts[3:], q)

        # ---- plan / posts
        if m == "GET" and path == "/api/plan":
            cfg, now = self.cfg, datetime.now()
            midnight = datetime.combine(now.date(), datetime.min.time()).timestamp()
            end_of_day = midnight + 86400
            out, up_next = [], []
            used_plat = {}
            pinned_all = [r for r in db.list_scheduled_posts(100) if r["status"] == "pending"]
            for a in accts.load(cfg.accounts_path):
                plan = plan_day(cfg, now.date(), a.id, a.posts_per_day, a.post_windows)
                posted = db.posted_since(a.id, midnight)
                out.append({"id": a.id, "platform": a.platform, "enabled": a.enabled,
                            "posted_today": posted, "slots": [t.isoformat() for t in plan]})
                if not a.enabled:
                    continue
                # Pinned posts for this account today
                for sp in pinned_all:
                    if sp["account_id"] == a.id and sp["post_at"] < end_of_day:
                        clip = db.get_clip(sp["clip_id"])
                        if clip and clip["review"] == "approved":
                            used_plat.setdefault(a.platform, set()).add(clip["id"])
                            up_next.append({"time": datetime.fromtimestamp(sp["post_at"]).isoformat(),
                                            "account_id": a.id, "platform": a.platform,
                                            "clip_id": clip["id"], "title": make_title(a, clip),
                                            "pinned": True})
                # Auto slots remaining today
                for t in plan[posted:]:
                    clip = db.next_clip_for(a, exclude=used_plat.get(a.platform, ()))
                    if not clip:
                        break
                    used_plat.setdefault(a.platform, set()).add(clip["id"])
                    up_next.append({"time": t.isoformat(), "account_id": a.id, "platform": a.platform,
                                    "clip_id": clip["id"], "title": make_title(a, clip), "pinned": False})
            up_next.sort(key=lambda x: x["time"])
            return self._json({"now": now.isoformat(), "accounts": out, "up_next": up_next})
        if m == "GET" and path == "/api/posts":
            return self._json([dict(r) for r in db.list_posts(100)])
        if path == "/api/scheduled_posts":
            if m == "GET":
                return self._json([dict(r) for r in db.list_scheduled_posts(100)])
            body = self._body()
            try:
                cid = int(body.get("clip_id"))
                acc_id = str(body.get("account_id") or "").strip()
                if not acc_id:
                    raise ValueError("choose an account")
                self._acc(acc_id)
                clip = db.get_clip(cid)
                if not clip:
                    raise ApiError(404, "no such clip")
                post_at = parse_when(body.get("post_at"))
                spid = db.add_scheduled_post(cid, acc_id, post_at, created_by=self._user())
                db.log_activity(self._user(), "pin_post", "clip #%d -> %s" % (cid, acc_id))
            except (ValueError, TypeError) as e:
                raise ApiError(400, str(e))
            return self._json(dict(db.get_scheduled_post(spid)))
        if m == "POST" and len(parts) == 4 and parts[:2] == ["api", "scheduled_posts"] and parts[3] == "cancel":
            try:
                spid = int(parts[2])
            except ValueError:
                raise ApiError(404, "no such scheduled post")
            if not db.cancel_scheduled_post(spid):
                raise ApiError(404, "that pinned post is not waiting")
            db.log_activity(self._user(), "cancel_pinned_post", "#%d" % spid)
            return self._json({"ok": True})
        if m == "GET" and path == "/api/activity":
            return self._json([dict(r) for r in db.list_activity(50)])

        # ---- clips / review
        if m == "GET" and path == "/api/clips":
            state = (q.get("review") or ["pending"])[0]
            return self._json([_row(r) for r in db.list_clips(None if state == "all" else state)])
        if m == "POST" and path == "/api/clips/bulk":
            b = self._body()
            try:
                ids = b.get("ids") or []
                rev = b["review"]
                n = db.bulk_review(ids, rev, reviewed_by=self._user())
                if n:
                    db.log_activity(self._user(), "bulk_" + rev, "%d clip(s)" % n)
            except (ValueError, KeyError, TypeError) as e:
                raise ApiError(400, "bad request: %s" % e)
            return self._json({"ok": True, "updated": n})
        if m == "POST" and path == "/api/clips/purge_rejected":
            res = db.purge_rejected()
            db.log_activity(self._user(), "purge_rejected", "%d deleted" % res["deleted"])
            return self._json(res)
        if m == "POST" and len(parts) == 3 and parts[:2] == ["api", "clips"]:
            b = self._body()
            try:
                cid = int(parts[2])
                ok = db.set_review(cid, b["review"], b.get("title"), reviewed_by=self._user())
                if ok:
                    db.log_activity(self._user(), "review_" + b["review"], "clip #%d" % cid)
            except (ValueError, KeyError) as e:
                raise ApiError(400, "bad request: %s" % e)
            return self._json({"ok": ok}, 200 if ok else 404)
        if m == "GET" and len(parts) == 2 and parts[0] == "video":
            try:
                row = db.get_clip(int(parts[1]))
            except ValueError:
                row = None
            if not row:
                raise ApiError(404, "no such clip")
            return self._video(row["path"])
        if m == "GET" and len(parts) == 2 and parts[0] == "thumb":
            try:
                row = db.get_clip(int(parts[1]))
            except ValueError:
                row = None
            if not row:
                raise ApiError(404, "no such clip")
            return self._thumb(row)

        raise ApiError(404, "not found")

    # ------------------------------------------------------------- accounts
    def _account_route(self, m, acc_id, rest, q):
        cfg, s = self.cfg, self.server
        acc = self._acc(acc_id)
        if m == "POST" and not rest:
            b = self._body()
            try:
                changes = {k: b[k] for k in ("enabled", "posts_per_day", "source", "title_template", "description", "options") if k in b}
                return self._json(self._acc_view(accts.update(cfg.accounts_path, acc_id, **changes)))
            except (ValueError, TypeError) as e:
                raise ApiError(400, str(e))
        if m == "POST" and rest == ["remove"]:
            accts.remove(cfg.accounts_path, acc_id)
            try:
                os.remove(token_path(acc, cfg))
            except OSError:
                pass
            return self._json({"ok": True})
        if len(rest) == 2 and rest[0] == "auth":
            return self._auth_route(m, acc, rest[1], cfg)
        raise ApiError(404, "not found")

    def _auth_route(self, m, acc, step, cfg):
        s, up = self.server, None
        if acc.platform == "dryrun":
            raise ApiError(400, "dry-run accounts need no sign-in")
        if m == "GET" and step == "status":
            st = s.yt_auth.get(acc.id) or {"state": "idle", "message": ""}
            return self._json(dict(st, connected=os.path.exists(token_path(acc, cfg))))
        if m != "POST":
            raise ApiError(404, "not found")
        b = self._body()
        up = self._uploader(acc)
        try:
            if step == "credentials":
                if acc.platform == "youtube":
                    up.save_client_secrets(b.get("client_secret_json", ""))
                elif acc.platform == "tiktok":
                    up.save_credentials(b.get("client_key", ""), b.get("client_secret", ""), b.get("redirect_uri", ""))
                elif acc.platform == "x":
                    up.save_credentials(b.get("client_id", ""), b.get("client_secret", ""), b.get("redirect_uri", ""))
                elif acc.platform == "instagram":
                    name = up.save_token(b.get("ig_user_id", ""), b.get("access_token", ""))
                    return self._json({"ok": True, "connected": True, "username": name})
                return self._json({"ok": True})
            if step == "begin":
                if acc.platform == "youtube":
                    return self._yt_begin(acc, up)
                if acc.platform in ("tiktok", "x"):
                    url, ctx = up.begin_auth()
                    s.auth_ctx[acc.id] = ctx
                    return self._json({"url": url})
                raise ApiError(400, "use the credentials step for Instagram")
            if step == "finish":
                if acc.platform not in ("tiktok", "x"):
                    raise ApiError(400, "nothing to finish for this platform")
                ctx = s.auth_ctx.get(acc.id)
                if not ctx:
                    raise ApiError(400, "click “Get login link” first")
                up.finish_auth(b.get("pasted", ""), ctx)
                s.auth_ctx.pop(acc.id, None)
                return self._json({"ok": True, "connected": True})
        except ApiError:
            raise
        except (ValueError, KeyError) as e:
            raise ApiError(400, str(e))
        except Exception as e:                                   # AuthError and friends carry readable messages
            raise ApiError(400, str(e))
        raise ApiError(404, "not found")

    def _yt_begin(self, acc, up):
        s = self.server
        cur = s.yt_auth.get(acc.id)
        if cur and cur["state"] == "running":
            raise ApiError(409, "a sign-in window is already open")
        if not os.path.exists(acc.client_secrets):
            raise ApiError(400, "save the Google client file first")
        st = {"state": "running", "message": "A Google sign-in window should have opened on this computer. Approve access there."}
        s.yt_auth[acc.id] = st

        def run():
            try:
                up.authorize()
                st.update(state="done", message="Signed in.")
            except Exception as e:
                st.update(state="error", message=str(e))
        threading.Thread(target=run, daemon=True).start()
        return self._json(st)

    # ------------------------------------------------------------- video (Range support for seeking)
    def _video(self, path):
        if not os.path.exists(path):
            raise ApiError(404, "file missing")
        size = os.path.getsize(path)
        start, end, status = 0, size - 1, 200
        rng = self.headers.get("Range", "")
        if rng.startswith("bytes="):
            a, _, b = rng[6:].partition("-")
            try:
                if a == "":
                    start = max(size - int(b), 0)
                else:
                    start = int(a)
                    end = int(b) if b else size - 1
            except ValueError:
                raise ApiError(416, "bad range")
            end = min(end, size - 1)
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206
        self.send_response(status)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if status == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        try:
            with open(path, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(262144, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _thumb(self, row):
        path = row["path"]
        if not os.path.exists(path):
            raise ApiError(404, "file missing")
        tdir = os.path.join(self.cfg.work_dir, "thumbs")
        os.makedirs(tdir, exist_ok=True)
        tpath = os.path.join(tdir, "%d.jpg" % row["id"])
        if not (os.path.exists(tpath) and os.path.getsize(tpath) > 0 and os.path.getmtime(tpath) >= os.path.getmtime(path)):
            ff = shutil.which("ffmpeg")
            if not ff:
                raise ApiError(404, "ffmpeg not installed")
            for ss in ("0.5", "0"):
                r = subprocess.run(
                    [ff, "-y", "-v", "error", "-ss", ss, "-i", path, "-frames:v", "1", "-vf", "scale=360:-2", "-q:v", "4", tpath],
                    capture_output=True, timeout=15
                )
                if r.returncode == 0 and os.path.exists(tpath) and os.path.getsize(tpath) > 0:
                    break
            if not (os.path.exists(tpath) and os.path.getsize(tpath) > 0):
                raise ApiError(404, "could not generate thumbnail")
        with open(tpath, "rb") as f:
            data = f.read()
        self._send(200, data, "image/jpeg", {"Cache-Control": "private, max-age=3600"})


def make_server(db: DB, port=0, token=None, session=None, settings_path="settings.json", jobs=None, make_uploader=None):
    srv = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    srv.db = db
    srv.token = token or secrets.token_urlsafe(16)
    srv.settings_path = settings_path
    srv.session = session
    cfg = Config.load(settings_path)
    srv.jobs = jobs or JobManager(os.path.join(cfg.work_dir, "jobs"), db=db)
    srv.make_uploader = make_uploader or (lambda acc, c: get_uploader(acc, c, session=session))
    srv.auth_ctx, srv.yt_auth = {}, {}
    db.release_starting()
    srv.schedule_stop = threading.Event()
    threading.Thread(target=_schedule_loop, args=(db, srv.jobs, srv.schedule_stop), daemon=True).start()
    return srv


def _schedule_loop(db, jobs, stop):
    while not stop.wait(20):
        try:
            fire_due(db, jobs)
        except Exception:
            traceback.print_exc()


def serve(db: DB, port=8765, open_browser=True, page=""):
    srv = make_server(db, port)
    url = "http://127.0.0.1:%d/?t=%s%s" % (srv.server_address[1], srv.token, ("#" + page) if page else "")
    print("Clipper is running. Open: %s" % url)
    print("Keep this window open; press Ctrl+C to stop (running jobs are stopped too).")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.schedule_stop.set()
        srv.jobs.stop_all()
        srv.server_close()
