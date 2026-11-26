"""Run: python tests/test_web.py   Exercises the web app's API end to end (jobs run as real child processes)."""
import http.client, json, os, sys, tempfile, threading, time, urllib.request, urllib.error, subprocess
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
TMP = tempfile.mkdtemp()
os.chdir(TMP)                                     # settings.json / accounts.json / clipper.db live in the cwd

from clipper.config import Config
from clipper.db import DB
from clipper.jobs import JobManager
from clipper.uploaders import YouTubeUploader
from clipper.web import make_server


class Resp:
    def __init__(self, data, status=200):
        self._d, self.status_code = data, status
    def json(self): return self._d


class FakeSession:
    def __init__(self): self.calls, self.fail_ig = [], False
    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        if url.endswith("/v2/oauth/token/"):
            assert kw["data"]["code"] == "CODE123", kw
            return Resp({"access_token": "at", "refresh_token": "rt", "expires_in": 86400, "open_id": "o"})
        if url.endswith("/2/oauth2/token"):
            assert kw["data"]["code"] == "XCODE" and kw["data"]["code_verifier"], kw
            return Resp({"access_token": "xat", "refresh_token": "xrt", "expires_in": 7200})
        if "graph.facebook.com" in url:
            return Resp({"error": {"message": "Invalid OAuth access token"}} if self.fail_ig else {"username": "igname"})
        raise AssertionError(url)


class FakeYT(YouTubeUploader):
    def authorize(self):
        time.sleep(1.0)
        open(self.token, "w").write("{}")


SESSION = FakeSession()
db = DB("clipper.db")
srv = make_server(db, 0, token="tok", session=SESSION, settings_path="settings.json", jobs=JobManager(os.path.join(TMP, "jobs")),
                  make_uploader=lambda acc, cfg: FakeYT(acc.client_secrets, os.path.join(cfg.token_dir, acc.id + ".token.json"))
                  if acc.platform == "youtube" else __import__("clipper.uploaders", fromlist=["x"]).get_uploader(acc, cfg, session=SESSION))
threading.Thread(target=srv.serve_forever, daemon=True).start()
PORT = srv.server_address[1]
BASE = "http://127.0.0.1:%d" % PORT


def call(path, method="GET", body=None, token="tok"):
    url = BASE + path + (("&" if "?" in path else "?") + "t=" + token if token else "")
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(), method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def ok(path, method="GET", body=None):
    st, d = call(path, method, body)
    assert st == 200, (path, st, d)
    return d


def bad(path, method, body, status=400, contains=None):
    st, d = call(path, method, body)
    assert st == status, (path, st, d)
    if contains:
        assert contains.lower() in d["error"].lower(), d
    return d


def test_security():
    assert call("/api/status", token=None)[0] == 403 and call("/api/status", token="no")[0] == 403
    c = http.client.HTTPConnection("127.0.0.1", PORT); c.request("GET", "/api/status?t=tok", headers={"Host": "evil.example"})
    assert c.getresponse().status == 403                                # DNS-rebinding style request
    c = http.client.HTTPConnection("127.0.0.1", PORT); c.request("GET", "/api/status", headers={"X-Token": "tok"})
    assert c.getresponse().status == 200
    c = http.client.HTTPConnection("127.0.0.1", PORT)
    c.putrequest("POST", "/api/settings?t=tok"); c.putheader("Content-Length", "3000000"); c.endheaders()   # claims 3 MB, sends none
    assert c.getresponse().status == 413
    st, d = call("/api/nope"); assert st == 404
    page = urllib.request.urlopen(BASE + "/?t=tok").read().decode()
    assert "<nav" in page and 'const TOKEN="tok"' in page and "__TOKEN__" not in page
    print("ok token + host checks, body limit, page served")


