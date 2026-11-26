"""Run: python tests/test_resilience.py   Network-failure handling: downloads, live reconnect, uploads."""
import os, socket, sys, tempfile
from datetime import datetime, timedelta
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import requests
from clipper import accounts as accts, ingest
from clipper.config import Config
from clipper.db import DB
from clipper.scheduler import run_posting
from clipper.uploaders import AuthError, DryRunUploader, is_network_error

TMP = tempfile.mkdtemp()
NET_ERR = ["WARNING: [youtube] HTTPSConnectionPool(host='www.youtube.com', port=443): Read timed out. Retrying (3/3)...",
           "ERROR: [youtube] abc: Unable to download API page: ('Connection aborted.', ConnectionResetError(10054, 'An existing connection was forcibly closed by the remote host'))"]


def fake_runner(results):
    """results: list of (rc, lines). Records calls."""
    calls = []
    def run(cmd, log):
        calls.append(cmd)
        rc, lines = results[min(len(calls) - 1, len(results) - 1)]
        for l in lines:
            log(l)
        return rc, lines
    run.calls = calls
    return run


def test_classification():
    for out in ("\n".join(NET_ERR), "Read timed out", "getaddrinfo failed", "HTTP Error 503: Service Unavailable"):
        assert ingest.is_network_failure(out), out
    for out in ("ERROR: Video unavailable", "ERROR: [youtube] x: Sign in to confirm you’re not a bot", "This video is private",
                "ERROR: Unsupported URL: https://x.test", "something else entirely"):
        assert not ingest.is_network_failure(out), out
    assert not ingest.is_network_failure("Video unavailable. Connection reset")        # a permanent verdict wins
    print("ok network vs permanent failure classification")


def test_download_retries_and_resumes():
    f = os.path.join(TMP, "abc.mp4"); open(f, "wb").write(b"x")
    sleeps, logs = [], []
    run = fake_runner([(1, NET_ERR), (1, NET_ERR), (0, ["[download] 100% of 5MiB", f])])
    got = ingest.download_vod("https://www.youtube.com/watch?v=abc", TMP, retries=5, wait_minutes=5, log=logs.append, runner=run,
                              sleep=sleeps.append, check_online=lambda h: True)
    assert got == f and len(run.calls) == 3 and sleeps == [15, 30], (got, len(run.calls), sleeps)
    assert any("will resume" in l for l in logs) and any("Connection is back" in l for l in logs)
    assert "--continue" in run.calls[0] and "--socket-timeout" in run.calls[0]               # partial files are resumed
    # offline for a while, then back: waits in 15s steps, retries after
    state, sleeps = {"n": 0}, []
    def check(h):
        state["n"] += 1
        return state["n"] > 3
    run = fake_runner([(1, NET_ERR), (0, [f])])
    ingest.download_vod("https://www.youtube.com/watch?v=abc", TMP, retries=3, wait_minutes=10, log=logs.append, runner=run,
                        sleep=sleeps.append, check_online=check)
    assert len(run.calls) == 2 and sleeps[:3] == [15, 15, 15] and any("No internet connection" in l for l in logs)
    print("ok download retries after network errors, waits for the internet, resumes")


def test_download_gives_up_correctly():
    f = os.path.join(TMP, "abc.mp4")
    run = fake_runner([(1, ["ERROR: [youtube] abc: Video unavailable"])])
    try:
        ingest.download_vod("https://www.youtube.com/watch?v=abc", TMP, retries=5, log=lambda m: None, runner=run, sleep=lambda s: None,
                            check_online=lambda h: True); assert False
    except SystemExit as e:
        assert "not a network problem" in str(e) and len(run.calls) == 1                   # no pointless retries
    sleeps = []
    run = fake_runner([(1, NET_ERR)])
    try:
        ingest.download_vod("https://www.youtube.com/watch?v=abc", TMP, retries=3, log=lambda m: None, runner=run, sleep=sleeps.append,
                            check_online=lambda h: True); assert False
    except SystemExit as e:
        assert "kept failing after 3 attempts" in str(e) and "Retry" in str(e) and len(run.calls) == 3 and len(sleeps) == 2
    run = fake_runner([(1, NET_ERR)])
    try:
        ingest.download_vod("https://www.youtube.com/watch?v=abc", TMP, retries=3, wait_minutes=0, log=lambda m: None, runner=run,
                            sleep=lambda s: None, check_online=lambda h: False); assert False
    except SystemExit as e:
        assert "did not come back" in str(e) and len(run.calls) == 1
    run = fake_runner([(0, ["no file path here"])])
    try:
        ingest.download_vod("https://x.test/v", TMP, retries=2, log=lambda m: None, runner=run); assert False
    except SystemExit as e:
        assert "couldn't find the downloaded file" in str(e)
    print("ok download: permanent errors stop at once; exhausted retries and no-internet give clear messages")


