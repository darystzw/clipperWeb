import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from . import audio, hooks
from .config import Config
from .cutter import Segment, cut, extract_audio
from .db import DB
from .ranges import MAX_RANGES, format_range
from .scorer import ClipRange, StreamScorer, Window


def _day_start():
    n = datetime.now()
    return datetime(n.year, n.month, n.day).timestamp()


class Pipeline:
    def __init__(self, cfg: Config, db: DB, source_name: str):
        self.cfg, self.db, self.name = cfg, db, source_name
        self.scorer = StreamScorer(cfg)
        self.timeline = []
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.futures = []
        self.base = db.clips_created_since(_day_start())
        self.queued = 0
        self.made = 0
        os.makedirs(cfg.out_dir, exist_ok=True)

    # -- feeding -----------------------------------------------------
    def feed_window(self, w: Window):
        for r in self.scorer.feed(w):
            self._queue_cut(r)
        self._trim_timeline(w.t0 + w.dur)

    def finish(self):
        for r in self.scorer.flush():
            self._queue_cut(r)
        for f in self.futures:
            f.result()
        self.pool.shutdown()
        self._summary()

    def _summary(self):
        sc, c = self.scorer, self.cfg
        mins = sc.total / 60.0
        if self.made:
            print("Done: analysed %.0f min and made %d clip(s). Open the Review tab to approve them." % (mins, self.made))
        elif sc.total < (c.warmup_windows + 1) * c.seg_seconds:
            print("Done: only %.0f seconds of audio were analysed, which is too little to find moments in. "
                  "Is the video very short or silent?" % sc.total)
        elif sc.best <= 0:
            print("Done: analysed %.0f min but the audio never stood out from its own baseline (flat or silent audio)." % mins)
        else:
            sug = max(1.0, round(sc.best * 0.85, 1))
            print("Done: analysed %.0f min and found no moments above the threshold (%.1f). The strongest moment scored %.1f. "
                  "Try a lower threshold, for example %.1f (Settings, or New job > More options)." % (mins, c.threshold, sc.best, sug))

    # -- cutting -----------------------------------------------------
    def _queue_cut(self, r, manual=False):
        if self.base + self.queued >= self.cfg.max_clips_per_day:
            return
        self.queued += 1
        segs = list(self.timeline)          # snapshot: live segments may be trimmed later
        stamp = "%s_%d_%d" % (self.name, int(r.start), int(r.end))
        out = os.path.join(self.cfg.out_dir, stamp + ".mp4")
        self.futures.append(self.pool.submit(self._do_cut, segs, r, out, manual))

    def _do_cut(self, segs, r, out, manual=False):
        cfg = self.cfg
        start, end, hook, ass = r.start, r.end, None, None
        # A typed range is cut at those times. Hook trim only moves auto-detected clips.
        if cfg.captions or (cfg.hook_trim and not manual):
            words = self._transcribe(segs, r)               # times relative to r.start
            if words:
                if cfg.hook_trim and not manual:
                    t = hooks.trim(words, r.end - r.start, max(r.peak - r.start, 0.0), cfg)
                    start, end, hook = r.start + t.start, r.start + t.end, t.hook
                    words = hooks.shift_words(words, t.start, t.end)
                if cfg.captions:
                    ass = self._write_ass(words)
        try:
            cut(segs, start, end, out, vertical=cfg.vertical, ass_path=ass)
        except Exception as e:                       # keep the stream running on a bad cut
            print("cut failed %.0f-%.0f: %s" % (start, end, e))
            return
        finally:
            finally_remove(ass)
        self.made += 1
        cid = self.db.add_clip(self.name, out, start, end, r.score, hook=hook,
                               review="pending" if cfg.require_review else "approved")
        print("clip #%d  %6.0fs-%6.0fs  score %.1f%s%s  -> %s" % (
            cid, start, end, r.score, "  manual" if manual else "", "  hook: %s" % hook if hook else "", out))

    def _transcribe(self, segs, r):
        """Word timings for the clip, or [] if transcription fails (the clip is still produced)."""
        from . import captions
        wav = tempfile.mktemp(suffix=".wav")
        try:
            extract_audio(segs, r.start, r.end, wav)
            return captions.transcribe(wav, self.cfg)
        except Exception as e:
            print("transcription skipped: %s" % e)
            return []
        finally:
            finally_remove(wav)

    def _write_ass(self, words):
        from . import captions
        w, h = (1080, 1920) if self.cfg.vertical else (1920, 1080)
        fd, path = tempfile.mkstemp(suffix=".ass")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(captions.build_ass(words, self.cfg, w, h))
        return path

    def _trim_timeline(self, now_t):
        keep = self.cfg.keep_live_seconds
        while len(self.timeline) > 1 and self.timeline[0].t0 + self.timeline[0].dur < now_t - keep:
            old = self.timeline.pop(0)
            if getattr(self, "_live", False):
                try:
                    os.remove(old.path)
                except OSError:
                    pass

    # -- modes -------------------------------------------------------
    def run_vod(self, path):
        """Analyse a finished video in streamed windows and cut as hits appear."""
        total = float(_probe_duration(path))
        print("Analysing %.0f min of audio (threshold %.1f)…" % (total / 60.0, self.cfg.threshold), flush=True)
        self.timeline = [Segment(path, 0.0, total)]
        t = 0.0
        for x in audio.iter_windows(path, self.cfg.seg_seconds):
            dur = len(x) / audio.SR
            self.feed_window(Window(t, dur, audio.loudness_db(x)))
            t += dur
        self.finish()

    def run_suggest(self, path):
        """Score a finished video and print recommended cut times. Nothing is cut or saved."""
        total = float(_probe_duration(path))
        print("Looking for moments in %.0f min (nothing is cut yet, threshold %.1f)…" % (total / 60.0, self.cfg.threshold), flush=True)
        found = []
        try:
            t = 0.0
            for x in audio.iter_windows(path, self.cfg.seg_seconds):
                dur = len(x) / audio.SR
                found.extend(self.scorer.feed(Window(t, dur, audio.loudness_db(x))))
                t += dur
            found.extend(self.scorer.flush())
        finally:
            self.pool.shutdown(wait=False)
        found = [r for r in found if r][:MAX_RANGES]
        if not found:
            self._summary()
            print("SUGGESTIONS 0", flush=True)
            return []
        print("SUGGESTIONS %d" % len(found), flush=True)
        for r in found:
            print("SUGGEST %s score=%.1f reason=%s" % (format_range(r.start, r.end), r.score, r.reason or "loud moment"), flush=True)
        print("Edit these times, then cut them from the job card (or with --ranges).", flush=True)
        return found

    def run_ranges(self, path, ranges):
        """Cut only the times the user typed. Auto-detection does not run."""
        total = float(_probe_duration(path))
        print("Cutting %d exact range(s). Auto-detection is off for this job." % len(ranges), flush=True)
        self.timeline = [Segment(path, 0.0, total)]
        for start, end in ranges:
            if start >= total - 0.25:
                print("skip %.1f-%.1f: the video is only %.1fs" % (start, end, total))
                continue
            self._queue_cut(ClipRange(start, min(end, total), 100.0, start), manual=True)
        for f in self.futures:
            f.result()
        self.pool.shutdown()
        print("Done: cut %d clip(s) from %d requested range(s)." % (self.made, len(ranges)))

    def scorer_feed(self, w):
        for r in self.scorer.feed(w):
            self._queue_cut(r)

    def run_live(self, seg_paths, chat=None):
        self._live = True
        t = 0.0
        for p in seg_paths:
            x = audio.decode_mono(p)
            dur = len(x) / audio.SR or float(self.cfg.seg_seconds)
            self.timeline.append(Segment(p, t, dur))
            now = time.time()
            n = chat.count_between(now - dur, now) if chat else None
            self.feed_window(Window(t, dur, audio.loudness_db(x), n))
            t += dur
        self.finish()


def _probe_duration(path):
    import subprocess
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "default=nw=1:nk=1", path], capture_output=True, text=True)
    return out.stdout.strip() or "0"


def finally_remove(path):
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass
