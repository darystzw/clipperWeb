"""Run: python tests/test_new_features.py"""
import os
import sys
import tempfile
import time
from datetime import datetime
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from clipper import accounts as accts
from clipper import captions, ingest
from clipper.config import Config
from clipper.db import DB
from clipper.ranges import suggestions_from_log
from clipper.scheduler import run_posting
from clipper.scorer import StreamScorer, Window

TMP = tempfile.mkdtemp()


def test_scorer_reasons():
    cfg = Config()
    cfg.warmup_windows = 3
    cfg.threshold = 2.0
    cfg.min_clip_len = 5.0
    sc = StreamScorer(cfg)
    for i in range(4):
        sc.feed(Window(i * 10.0, 10.0, -30.0, chat=5))
    # Loud moment only
    sc.feed(Window(40.0, 10.0, -5.0, chat=5))
    out = []
    for i in range(5, 8):
        out.extend(sc.feed(Window(i * 10.0, 10.0, -30.0, chat=5)))
    assert len(out) == 1 and out[0].reason == "loud moment", out

    # Chat spike only
    sc.feed(Window(80.0, 10.0, -30.0, chat=500))
    out2 = []
    for i in range(9, 12):
        out2.extend(sc.feed(Window(i * 10.0, 10.0, -30.0, chat=5)))
    assert len(out2) == 1 and out2[0].reason == "chat spike", out2

    # Both
    sc.feed(Window(120.0, 10.0, -5.0, chat=500))
    out3 = sc.flush()
    assert len(out3) == 1 and out3[0].reason == "loud moment + chat spike", out3
    print("ok scorer reasons")


def test_suggestions_from_log_with_reason():
    lines = [
        "SUGGEST 1:12-1:48 score=3.2 reason=loud moment + chat spike",
        "SUGGEST 5:10-5:40 score=2.6",
    ]
    res = suggestions_from_log(lines)
    assert len(res) == 2
    assert res[0]["reason"] == "loud moment + chat spike"
    assert res[1]["reason"] == ""
    print("ok suggestions_from_log parses reason")


def test_cuda_fallback_and_prompt():
    calls = []

    class FakeWhisper:
        def __init__(self, model, device, compute_type):
            calls.append((model, device, compute_type))
            if device == "cuda":
                raise RuntimeError("cublas64_12.dll not found")

    import faster_whisper
    orig_cls = getattr(faster_whisper, "WhisperModel", None)
    orig_model, orig_key = captions._model, captions._model_key
    try:
        faster_whisper.WhisperModel = FakeWhisper
        captions._model, captions._model_key = None, None
        cfg = Config()
        cfg.caption_device = "cuda"
        cfg.caption_model = "small"
        m = captions._get_model(cfg)
        assert isinstance(m, FakeWhisper)
        assert calls == [("small", "cuda", "float16"), ("small", "cpu", "int8")], calls
    finally:
        if orig_cls is not None:
            faster_whisper.WhisperModel = orig_cls
        captions._model, captions._model_key = orig_model, orig_key
    print("ok cuda fallback to cpu/int8")


def test_pinned_posts_and_activity_log():
    db_path = os.path.join(TMP, "pinned.db")
    db = DB(db_path)
    acc_path = os.path.join(TMP, "acc.json")
    acc = accts.add(acc_path, "dryrun", "main", posts_per_day=1)

    c1 = db.add_clip("s", "c1.mp4", 0, 20, score=9.0, review="approved", created_by="alice")
    c2 = db.add_clip("s", "c2.mp4", 20, 40, score=2.0, review="approved", created_by="bob")
    assert db.get_clip(c1)["created_by"] == "alice"

    db.set_review(c2, "approved", reviewed_by="carol")
    assert db.get_clip(c2)["reviewed_by"] == "carol"

    now_ts = time.time()
    sp1 = db.add_scheduled_post(c2, acc.id, now_ts - 10, created_by="alice")
    sp2 = db.add_scheduled_post(c1, acc.id, now_ts + 3600, created_by="alice")
    assert db.cancel_scheduled_post(sp2) is True
    assert db.get_scheduled_post(sp2)["status"] == "cancelled"

    posted = []

    class FakeUp:
        def upload(self, path, title, desc):
            posted.append(path)
            return "dryrun://" + path

    # Dry run does not modify scheduled_posts
    run_posting(Config(), db, [acc], {acc.id: FakeUp()}, once=True, dry_run=True)
    assert db.get_scheduled_post(sp1)["status"] == "pending"

    # Real run posts pinned clip c2 even though c1 has higher score
    run_posting(Config(), db, [acc], {acc.id: FakeUp()}, once=True, dry_run=False)
    assert posted == ["c2.mp4"], posted
    assert db.get_scheduled_post(sp1)["status"] == "posted"

    db.log_activity("alice", "pin_post", "clip #2")
    act = db.list_activity(10)
    assert len(act) == 1 and act[0]["user"] == "alice"
    print("ok pinned posts + activity log + user attribution")