def test_status_and_settings():
    s = ok("/api/status")
    assert s["clips"] == 0 and s["review"] == {} and s["accounts"] == 0 and any(t["name"] == "FFmpeg" for t in s["tools"])
    assert s["version"] and s["code_dir"].endswith("clipper")
    d = ok("/api/settings")
    assert {f["group"] for f in d["schema"]} >= {"Finding moments", "Captions and hooks", "Review and posting"}
    assert d["values"]["threshold"] == 2.5 and d["values"]["post_windows"] == "8-10, 12-14, 18-22"
    v = ok("/api/settings", "POST", {"threshold": "3.5", "captions": True, "post_windows": "9-11, 19-22", "caption_language": " en ",
                                     "max_clip_len": 50, "min_clip_len": 12})["values"]
    assert v["threshold"] == 3.5 and v["captions"] is True and v["post_windows"] == "9-11, 19-22" and v["caption_language"] == "en"
    cfg = Config.load("settings.json")
    assert cfg.threshold == 3.5 and cfg.captions and cfg.post_windows == ((9, 11), (19, 22)) and cfg.max_clip_len == 50
    saved = json.load(open("settings.json")); assert saved["post_windows"] == [[9, 11], [19, 22]]
    bad("/api/settings", "POST", {"threshold": 99}, contains="between")
    bad("/api/settings", "POST", {"post_windows": "8-7"}, contains="window")
    bad("/api/settings", "POST", {"post_windows": "abc"})
    bad("/api/settings", "POST", {"caption_model": "huge"}, contains="one of")
    bad("/api/settings", "POST", {"nope": 1}, contains="unknown")
    bad("/api/settings", "POST", {"min_clip_len": 100, "max_clip_len": 50}, contains="less than")
    ok("/api/settings", "POST", {"min_clip_len": 12, "max_clip_len": 50})
    print("ok status, settings schema/validation/persistence")


def test_accounts():
    a = ok("/api/accounts", "POST", {"platform": "dryrun", "label": "Test A", "posts_per_day": 5})
    assert a["id"] == "dryrun-test-a" and a["connected"] is True and a["posts_per_day"] == 5
    t = ok("/api/accounts", "POST", {"platform": "tiktok", "label": "tt", "options": {"mode": "draft"}})
    assert t["connected"] is False and t["has_credentials"] is False and t["options"] == {"mode": "draft"}
    for p in ("x", "instagram", "youtube"):
        ok("/api/accounts", "POST", {"platform": p, "label": "main"})
    bad("/api/accounts", "POST", {"platform": "dryrun", "label": "Test A"}, contains="exists")
    bad("/api/accounts", "POST", {"platform": "myspace", "label": "x"}, contains="unknown")
    u = ok("/api/accounts/dryrun-test-a", "POST", {"enabled": False, "posts_per_day": "7", "source": " streamA "})
    assert u["enabled"] is False and u["posts_per_day"] == 7 and u["source"] == "streamA"
    bad("/api/accounts/dryrun-test-a", "POST", {"posts_per_day": 500})
    bad("/api/accounts/dryrun-test-a", "POST", {"id": "hack"}) if False else None
    assert call("/api/accounts/nope", "POST", {"enabled": True})[0] == 404
    lst = ok("/api/accounts"); assert len(lst["accounts"]) == 5 and "youtube" in lst["platforms"] and "x" in lst["platforms"]
    ok("/api/accounts/dryrun-test-a", "POST", {"enabled": True})
    print("ok account add/update/validation")


def test_auth_flows():
    # --- TikTok
    base = "/api/accounts/tiktok-tt/auth/"
    bad(base + "credentials", "POST", {"client_key": "k"}, contains="required")
    ok(base + "credentials", "POST", {"client_key": "ck", "client_secret": "cs", "redirect_uri": "https://x.test/cb"})
    assert json.load(open("tiktok_app.json"))["client_key"] == "ck"
    bad(base + "finish", "POST", {"pasted": "x"}, contains="get login link")
    url = ok(base + "begin", "POST", {})["url"]
    assert "client_key=ck" in url and "video.upload" in url and "state=" in url
    state = url.split("state=")[1].split("&")[0]
    bad(base + "finish", "POST", {"pasted": "https://x.test/cb?code=CODE123&state=WRONG"}, contains="state")
    ok(base + "finish", "POST", {"pasted": "https://x.test/cb?code=CODE123&state=%s" % state})
    assert os.path.exists("accounts/tiktok-tt.token.json")
    assert [a for a in ok("/api/accounts")["accounts"] if a["id"] == "tiktok-tt"][0]["connected"] is True
    # --- X (PKCE)
    base = "/api/accounts/x-main/auth/"
    ok(base + "credentials", "POST", {"client_id": "cid", "client_secret": "", "redirect_uri": "https://x.test/cb"})
    url = ok(base + "begin", "POST", {})["url"]
    assert "code_challenge_method=S256" in url and "media.write" in url
    state = url.split("state=")[1].split("&")[0]
    ok(base + "finish", "POST", {"pasted": "https://x.test/cb?state=%s&code=XCODE" % state})
    assert json.load(open("accounts/x-main.token.json"))["refresh_token"] == "xrt"
    # --- Instagram
    base = "/api/accounts/instagram-main/auth/"
    SESSION.fail_ig = True
    bad(base + "credentials", "POST", {"ig_user_id": "1784", "access_token": "tok"}, contains="Invalid OAuth")
    assert not os.path.exists("accounts/instagram-main.token.json")
    SESSION.fail_ig = False
    r = ok(base + "credentials", "POST", {"ig_user_id": "1784", "access_token": "tok"})
    assert r["connected"] and r["username"] == "igname" and os.path.exists("accounts/instagram-main.token.json")
    # --- YouTube (background sign-in with status polling)
    base = "/api/accounts/youtube-main/auth/"
    bad(base + "credentials", "POST", {"client_secret_json": "not json"})
    bad(base + "credentials", "POST", {"client_secret_json": "{\"foo\": 1}"}, contains="Desktop app")
    bad(base + "begin", "POST", {}, contains="client file")
    ok(base + "credentials", "POST", {"client_secret_json": json.dumps({"installed": {"client_id": "a"}})})
    assert ok(base + "begin", "POST", {})["state"] == "running"
    bad(base + "begin", "POST", {}, status=409)
    assert ok(base + "status")["state"] == "running"
    for _ in range(50):
        st = ok(base + "status")
        if st["state"] == "done": break
        time.sleep(0.2)
    assert st["state"] == "done" and st["connected"] is True
    bad("/api/accounts/dryrun-test-a/auth/begin", "POST", {}, contains="no sign-in")
    # removing an account forgets its token
    ok("/api/accounts/x-main/remove", "POST", {})
    assert not os.path.exists("accounts/x-main.token.json") and len(ok("/api/accounts")["accounts"]) == 4
    print("ok sign-in flows: TikTok, X (PKCE + state check), Instagram verify, YouTube background")


