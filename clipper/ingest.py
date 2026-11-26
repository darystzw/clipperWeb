import importlib.util
import os
import re
import shutil
import subprocess
import sys
import time
from urllib.parse import urlparse


def _tool_cmd(module, exe, pip_name):
    """Prefer `python -m <module>`: works even when pip's Scripts folder isn't on PATH (common on Windows)."""
    if importlib.util.find_spec(module):
        return [sys.executable, "-m", module]
    if shutil.which(exe):
        return [exe]
    raise SystemExit("%s is not installed. Run:  %s -m pip install %s" % (exe, sys.executable, pip_name))


def require_ffmpeg():
    missing = [t for t in ("ffmpeg", "ffprobe") if not shutil.which(t)]
    if missing:
        raise SystemExit(
            "%s not found on PATH. Install FFmpeg (Windows: `winget install Gyan.FFmpeg`, or download from "
            "ffmpeg.org and add its bin folder to PATH), then open a NEW terminal and retry." % " and ".join(missing))


NETWORK_HINTS = ("timed out", "timeout", "connection", "temporary failure", "name or service not known", "getaddrinfo failed",
                 "network is unreachable", "unable to download webpage", "unable to download api page", "transporterror",
                 "10054", "10060", "10053", "10051", "remote end closed", "incompleteread", "http error 5", "ssl",
                 "eof occurred", "no route to host", "unable to connect", "reset by peer", "broken pipe")
PERMANENT_HINTS = ("video unavailable", "private video", "this video is private", "sign in to confirm", "members-only",
                   "has been removed", "copyright", "not available in your country", "unsupported url", "is not a valid url",
                   "age-restricted", "this live event will begin", "premieres in")


def is_network_failure(output):
    low = output.lower()
    if any(h in low for h in PERMANENT_HINTS):
        return False
    return any(h in low for h in NETWORK_HINTS)


def online(host="www.youtube.com", probe=None):
    """True if we can open a TCP connection to the site (or, failing that, to a public DNS server)."""
    import socket
    for h in (host, "1.1.1.1"):
        try:
            (probe or socket.create_connection)((h, 443), 5).close()
            return True
        except OSError:
            continue
    return False


def wait_online(host, minutes, log=print, sleep=time.sleep, check=online):
    """Block until the internet is reachable again; False if it never came back within `minutes`."""
    deadline = time.time() + minutes * 60
    waited = 0
    while not check(host):
        if time.time() >= deadline:
            return False
        if waited % 60 == 0:
            log("No internet connection. Waiting for it to come back (up to %d min)…" % minutes)
        sleep(15)
        waited += 15
    return True