def test_audio_only_download_flag():
    seen = []

    def fake_runner(cmd, log):
        seen.append(cmd)
        p = os.path.join(TMP, "vid.audio.m4a")
        open(p, "wb").write(b"audio")
        return 0, [p]

    out = ingest.download_vod("https://example.com/v", TMP, runner=fake_runner, audio_only=True)
    assert out.endswith("vid.audio.m4a")
    assert "-f" in seen[0] and "ba/b" in seen[0]
    assert "--merge-output-format" not in seen[0]
    print("ok audio_only download_vod")


def test_presets_recurring_bulk_purge_and_job_history():
    from clipper import agenda
    db_path = os.path.join(TMP, "workflow.db")
    db = DB(db_path)

    # Presets
    db.save_preset("StreamerA", {"kind": "live", "source": "https://twitch.tv/a", "threshold": 2.2}, created_by="alice")
    assert len(db.list_presets()) == 1
    pid = db.list_presets()[0]["id"]
    assert db.delete_preset(pid) is True and len(db.list_presets()) == 0

    # Bulk review & purge rejected
    f_rej = os.path.join(TMP, "rej.mp4")
    open(f_rej, "wb").write(b"123")
    c1 = db.add_clip("s", f_rej, 0, 10, 1.0, review="pending")
    c2 = db.add_clip("s", "keep.mp4", 10, 20, 5.0, review="pending")
    assert db.bulk_review([c1], "rejected", reviewed_by="bob") == 1
    assert db.bulk_review([c2], "approved", reviewed_by="bob") == 1
    purged = db.purge_rejected()
    assert purged["deleted"] == 1 and purged["files_removed"] == 1
    assert not os.path.exists(f_rej) and db.get_clip(c2) is not None

    # Recurring schedule
    now = time.time()
    db.add_schedule("vod", now - 5, {"source": "a.mp4"}, repeat="daily")

    class FakeJobs:
        def start(self, kind, opts):
            return {"id": 99}

    started = agenda.fire_due(db, FakeJobs(), now=now)
    assert len(started) == 1
    pending = [r for r in db.list_schedules() if r["status"] == "pending"]
    assert len(pending) == 1 and pending[0]["repeat"] == "daily" and pending[0]["run_at"] > now

    # Persistent job rows
    jid = db.add_job_row("vod", "Video a.mp4", {"source": "a.mp4"}, "job.log", now, created_by="alice")
    db.mark_running_jobs_stopped()
    assert db.get_job_row(jid)["status"] == "stopped"
    print("ok presets, recurring schedules, bulk review, purge rejected, persistent jobs")


def test_thumb_endpoint_and_clip_metadata():
    import json, subprocess, threading, urllib.request, urllib.error
    from clipper.web import make_server
    from clipper.config import Config

    d = os.path.join(TMP, "thumb_srv")
    os.makedirs(d, exist_ok=True)
    settings_path = os.path.join(d, "settings.json")
    cfg = Config()
    cfg.work_dir = os.path.join(d, "work")
    with open(settings_path, "w", encoding="utf-8") as f:
        json.dump({"work_dir": cfg.work_dir}, f)
    db = DB(os.path.join(d, "c.db"))
    vid = os.path.join(d, "clip.mp4")
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x568:rate=10:duration=2",
         "-c:v", "libx264", "-preset", "ultrafast", vid],
        check=True, capture_output=True,
    )
    cid = db.add_clip("src", vid, 0.0, 2.0, 9.5, hook="Test hook", review="pending")
    db.set_review(cid, "approved", reviewed_by="alice")
    srv = make_server(db, 0, token="tok_thumb", settings_path=settings_path)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % srv.server_address[1]
    try:
        with urllib.request.urlopen(base + "/api/clips?review=all&t=tok_thumb", timeout=10) as r:
            rows = json.loads(r.read())
        assert len(rows) == 1
        assert rows[0]["reviewed_by"] == "alice"
        assert isinstance(rows[0]["created_at"], float)

        with urllib.request.urlopen(base + "/thumb/%d?t=tok_thumb" % cid, timeout=15) as r:
            assert r.status == 200
            assert r.headers["Content-Type"] == "image/jpeg"
            jpg = r.read()
            assert jpg[:2] == b"\xff\xd8"  # valid JPEG SOI marker

        # Cached file exists and serves on second request
        assert os.path.exists(os.path.join(cfg.work_dir, "thumbs", "%d.jpg" % cid))
        with urllib.request.urlopen(base + "/thumb/%d?t=tok_thumb" % cid, timeout=10) as r:
            assert r.status == 200 and r.read() == jpg

        # 404 on missing clip
        try:
            urllib.request.urlopen(base + "/thumb/9999?t=tok_thumb", timeout=5)
            assert False
        except urllib.error.HTTPError as e:
            assert e.code == 404
    finally:
        srv.shutdown()
        srv.server_close()
    print("ok thumb endpoint and clip metadata")


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
    print("ALL PASSED")