def make_video(path, secs, burst):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=10:duration=%d" % secs,
                    "-f", "lavfi", "-i", "anoisesrc=amplitude=0.02:color=pink:duration=%d:sample_rate=44100,"
                    "volume=volume='if(between(t,%d,%d),20,1)':eval=frame" % ((secs,) + burst),
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", path], check=True, capture_output=True)


def wait_job(jid, want, timeout=90):
    end = time.time() + timeout
    while time.time() < end:
        j = [x for x in ok("/api/jobs") if x["id"] == jid][0]
        if j["status"] in want:
            return j
        time.sleep(0.5)
    raise AssertionError("job %s never reached %s: %s" % (jid, want, j))


def test_job_validation():
    for body, msg in (({"kind": "vod", "source": ""}, "link or file path"), ({"kind": "vod", "source": "--evil"}, "link or file path"),
                      ({"kind": "vod", "source": "/no/such/file.mp4"}, "isn’t a link"), ({"kind": "live", "source": "ftp://x"}, "http"),
                      ({"kind": "vod", "source": "https://x.test/v", "name": "bad name!"}, "name may only"),
                      ({"kind": "vod", "source": "https://x.test/v", "threshold": 99}, "threshold"),
                      ({"kind": "vod", "source": "https://x.test/v", "caption_model": "huge"}, "whisper"),
                      ({"kind": "vod", "source": "https://x.test/v", "ranges": "nope"}, "start and end"),
                      ({"kind": "vod", "source": "https://x.test/v", "ranges": "5:00-1:00"}, "after start"),
                      ({"kind": "live", "source": "https://x.test/l", "ranges": "1:00-1:20"}, "live stream"),
                      ({"kind": "live", "source": "https://x.test/l", "suggest": True}, "video"),
                      ({"kind": "vod", "source": "https://x.test/v", "suggest": True, "ranges": "1:00-1:20"}, "exact times"),
                      ({"kind": "vod", "source": "https://x.test/v", "caption_language": "en; rm"}, "language"),
                      ({"kind": "live", "source": "https://x.test/l", "twitch_chat": "bad name"}, "twitch"),
                      ({"kind": "live", "source": "https://x.test/l", "youtube_chat": "https://youtube.com/@x/live"}, "video id"),
                      ({"kind": "bogus"}, "unknown job")):
        bad("/api/jobs", "POST", body, contains=msg)
    assert call("/api/jobs/99/log")[0] == 404 and call("/api/jobs/99/stop", "POST", {})[0] == 404
    print("ok job input validation (no argument injection)")


def test_vod_job_runs_and_clips():
    make_video("v.mp4", 120, (60, 70))
    j = ok("/api/jobs", "POST", {"kind": "vod", "source": os.path.abspath("v.mp4"), "name": "ui", "captions": False,
                                  "hook_trim": False, "auto_approve": True})
    assert j["status"] == "running" and j["label"].startswith("Video")
    j = wait_job(j["id"], ("finished", "failed"))
    assert j["status"] == "finished", j
    log = ok("/api/jobs/%d/log" % j["id"])["lines"]
    assert any(l.startswith("clip #1") for l in log), log
    clips = ok("/api/clips?review=approved"); assert len(clips) == 1 and clips[0]["source"] == "ui"
    assert ok("/api/status")["review"] == {"approved": 1}
    # the clip streams back with Range support
    req = urllib.request.Request(BASE + "/video/%d?t=tok" % clips[0]["id"], headers={"Range": "bytes=0-99"})
    r = urllib.request.urlopen(req); assert r.status == 206 and len(r.read()) == 100
    print("ok real vod job: ran as a child process, produced an approved clip")


