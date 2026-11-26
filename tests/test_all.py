"""Run: python tests/test_all.py   (needs ffmpeg + numpy)"""
import glob, os, subprocess, sys, tempfile
from datetime import date, datetime, timedelta
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import numpy as np
from clipper import accounts as accts, captions, chat
from clipper.config import Config
from clipper.cutter import Segment, cut
from clipper.db import DB
from clipper.pipeline import Pipeline
from clipper.scheduler import plan_day, run_posting
from clipper.uploaders import DryRunUploader

TMP = tempfile.mkdtemp()


def sh(*a):
    subprocess.run(a, check=True, capture_output=True)


def make_video(path, secs, burst=None):
    vol = "volume=volume='if(between(t,%d,%d),20,1)':eval=frame" % burst if burst else "anull"
    sh("ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=10:duration=%d" % secs,
       "-f", "lavfi", "-i", "anoisesrc=amplitude=0.02:color=pink:duration=%d:sample_rate=44100,%s" % (secs, vol),
       "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", path)


def cfg_for(name):
    c = Config()
    d = os.path.join(TMP, name)
    os.makedirs(d, exist_ok=True)
    c.out_dir, c.db_path, c.work_dir = d + "/clips", d + "/c.db", d + "/work"
    return c


def split_live(video, d):
    os.makedirs(d, exist_ok=True)
    sh("ffmpeg", "-v", "error", "-i", video, "-c:v", "libx264", "-preset", "ultrafast", "-g", "20", "-c:a", "aac",
       "-f", "segment", "-segment_time", "10", "-reset_timestamps", "1", "-segment_format", "mpegts", d + "/seg_%06d.ts")
    return sorted(glob.glob(d + "/seg_*.ts"))


def frame_rgb(path, t):
    out = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", path, "-frames:v", "1", "-f", "rawvideo",
                          "-pix_fmt", "rgb24", "-"], capture_output=True).stdout
    return np.frombuffer(out, dtype=np.uint8).reshape(1920, 1080, 3).astype(int)


def test_youtube_id():
    for s in ("dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=5", "https://youtu.be/dQw4w9WgXcQ",
              "https://www.youtube.com/live/dQw4w9WgXcQ?feature=share"):
        assert chat.parse_youtube_id(s) == "dQw4w9WgXcQ", s
    try:
        chat.parse_youtube_id("https://youtube.com/@somechannel/live"); assert False
    except ValueError:
        pass
    c = chat.CombinedChat([chat.TwitchChatCounter("x"), chat.TwitchChatCounter("y")])
    c.counters[0].add(10); c.counters[0].add(11); c.counters[1].add(10.5)
    assert c.count_between(9, 12) == 3 and c.count_between(10.6, 12) == 1
    print("ok youtube id + combined chat")


WORDS = [captions.Word(0.2, 0.6, "this"), captions.Word(0.6, 1.0, "is"), captions.Word(1.0, 1.5, "insane."),
         captions.Word(2.0, 2.4, "{no}"), captions.Word(2.4, 3.0, "way")]


def test_ass_and_burn():
    cfg = Config()
    ass = captions.build_ass(WORDS, cfg)
    assert ass.count("Dialogue:") == 5 and "THIS" in ass and "{\\c&H0000FFFF&}INSANE.{" in ass and "NO" in ass
    assert "{no}" not in ass.lower().replace("{\\c", "")  # braces stripped
    assert captions._ts(3725.456) == "1:02:05.46"
    assert [len(c) for c in captions.group_words(WORDS, 3)] == [3, 2]
    vid = os.path.join(TMP, "v.mp4"); make_video(vid, 8)
    apath = os.path.join(TMP, "c.ass"); open(apath, "w").write(ass)
    seg = [Segment(vid, 0, 8)]
    plain, capt = os.path.join(TMP, "p.mp4"), os.path.join(TMP, "k.mp4")
    cut(seg, 0, 5, plain); cut(seg, 0, 5, capt, ass_path=apath)
    a, b = frame_rgb(plain, 1.2), frame_rgb(capt, 1.2)
    band = (slice(1920 - 560, 1920 - 300), slice(None))
    assert np.abs(a[band] - b[band]).mean() > 1.0, "captions not visible in lower third"
    assert np.abs(a[:600] - b[:600]).mean() < 0.5, "captions leaked outside lower third"
    print("ok ass build + burn-in renders in lower third")


