import os
import subprocess
import tempfile
from dataclasses import dataclass


@dataclass
class Segment:
    path: str
    t0: float
    dur: float


VERTICAL = (
    "[0:v]split[a][b];"
    "[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=24:6[bg];"
    "[b]scale=1080:-2[fg];"
    "[bg][fg]overlay=(W-w)/2:(H-h)/2"
)


def _esc(path):
    return path.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


def _plan(segments, start, end):
    segs = [s for s in segments if s.t0 + s.dur > start and s.t0 < end]
    if not segs:
        raise ValueError("no footage covers %.1f-%.1f" % (start, end))
    return segs, max(start - segs[0].t0, 0.0), end - max(start, segs[0].t0)


def _input_args(segs, rel):
    """ffmpeg input args for one file or a run of consecutive segments. Returns (args, tempfile|None)."""
    if len(segs) == 1:
        return ["-ss", f"{rel:.3f}", "-i", segs[0].path], None
    fd, tmp = tempfile.mkstemp(suffix=".txt")
    with os.fdopen(fd, "w") as f:
        for s in segs:
            f.write("file '%s'\n" % os.path.abspath(s.path).replace("\\", "/").replace("'", "'\\''"))
    return ["-f", "concat", "-safe", "0", "-i", tmp, "-ss", f"{rel:.3f}"], tmp


def _run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr[-500:])


def extract_audio(segments, start, end, wav_path):
    """16 kHz mono wav of [start,end], for transcription."""
    segs, rel, dur = _plan(segments, start, end)
    src, tmp = _input_args(segs, rel)
    try:
        _run(["ffmpeg", "-y", "-v", "error", *src, "-t", f"{dur:.3f}", "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav_path])
    finally:
        if tmp and os.path.exists(tmp):
            os.remove(tmp)
    return wav_path


def cut(segments, start, end, out_path, vertical=True, ass_path=None):
    """Cut [start,end] (stream seconds) from one file or consecutive segments, optionally burning in an .ass file."""
    segs, rel, dur = _plan(segments, start, end)
    src, tmp = _input_args(segs, rel)
    try:
        cmd = ["ffmpeg", "-y", "-v", "error", *src, "-t", f"{dur:.3f}"]
        sub = ",ass='%s'" % _esc(ass_path) if ass_path else ""
        if vertical:
            cmd += ["-filter_complex", VERTICAL + sub + ",format=yuv420p[v]", "-map", "[v]", "-map", "0:a?"]
        else:
            cmd += ["-vf", ("ass='%s'," % _esc(ass_path) if ass_path else "") + "format=yuv420p"]
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", out_path]
        _run(cmd)
    finally:
        if tmp and os.path.exists(tmp):
            os.remove(tmp)
    return out_path