def test_ytdlp_progress_is_throttled():
    f = os.path.join(TMP, "p.mp4"); open(f, "wb").write(b"x")
    script = ("for i in range(1, 101): print('[download]  %d.0%% of 10MiB at 1MiB/s ETA 00:01' % i)\n"
              "print('WARNING: something')\n") + "print(%r)" % f
    logs = []
    rc, lines = ingest._run_ytdlp([sys.executable, "-c", script], logs.append)
    prog = [l for l in logs if l.startswith("[download]")]
    assert rc == 0 and len(lines) == 102 and 8 <= len(prog) <= 12, len(prog)               # ~every 10%, not 100 lines
    assert "WARNING: something" in logs and f not in logs                                   # messages shown, path line kept out of the log
    print("ok yt-dlp progress shows in the job log at 10% steps")


class FakeProc:
    def __init__(self): self.terminated = False
    def poll(self): return 0
    def terminate(self): self.terminated = True
    stdout = None


def make_start(plan, procs):
    """plan: segments produced per session. Each session writes consecutive files from start_number."""
    state = {"i": 0}
    def start(url, seg_dir, secs, quality, start_number):
        n = plan[min(state["i"], len(plan) - 1)] if state["i"] < len(plan) else 0
        state["i"] += 1
        for k in range(n):
            open(os.path.join(seg_dir, "seg_%06d.ts" % (start_number + k)), "wb").write(b"seg%d" % (start_number + k))
        a, b = FakeProc(), FakeProc(); procs.extend([a, b])
        return a, b
    return start


def test_live_reconnects_and_numbers_continue():
    d = os.path.join(TMP, "live"); os.makedirs(d)
    open(os.path.join(d, "seg_000007.ts"), "wb").write(b"STALE")                           # leftover from an earlier run
    clock, logs, procs = [1000.0], [], []
    def sleep(s): clock[0] += s
    got = list(ingest.live_segments("https://x.test/live", d, 10, reconnect_minutes=1, log=logs.append,
                                    start=make_start([3, 3, 0, 0, 0, 0, 0], procs), sleep=sleep, now=lambda: clock[0]))
    names = [os.path.basename(p) for p in got]
    assert names == ["seg_%06d.ts" % i for i in range(6)], names                            # two sessions, numbering continues, stale file gone
    assert not os.path.exists(os.path.join(d, "seg_000007.ts"))
    assert any("Trying to reconnect" in l for l in logs) and any("Could not reconnect within 1 minutes" in l for l in logs)
    assert all(p.terminated for p in procs)
    got = list(ingest.live_segments("https://x.test/live", d, 10, reconnect_minutes=0, log=logs.append,
                                    start=make_start([2], []), sleep=sleep, now=lambda: clock[0]))
    assert len(got) == 2                                                                     # reconnect disabled: ends with the stream
    # closing the generator early (user pressed Stop) cleans up the running process
    procs = []
    g = ingest.live_segments("https://x.test/live", d, 10, reconnect_minutes=5, log=logs.append, start=make_start([5], procs),
                             sleep=sleep, now=lambda: clock[0])
    next(g); g.close()
    assert procs[0].terminated
    print("ok live stream reconnects after a drop, keeps segment numbering, gives up after the window")


def test_network_error_detection():
    yes = [ConnectionError("x"), TimeoutError(), socket.timeout(), socket.gaierror(), ConnectionResetError(), requests.exceptions.ConnectionError(),
           requests.exceptions.ReadTimeout(), requests.exceptions.ChunkedEncodingError(), requests.exceptions.SSLError()]
    no = [RuntimeError("HTTP 400"), ValueError("bad"), FileNotFoundError("x"), AuthError("expired"), KeyError("k")]
    assert all(is_network_error(e) for e in yes) and not any(is_network_error(e) for e in no)
    print("ok upload network-error detection")


def test_uploads_ride_out_a_bad_connection():
    p = os.path.join(TMP, "acc.json")
    acc = accts.add(p, "dryrun", "net", posts_per_day=3)
    cfg = Config(); cfg.db_path = os.path.join(TMP, "n.db"); db = DB(cfg.db_path)
    for i in range(4):
        db.add_clip("s", "c%d.mp4" % i, 0, 30, score=float(i))
    class Flaky:
        platform = "dryrun"; calls = 0
        def upload(self, *a):
            Flaky.calls += 1
            if Flaky.calls <= 7:                                   # more failures than the 3-strike limit
                raise requests.exceptions.ConnectionError("Network is unreachable")
            return "dryrun://ok"
    clock = [datetime(2026, 11, 25, 7)]
    def sleep(_):
        clock[0] += timedelta(seconds=30)
        if clock[0].hour >= 23: raise SystemExit
    try:
        run_posting(cfg, db, [acc], {acc.id: Flaky()}, now_fn=lambda: clock[0], sleep_fn=sleep)
    except SystemExit:
        pass
    st = db.stats()["posts"]
    assert Flaky.calls > 7 and any(k.endswith("/posted") for k in st), (Flaky.calls, st)    # recovered and posted
    assert not any(k.endswith("/failed") or k.endswith("/retry") for k in st), st           # no clip was blamed for the network
    print("ok uploads retry through a bad connection without striking the clip or pausing the account:", st)


if __name__ == "__main__":
    for name, fn in sorted(globals().items(), key=lambda kv: kv[1].__code__.co_firstlineno if callable(kv[1]) and hasattr(kv[1], "__code__") else 0):
        if name.startswith("test_"):
            fn()
    print("ALL PASSED")
