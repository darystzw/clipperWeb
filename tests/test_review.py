"""Run: python tests/test_review.py   Covers hook trimming, the review queue and the review server."""
import glob, json, os, re, sqlite3, subprocess, sys, tempfile, threading, urllib.error, urllib.request
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from clipper import captions, hooks
from clipper.accounts import Account
from clipper.captions import Word
from clipper.config import Config
from clipper.db import DB
from clipper.pipeline import Pipeline
from clipper.web import make_server, PAGE_PATH
PAGE = open(PAGE_PATH, encoding='utf-8').read()
from clipper.scheduler import make_title

TMP = tempfile.mkdtemp()


def W(text, a, b):
    return Word(a, b, text)


def sent(text, start, step=0.4):
    return [W(t, start + i * step, start + i * step + step - 0.05) for i, t in enumerate(text.split())]


def cfg_for(name):
    c = Config(); d = os.path.join(TMP, name); os.makedirs(d, exist_ok=True)
    c.out_dir, c.db_path, c.work_dir = d + "/clips", d + "/c.db", d + "/work"
    return c


def test_hook_unit():
    cfg = Config()
    words = (sent("So anyway we were talking earlier.", 0.5) + sent("It was kind of a normal day.", 4.0) +
             sent("Wait, you actually never knew this?", 9.0) + sent("The worst part is nobody told me!", 13.0) +
             sent("Insane. Absolutely insane!", 17.0) + sent("Anyway that is the story.", 28.0))
    t = hooks.trim(words, 40.0, 17.0, cfg)
    assert t.changed and abs(t.start - 8.75) < 1e-6, t            # opens on the question, with a small pad
    assert t.hook.startswith("Wait") and t.end - t.start >= cfg.min_clip_len
    assert t.end < 40.0                                            # dead air after the last word trimmed
    # a continuation opener is never chosen over a clean sentence
    assert hooks.hook_score(sent("And then he left.", 0)) < hooks.hook_score(sent("Then he left?", 0)) + 0.01
    assert hooks.hook_score(sent("But it was fine", 0)) < hooks.hook_score(sent("It was fine", 0))
    # no words -> untouched
    t = hooks.trim([], 40.0, 17.0, cfg)
    assert (t.start, t.end, t.hook, t.changed) == (0.0, 40.0, None, False)
    # never trims below the minimum clip length
    short = sent("Wait what is happening here?", 5.0)
    t = hooks.trim(short, 18.0, 8.0, cfg)
    assert t.end - t.start >= cfg.min_clip_len or (t.start, t.end) == (0.0, 18.0)
    # an unfinished last sentence is dropped when the payoff survives
    w2 = sent("Okay here we go.", 1.0) + sent("This is the moment everyone waits for.", 5.0) + sent("And then he said that", 18.0)
    t = hooks.trim(w2, 24.0, 8.0, cfg)
    assert t.end < 24.0 and t.end >= 8.0 + 3.0, t
    # shift_words re-times and drops words outside the trim
    sh = hooks.shift_words(words, 8.75, 30.5)
    assert sh[0].start >= 0 and all(x.end <= 21.75 + 1e-6 for x in sh) and sh[0].text == "Wait,"
    print("ok hook trimming heuristics")


def make_video(path, secs, burst):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=10:duration=%d" % secs,
                    "-f", "lavfi", "-i", "anoisesrc=amplitude=0.02:color=pink:duration=%d:sample_rate=44100,"
                    "volume=volume='if(between(t,%d,%d),20,1)':eval=frame" % ((secs,) + burst),
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", path], check=True, capture_output=True)


def duration(path):
    return float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", path],
                                capture_output=True, text=True).stdout)


def test_pipeline_hook_trim_and_review():
    vid = os.path.join(TMP, "h.mp4"); make_video(vid, 120, (60, 70))
    words = (sent("So anyway we were talking earlier.", 0.5) + sent("It was kind of a normal day.", 4.0) +
             sent("Wait, you actually never knew this?", 9.0) + sent("The worst part is nobody told me!", 13.0) +
             sent("Insane. Absolutely insane!", 17.0))
    orig = captions.transcribe
    captions.transcribe = lambda wav, c: list(words)
    try:
        cfg = cfg_for("hook"); cfg.hook_trim = True
        db = DB(cfg.db_path); Pipeline(cfg, db, "h").run_vod(vid)
        rows = db.list_clips()
        assert len(rows) == 1
        r = rows[0]
        assert r["review"] == "pending" and r["hook"].startswith("Wait")
        d = duration(r["path"])
        assert 15 <= d < 35, d                                   # trimmed from the 40s original range (start moved to the hook)
        assert abs((r["end_s"] - r["start_s"]) - d) < 0.3 and r["start_s"] > 48 + 8
        # --auto-approve skips the queue
        cfg2 = cfg_for("auto"); cfg2.hook_trim = True; cfg2.require_review = False
        db2 = DB(cfg2.db_path); Pipeline(cfg2, db2, "h").run_vod(vid)
        assert db2.list_clips()[0]["review"] == "approved"
    finally:
        captions.transcribe = orig
    # transcription failure: clip is still made, untrimmed, no hook
    def boom(*a): raise RuntimeError("no model")
    captions.transcribe = boom
    try:
        cfg3 = cfg_for("fail"); cfg3.hook_trim = True
        db3 = DB(cfg3.db_path); Pipeline(cfg3, db3, "h").run_vod(vid)
        r = db3.list_clips()[0]
        assert r["hook"] is None and duration(r["path"]) > 35
    finally:
        captions.transcribe = orig
    print("ok pipeline trims to the hook, queues for review, survives transcription failure")