def _run_ytdlp(cmd, log):
    """Run yt-dlp, forwarding its messages (progress at 10% steps) to the log. Returns (returncode, all lines)."""
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                         errors="replace", bufsize=1)
    lines, bucket = [], -1
    for line in p.stdout:
        line = line.rstrip()
        lines.append(line)
        m = re.match(r"\[download\]\s+(\d+(?:\.\d+)?)%", line)
        if m:
            b = int(float(m.group(1)) // 10)
            if b != bucket:
                bucket = b
                log(line)
            continue
        try:
            is_path = bool(line) and os.path.isfile(line)
        except (ValueError, OSError):
            is_path = False
        if line and not is_path:
            log(line)
    p.wait()
    return p.returncode, lines


def download_vod(url, dest_dir, retries=8, wait_minutes=30, log=None, runner=None, sleep=time.sleep, check_online=online, audio_only=False):
    """Download with yt-dlp, riding out bad networks: on a network failure wait for the connection, then retry.
    Partial downloads (.part files) are kept, so each retry resumes instead of starting over."""
    log = log or (lambda m: print(m, flush=True))
    os.makedirs(dest_dir, exist_ok=True)
    tmpl = os.path.join(dest_dir, "%(id)s.audio.%(ext)s" if audio_only else "%(id)s.%(ext)s")
    fmt = ["-f", "ba/b"] if audio_only else ["-f", "bv*[height<=720]+ba/b[height<=720]/b", "--merge-output-format", "mp4"]
    cmd = (["yt-dlp"] if runner else _tool_cmd("yt_dlp", "yt-dlp", "yt-dlp")) + fmt + [
        "--socket-timeout", "30", "--retries", "10", "--fragment-retries", "20", "--retry-sleep", "5", "--continue",
        "--newline", "-o", tmpl, "--print", "after_move:filepath", "--no-simulate", url]
    runner = runner or _run_ytdlp
    host = urlparse(url).hostname or "www.youtube.com"
    out = ""
    for attempt in range(1, retries + 1):
        rc, lines = runner(cmd, log)
        out = "\n".join(lines)
        if rc == 0:
            for line in reversed(lines):
                try:
                    if line.strip() and os.path.isfile(line.strip()):
                        return line.strip()
                except (ValueError, OSError):
                    pass
            raise SystemExit("yt-dlp finished but I couldn't find the downloaded file in %s" % dest_dir)
        if not is_network_failure(out):
            raise SystemExit("yt-dlp failed (not a network problem, so retrying won't help):\n%s\n"
                             "If it’s a YouTube error, try updating it: %s -m pip install -U yt-dlp"
                             % (out.strip()[-1200:], sys.executable))
        if attempt == retries:
            break
        log("Network problem during download (attempt %d of %d). The partial file is kept, so it will resume." % (attempt, retries))
        if not wait_online(host, wait_minutes, log, sleep, check_online):
            raise SystemExit("The internet did not come back within %d minutes. Press Retry when you’re online; "
                             "the download will resume." % wait_minutes)
        pause = min(300, 15 * 2 ** (attempt - 1))
        log("Connection is back. Retrying in %ds…" % pause)
        sleep(pause)
    raise SystemExit("Download kept failing after %d attempts because of the network. Press Retry when your connection is "
                     "better; it will resume from the partial file.\nLast error:\n%s" % (retries, out.strip()[-600:]))


def start_live(url, seg_dir, seg_seconds, quality="best", start_number=0):
    """streamlink -> ffmpeg segment muxer. Segments appear while the stream is still running."""
    os.makedirs(seg_dir, exist_ok=True)
    sl = subprocess.Popen(_tool_cmd("streamlink_cli", "streamlink", "streamlink") + ["--stdout", url, quality],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    ff = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-i", "pipe:0", "-c", "copy", "-f", "segment",
         "-segment_time", str(seg_seconds), "-reset_timestamps", "1", "-segment_start_number", str(start_number),
         "-segment_format", "mpegts", os.path.join(seg_dir, "seg_%06d.ts")],
        stdin=sl.stdout)
    sl.stdout.close()
    return sl, ff


def watch_segments(seg_dir, ff, poll=1.0, start_idx=0, sleep=time.sleep):
    """Yield each segment path once it is complete (the next one has started, or ffmpeg exited)."""
    idx = start_idx
    path = lambda i: os.path.join(seg_dir, "seg_%06d.ts" % i)
    while True:
        if os.path.exists(path(idx + 1)):
            yield path(idx)
            idx += 1
        elif ff.poll() is not None:
            if os.path.exists(path(idx)) and os.path.getsize(path(idx)) > 0:
                yield path(idx)
            return
        else:
            sleep(poll)


def live_segments(url, seg_dir, seg_seconds, reconnect_minutes=5, quality="best", log=None, start=None,
                  sleep=time.sleep, now=time.time):
    """Yield live segments, reconnecting if the connection drops. A drop and the stream really ending look the same,
    so after `reconnect_minutes` without a working connection it gives up and lets the job finish normally."""
    log = log or (lambda m: print(m, flush=True))
    start = start or start_live
    os.makedirs(seg_dir, exist_ok=True)
    for old in os.listdir(seg_dir):                       # leftovers from an earlier run would be mistaken for new footage
        if old.startswith("seg_") and old.endswith(".ts"):
            try:
                os.remove(os.path.join(seg_dir, old))
            except OSError:
                pass
    next_idx, offline_since, sl = 0, None, None
    try:
        while True:
            sl, ff = start(url, seg_dir, seg_seconds, quality, next_idx)
            produced = 0
            for p in watch_segments(seg_dir, ff, start_idx=next_idx, sleep=sleep):
                produced += 1
                next_idx += 1
                offline_since = None
                yield p
            for proc in (sl, ff):
                try:
                    proc.terminate()
                except Exception:
                    pass
            if produced:
                log("Stream connection ended. Trying to reconnect…")
            if reconnect_minutes <= 0:
                return
            if offline_since is None:
                offline_since = now()
            if now() - offline_since >= reconnect_minutes * 60:
                log("Could not reconnect within %d minutes; finishing." % reconnect_minutes)
                return
            sleep(20)
    finally:
        for proc in (sl,):
            try:
                if proc is not None:
                    proc.terminate()
            except Exception:
                pass