def test_transcribe_stub():
    seg = lambda ws: SimpleNamespace(words=[SimpleNamespace(start=s, end=e, word=w) for s, e, w in ws])
    class Fake:
        def transcribe(self, audio, **k):
            import numpy as np
            assert isinstance(audio, np.ndarray) and audio.dtype == np.float32 and len(audio) == 16000   # array, not a path
            assert k["word_timestamps"] and k["vad_filter"] and k["beam_size"] == 5
            assert k["condition_on_previous_text"] is False
            return [seg([(0, .5, " hello"), (.5, 1, " ")]), seg([(1, 1.4, " world")])], None
    captions._model = Fake()
    wav = os.path.join(TMP, "one_second.wav")
    sh("ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=duration=1:frequency=440", "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", wav)
    w = captions.transcribe(wav, Config())
    assert [x.text for x in w] == ["hello", "world"]
    dropped = captions._clean_words([
        captions.Word(0, 0.2, "the", 0.9), captions.Word(0.2, 0.4, "the", 0.9),
        captions.Word(0.4, 0.6, "um", 0.05), captions.Word(0.6, 0.9, "go", 0.8)])
    assert [x.text for x in dropped] == ["the", "go"]
    captions._model = None
    print("ok transcribe() wrapper")


def test_pipeline_captions_e2e():
    vid = os.path.join(TMP, "b.mp4"); make_video(vid, 120, burst=(60, 70))
    cfg = cfg_for("cap"); cfg.captions = True
    orig = captions.transcribe
    captions.transcribe = lambda wav, c: list(WORDS)      # stand-in for Whisper (no model download here)
    try:
        Pipeline(cfg, DB(cfg.db_path), "b").run_vod(vid)
    finally:
        captions.transcribe = orig
    clips = glob.glob(cfg.out_dir + "/*.mp4")
    assert len(clips) == 1, clips
    s = int(os.path.basename(clips[0]).split("_")[1])
    f = frame_rgb(clips[0], 1.2)
    # same clip without captions for comparison
    cfg2 = cfg_for("nocap")
    Pipeline(cfg2, DB(cfg2.db_path), "b").run_vod(vid)
    g = frame_rgb(glob.glob(cfg2.out_dir + "/*.mp4")[0], 1.2)
    assert np.abs(f[1360:1620] - g[1360:1620]).mean() > 1.0
    print("ok pipeline captions end-to-end (clip starts at %ds)" % s)


def test_pipeline_survives_caption_failure():
    vid = os.path.join(TMP, "b.mp4")
    cfg = cfg_for("capfail"); cfg.captions = True
    orig = captions.transcribe
    def boom(*a): raise RuntimeError("model missing")
    captions.transcribe = boom
    try:
        Pipeline(cfg, DB(cfg.db_path), "b").run_vod(vid)
    finally:
        captions.transcribe = orig
    assert len(glob.glob(cfg.out_dir + "/*.mp4")) == 1
    print("ok clip still produced when captions fail")


def test_chat_signal_live():
    vid = os.path.join(TMP, "q.mp4"); make_video(vid, 200)          # no audio burst at all
    segs = split_live(vid, os.path.join(TMP, "liveq"))
    counts = [3, 5, 4, 6, 3, 4, 5, 3, 4, 5, 6, 4, 90, 40, 4, 5, 3, 4, 5, 4]
    it = iter(counts)
    fake = SimpleNamespace(count_between=lambda a, b: next(it, 4))
    cfg = cfg_for("chat")
    Pipeline(cfg, DB(cfg.db_path), "q").run_live(iter(segs), fake)
    clips = sorted(glob.glob(cfg.out_dir + "/*.mp4"))
    assert len(clips) == 1, clips
    a, b = [int(x) for x in os.path.basename(clips[0])[:-4].split("_")[1:]]
    assert a <= 120 <= b, (a, b)                                     # spike was at t=120-130
    cfg = cfg_for("nochat")
    Pipeline(cfg, DB(cfg.db_path), "q").run_live(iter(segs), None)
    assert not glob.glob(cfg.out_dir + "/*.mp4")                     # without chat, nothing to clip
    print("ok chat spike with quiet audio clipped at %d-%ds; no chat -> no clip" % (a, b))