def test_db_migration_and_queue_rules():
    p = os.path.join(TMP, "old.db")
    c = sqlite3.connect(p)
    c.executescript("CREATE TABLE clips (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, path TEXT NOT NULL, "
                    "start_s REAL, end_s REAL, score REAL NOT NULL, title TEXT, created_at REAL NOT NULL);"
                    "INSERT INTO clips(source,path,score,created_at) VALUES('s','a.mp4',1,0);")
    c.commit(); c.close()
    db = DB(p)
    assert db.get_clip(1)["review"] == "approved" and db.get_clip(1)["hook"] is None      # old clips stay postable
    a = db.add_clip("s", "b.mp4", 0, 30, 5.0, hook="Wait, what?", review="pending")
    acc = Account(id="dry-a", platform="dryrun", label="a")
    assert db.next_clip_for(acc)["id"] == 1                       # pending clip 'a' is not eligible even with a higher score
    db.set_review(a, "approved")
    assert db.next_clip_for(acc)["id"] == a
    db.set_review(a, "rejected")
    assert db.next_clip_for(acc)["id"] == 1
    try:
        db.set_review(a, "bogus"); assert False
    except ValueError:
        pass
    assert make_title(acc, db.get_clip(a)) == "Wait, what?"
    yt = Account(id="yt", platform="youtube", label="y")
    assert make_title(yt, db.get_clip(a)) == "Wait, what? #Shorts"
    db.set_review(a, "approved", title="  My edited title ")
    assert make_title(yt, db.get_clip(a)) == "My edited title"
    assert make_title(acc, db.get_clip(1)) == "Highlight #1"
    print("ok migration, only approved clips post, title priority edited > hook > default")


def http(url, method="GET", body=None, headers=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, method=method,
                                 headers=dict({"Content-Type": "application/json"}, **(headers or {})))
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def test_review_server():
    db = DB(os.path.join(TMP, "srv.db"))
    f = os.path.join(TMP, "clip.mp4"); data = os.urandom(1_000_000); open(f, "wb").write(data)
    ids = [db.add_clip("s", f, 0, 30, float(i), hook="Hook %d" % i, review="pending") for i in range(3)]
    srv = make_server(db, 0, token="tok123")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % srv.server_address[1]
    try:
        assert http(base + "/api/clips")[0] == 403 and http(base + "/api/clips?t=nope")[0] == 403 and http(base + "/?t=x")[0] == 403
        assert http(base + "/video/1")[0] == 403
        st, body, h = http(base + "/?t=tok123")
        assert st == 200 and b"tok123" in body and "text/html" in h["Content-Type"]
        st, body, _ = http(base + "/api/clips?review=pending&t=tok123")
        rows = json.loads(body)
        assert st == 200 and [r["id"] for r in rows] == [3, 2, 1]                # best score first
        st, body, _ = http(base + "/api/clips/%d?t=tok123" % ids[0], "POST", {"review": "approved", "title": "Edited"})
        assert st == 200 and db.get_clip(ids[0])["review"] == "approved" and db.get_clip(ids[0])["title"] == "Edited"
        assert http(base + "/api/clips/%d" % ids[1], "POST", {"review": "rejected"}, {"X-Token": "tok123"})[0] == 200   # header token works too
        assert db.get_clip(ids[1])["review"] == "rejected"
        assert http(base + "/api/clips/1?t=tok123", "POST", {"review": "bogus"})[0] == 400
        assert http(base + "/api/clips/1?t=tok123", "POST", {"nope": 1})[0] == 400
        assert http(base + "/api/clips/999?t=tok123", "POST", {"review": "approved"})[0] == 404
        assert http(base + "/api/clips/1", "POST", {"review": "approved"})[0] == 403
        assert len(json.loads(http(base + "/api/clips?review=all&t=tok123")[1])) == 3
        # video with Range support (needed for seeking in <video>)
        st, body, h = http(base + "/video/1?t=tok123", headers={"Range": "bytes=100-199"})
        assert st == 206 and body == data[100:200] and h["Content-Range"] == "bytes 100-199/1000000"
        st, body, h = http(base + "/video/1?t=tok123", headers={"Range": "bytes=-50"})
        assert st == 206 and body == data[-50:]
        st, body, h = http(base + "/video/1?t=tok123", headers={"Range": "bytes=999990-"})
        assert st == 206 and body == data[999990:]
        assert http(base + "/video/1?t=tok123", headers={"Range": "bytes=5000000-"})[0] == 416
        st, body, h = http(base + "/video/1?t=tok123")
        assert st == 200 and body == data and h["Accept-Ranges"] == "bytes"
        assert http(base + "/video/77?t=tok123")[0] == 404 and http(base + "/video/abc?t=tok123")[0] == 404
    finally:
        srv.shutdown(); srv.server_close()
    print("ok review server: token auth, list, approve/reject/edit title, range video, bad input")


def test_page_script_parses():
    import shutil
    node = shutil.which("node")
    js = re.search(r"<script>(.*?)</script>", PAGE, re.S).group(1).replace("__TOKEN__", "t")
    assert not re.search(r"<(script|link|img|iframe)[^>]+(src|href)\s*=", PAGE, re.I)   # no external scripts/styles/images
    assert "@import" not in PAGE and "url(http" not in PAGE
    if not node:
        print("skip page JS syntax check (node not installed)"); return
    p = os.path.join(TMP, "page.js"); open(p, "w", encoding="utf-8").write(js)
    r = subprocess.run([node, "--check", p], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    print("ok review page JavaScript parses")


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
    print("ALL PASSED")