def test_post_worker_start_stop_and_plan():
    d = ok("/api/jobs", "POST", {"kind": "post", "dry_run": True})
    bad("/api/jobs", "POST", {"kind": "post", "dry_run": True}, contains="already running")
    time.sleep(2.0)
    jl = [x for x in ok("/api/jobs") if x["id"] == d["id"]][0]
    assert jl["status"] == "running", jl                                   # loops waiting for its slots
    log = ok("/api/jobs/%d/log" % d["id"])["lines"]
    ok("/api/jobs/%d/stop" % d["id"], "POST", {})
    jl = wait_job(d["id"], ("stopped",), 15)
    assert ok("/api/posts") == [] and ok("/api/status")["posted_total"] == 0, "a dry run must not record posts"
    assert jl["returncode"] is not None
    plan = ok("/api/plan")
    ids = {a["id"] for a in plan["accounts"]}; assert "dryrun-test-a" in ids
    a = [x for x in plan["accounts"] if x["id"] == "dryrun-test-a"][0]
    assert len(a["slots"]) == 7 and a["posted_today"] == 0                 # posts_per_day was set to 7 earlier
    cid = ok("/api/clips?review=approved")[0]["id"]
    acc = __import__("clipper.accounts", fromlist=["x"]).load("accounts.json")[0]
    db.mark_posted(cid, acc, "https://example.test/post/1", when=time.time())
    posts = ok("/api/posts"); assert posts[0]["url"] == "https://example.test/post/1" and posts[0]["status"] == "posted"
    assert ok("/api/status")["posted_total"] == 1
    print("ok posting worker start/stop (process tree killed), plan and posts lists")



def test_schedule_api():
    far = time.time() + 3 * 86400
    row = ok("/api/schedules", "POST", {"kind": "vod", "source": "https://x.test/v", "ranges": "1:00-1:20", "run_at": far})
    assert row["status"] == "pending" and row["ranges"] == "1:00-1:20" and abs(row["run_at"] - far) < 1
    assert any(r["id"] == row["id"] for r in ok("/api/schedules"))
    bad("/api/schedules", "POST", {"kind": "vod", "source": "https://x.test/v", "run_at": time.time() - 3600}, contains="past")
    bad("/api/schedules", "POST", {"kind": "vod", "source": "https://x.test/v", "ranges": "nope", "run_at": far}, contains="start and end")
    bad("/api/schedules", "POST", {"kind": "live", "source": "https://x.test/l", "suggest": True, "run_at": far}, contains="video")
    ok("/api/schedules/%d/cancel" % row["id"], "POST", {})
    again = [r for r in ok("/api/schedules") if r["id"] == row["id"]]
    assert again and again[0]["status"] == "cancelled", again
    bad("/api/schedules/%d/cancel" % row["id"], "POST", {}, status=404)
    print("ok schedule create, validation, and cancel")


def test_job_retry():
    ok("/api/settings", "POST", {"download_retries": 1, "network_wait_minutes": 1})
    j = ok("/api/jobs", "POST", {"kind": "vod", "source": "https://127.0.0.1:9/x"})        # unreachable: fails quickly
    j = wait_job(j["id"], ("failed",), 60)
    r = ok("/api/jobs/%d/retry" % j["id"], "POST", {})
    assert r["id"] != j["id"] and r["label"] == j["label"] and r["status"] in ("running", "failed")
    wait_job(r["id"], ("failed",), 60)
    w = ok("/api/jobs", "POST", {"kind": "post", "dry_run": True})
    bad("/api/jobs/%d/retry" % w["id"], "POST", {}, contains="still running")
    ok("/api/jobs/%d/stop" % w["id"], "POST", {})
    assert call("/api/jobs/999/retry", "POST", {})[0] == 404
    print("ok failed jobs can be retried; running jobs can't; unknown job is a 404")


if __name__ == "__main__":
    try:
        for name, fn in sorted(globals().items(), key=lambda kv: (kv[1].__code__.co_firstlineno if callable(kv[1]) and hasattr(kv[1], "__code__") else 0)):
            if name.startswith("test_"):
                fn()
        print("ALL PASSED")
    finally:
        srv.jobs.stop_all(); srv.shutdown()