def test_accounts_and_posting():
    p = os.path.join(TMP, "accounts.json")
    a1 = accts.add(p, "youtube", "main", posts_per_day=6)
    a2 = accts.add(p, "youtube", "second", posts_per_day=4, source="streamA")
    a3 = accts.add(p, "dryrun", "other-platform", posts_per_day=8)
    for bad in (("myspace", "x"), ("youtube", "main")):
        try:
            accts.add(p, *bad); assert False, bad
        except ValueError:
            pass
    assert [a.id for a in accts.load(p)] == ["youtube-main", "youtube-second", "dryrun-other-platform"]
    accts.set_enabled(p, "dryrun-other-platform", False)
    assert not accts.load(p)[2].enabled
    accts.set_enabled(p, "dryrun-other-platform", True)

    cfg = cfg_for("post"); db = DB(cfg.db_path)
    for i in range(10):
        db.add_clip("streamA" if i % 2 else "streamB", "c%d.mp4" % i, 0, 30, score=float(i))
    accs = accts.load(p)
    ups = {a.id: DryRunUploader() for a in accs}
    d = date(2026, 11, 25); clock = [datetime(2026, 11, 25)]
    def sleep(_):
        clock[0] += timedelta(seconds=30)
        if clock[0].date() != d: raise SystemExit
    try:
        run_posting(cfg, db, accs, ups, now_fn=lambda: clock[0], sleep_fn=sleep)
    except SystemExit:
        pass
    st = db.stats()["posts"]
    # youtube-main and youtube-second must never share a clip; second only takes streamA
    import sqlite3
    rows = sqlite3.connect(cfg.db_path).execute("select clip_id, account_id from posts where status='posted'").fetchall()
    yt = [r for r in rows if r[1].startswith("youtube")]
    assert len({r[0] for r in yt}) == len(yt), "same clip posted to two YouTube accounts"
    src = dict(sqlite3.connect(cfg.db_path).execute("select id, source from clips"))
    assert all(src[r[0]] == "streamA" for r in yt if r[1] == "youtube-second")
    assert any(r[1] == "dryrun-other-platform" for r in rows)       # cross-platform reuse allowed
    assert plan_day(cfg, d, "youtube-main", 6) != plan_day(cfg, d, "youtube-second", 6)
    print("ok accounts + posting:", st)


def test_job_summary_says_what_happened():
    import contextlib, io
    quiet = os.path.join(TMP, "quiet.mp4"); make_video(quiet, 120)                  # steady audio, nothing stands out
    cfg = cfg_for("quiet"); buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        Pipeline(cfg, DB(cfg.db_path), "q").run_vod(quiet)
    out = buf.getvalue()
    assert "Analysing 2 min" in out and "found no moments above the threshold (2.5)" in out and "Try a lower threshold" in out, out
    tiny = os.path.join(TMP, "tiny.mp4"); make_video(tiny, 30)
    buf = io.StringIO(); cfg = cfg_for("tiny")
    with contextlib.redirect_stdout(buf):
        Pipeline(cfg, DB(cfg.db_path), "t").run_vod(tiny)
    assert "only 30 seconds of audio were analysed" in buf.getvalue(), buf.getvalue()
    burst = os.path.join(TMP, "burst_sum.mp4"); make_video(burst, 120, burst=(60, 70))
    buf = io.StringIO(); cfg = cfg_for("burstsum")
    with contextlib.redirect_stdout(buf):
        Pipeline(cfg, DB(cfg.db_path), "b").run_vod(burst)
    assert "made 1 clip(s)" in buf.getvalue(), buf.getvalue()
    print("ok every job ends with a summary (clips made, or why none and what threshold to try)")


def test_dry_run_changes_nothing():
    p = os.path.join(TMP, "acc3.json")
    acc = accts.add(p, "dryrun", "dr", posts_per_day=3)
    cfg = cfg_for("dry"); db = DB(cfg.db_path)
    for i in range(6):
        db.add_clip("s", "c%d.mp4" % i, 0, 30, score=float(i))
    clock = [datetime(2026, 11, 25, 7)]
    def sleep(_):
        clock[0] += timedelta(seconds=30)
        if clock[0].hour >= 23: raise SystemExit
    try:
        run_posting(cfg, db, [acc], {acc.id: DryRunUploader()}, now_fn=lambda: clock[0], sleep_fn=sleep, dry_run=True)
    except SystemExit:
        pass
    assert db.stats()["posts"] == {}, "dry run wrote to the database"
    print("ok dry run prints what it would post but leaves the database untouched")


def test_failure_backoff():
    p = os.path.join(TMP, "acc2.json")
    acc = accts.add(p, "dryrun", "bad", posts_per_day=8)
    cfg = cfg_for("fail"); db = DB(cfg.db_path)
    for i in range(20):
        db.add_clip("s", "c%d.mp4" % i, 0, 30, score=float(i))
    class Bad:
        platform = "dryrun"; calls = 0
        def upload(self, *a): Bad.calls += 1; raise RuntimeError("auth expired")
    d = date(2026, 11, 25); clock = [datetime(2026, 11, 25, 7)]
    def sleep(_):
        clock[0] += timedelta(seconds=30)
        if clock[0].hour >= 23: raise SystemExit
    try:
        run_posting(cfg, db, [acc], {acc.id: Bad()}, now_fn=lambda: clock[0], sleep_fn=sleep)
    except SystemExit:
        pass
    assert Bad.calls == 3, Bad.calls          # 3 strikes then the account pauses for the day
    failed = sum(v for k, v in db.stats()["posts"].items() if k.endswith("failed"))
    assert failed <= 1, failed                # the queue is not burned through
    print("ok failing credentials back off (%d calls, %d clips failed of 20)" % (Bad.calls, failed))


def test_ranges_and_manual_cuts():
    from clipper.jobs import build_args
    from clipper.ranges import parse_ranges
    assert parse_ranges("") == []
    assert parse_ranges("1:30-2:00, 90 to 110") == [(90.0, 120.0), (90.0, 110.0)]
    assert parse_ranges("1:02:05-1:02:20") == [(3725.0, 3740.0)]
    for bad in ("nope", "2:00-1:00", "1:00-1:00.2", "0-700"):
        try:
            parse_ranges(bad); assert False, bad
        except ValueError:
            pass
    args, _ = build_args("vod", {"source": "https://x.test/v", "ranges": "1:00-1:20"})
    assert args[args.index("--ranges") + 1] == "1:00-1:20"
    try:
        build_args("live", {"source": "https://x.test/l", "ranges": "1:00-1:20"}); assert False
    except ValueError as e:
        assert "live" in str(e).lower()

    vid = os.path.join(TMP, "ranges.mp4"); make_video(vid, 40)
    cfg = cfg_for("ranges"); cfg.hook_trim = True; cfg.captions = False
    orig = captions.transcribe
    captions.transcribe = lambda wav, c: list(WORDS)
    try:
        Pipeline(cfg, DB(cfg.db_path), "hand").run_ranges(vid, [(5, 12), (20, 28), (39.9, 40.9)])
    finally:
        captions.transcribe = orig
    rows = DB(cfg.db_path).list_clips()
    spans = sorted((round(r["start_s"], 1), round(r["end_s"], 1), r["score"]) for r in rows)
    assert spans == [(5.0, 12.0, 100.0), (20.0, 28.0, 100.0)], spans
    assert all(r["hook"] is None for r in rows)
    print("ok exact ranges override auto-detection and are not hook-trimmed")


def test_suggest_and_schedule():
    import io
    import contextlib
    from clipper.agenda import fire_due, parse_when
    from clipper.ranges import format_clock, format_range, suggestions_from_log
    assert format_clock(90) == "1:30" and format_clock(3725) == "1:02:05"
    assert format_range(12.2, 48.4) == "0:12-0:48"
    lines = ["SUGGEST 1:12-1:48 score=3.2", "noise", "SUGGEST 5:10-5:40 score=4.0"]
    got = suggestions_from_log(lines)
    assert [g["text"] for g in got] == ["1:12-1:48", "5:10-5:40"] and got[0]["score"] == 3.2
    now = 1_700_000_000
    assert parse_when(now + 60, now=now) == now + 60
    assert abs(parse_when("2026-11-27T09:00", now=0) - datetime(2026, 11, 27, 9, 0).timestamp()) < 1
    for bad in (None, "", "tomorrow", now - 1000):
        try:
            parse_when(bad, now=now); assert False, bad
        except ValueError:
            pass

    vid = os.path.join(TMP, "suggest.mp4"); make_video(vid, 50, burst=(25, 35))
    cfg = cfg_for("suggest")
    cfg.warmup_windows = 1
    cfg.threshold = 1.0
    cfg.min_clip_len = 10
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        Pipeline(cfg, DB(cfg.db_path), "sug").run_suggest(vid)
    text = buf.getvalue()
    sugg = suggestions_from_log(text.splitlines())
    assert sugg and "nothing is cut yet" in text.lower(), text
    assert DB(cfg.db_path).list_clips() == []
    from clipper.ranges import parse_ranges
    assert parse_ranges("\n".join(s["text"] for s in sugg))

    db = DB(os.path.join(TMP, "sched.db"))

    class Rec:
        def __init__(self):
            self.calls = []
        def start(self, kind, opts):
            self.calls.append((kind, opts))
            return {"id": 7}

    rec = Rec()
    sid = db.add_schedule("vod", now - 5, {"source": "https://x.test/v", "ranges": "1:00-1:30"})
    assert fire_due(db, rec, now=now)[0]["id"] == 7
    assert db.get_schedule(sid)["status"] == "started" and db.get_schedule(sid)["job_id"] == 7
    fire_due(db, rec, now=now)
    assert len(rec.calls) == 1

    class Boom:
        def start(self, *a):
            raise ValueError("nope")
    sid2 = db.add_schedule("vod", now - 1, {"source": "https://x.test/v"})
    assert fire_due(db, Boom(), now=now) == []
    assert db.get_schedule(sid2)["status"] == "failed" and "nope" in db.get_schedule(sid2)["error"]

    sid3 = db.add_schedule("live", now + 99999, {"source": "https://x.test/live"})
    assert db.cancel_schedule(sid3) and not db.cancel_schedule(sid3)
    fire_due(db, rec, now=now + 100000)
    assert len(rec.calls) == 1 and db.get_schedule(sid3)["status"] == "cancelled"
    print("ok suggestions, schedule claim, and a failed start")


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
    print("ALL PASSED")
