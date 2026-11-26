import json
import os
from dataclasses import dataclass
from typing import Optional


@dataclass
class Config:
    # paths
    work_dir: str = "work"
    out_dir: str = "clips"
    db_path: str = "clipper.db"

    accounts_path: str = "accounts.json"
    token_dir: str = "accounts"

    # captions (Whisper, runs locally, free)
    captions: bool = False
    caption_model: str = "small"        # tiny | base | small | medium | large-v3
    caption_language: Optional[str] = None   # None = auto-detect
    caption_device: str = "cpu"         # cuda uses float16 when compute is still the CPU default
    caption_compute: str = "int8"
    caption_prompt: Optional[str] = None     # optional hint words/names for Whisper
    caption_max_words: int = 3
    caption_font: str = "Arial"
    caption_size: int = 88
    caption_margin_v: int = 420          # distance from bottom, keeps text clear of platform UI

    # network resilience
    download_retries: int = 8            # attempts for a video download (partial files are resumed)
    network_wait_minutes: int = 30       # how long to wait for the internet to come back before each retry
    live_reconnect_minutes: int = 5      # keep trying to reconnect to a live stream that drops

    # hook trimming + review
    hook_trim: bool = False              # needs Whisper (same model as captions)
    hook_max_setup: float = 10.0         # seconds of setup before the loudest moment before it costs score
    hook_pad: float = 0.25
    require_review: bool = True          # new clips wait for approval in `clipper review`
    review_port: int = 8765

    # analysis
    seg_seconds: int = 10          # analysis window / live segment length
    warmup_windows: int = 6        # windows to observe before flagging anything
    baseline_windows: int = 90     # rolling baseline length (~15 min at 10s)
    threshold: float = 2.5         # combined z-score needed to flag a moment
    audio_weight: float = 1.0
    chat_weight: float = 1.0       # only used when chat is available (live Twitch)

    # clip shape
    pre_roll: float = 12.0
    post_roll: float = 18.0
    max_clip_len: float = 60.0
    min_clip_len: float = 15.0
    vertical: bool = True          # 1080x1920 with blurred background

    # generation cap (analysis keeps running, extra clips just aren't cut)
    max_clips_per_day: int = 500
    keep_live_seconds: int = 900   # how much raw live footage to keep on disk

    # posting
    posts_per_day: int = 8                    # per platform/account
    post_windows: tuple = ((8, 10), (12, 14), (18, 22))   # local hours
    min_post_gap_min: int = 45
    max_attempts: int = 3


    @classmethod
    def load(cls, path="settings.json"):
        """Defaults, overridden by whatever was saved from the web Settings page."""
        c = cls()
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError):
                data = {}
            for k, v in data.items():
                if k in SETTING_KEYS:
                    try:
                        setattr(c, k, coerce(k, v, as_config=True))
                    except ValueError:
                        pass
        return c


def _f(key, label, typ, group, help="", **kw):
    return dict(key=key, label=label, type=typ, group=group, help=help, **kw)


SCHEMA = [
    _f("threshold", "Detection threshold", "float", "Finding moments", "Lower finds more moments (and more duds). 2.5 is a good start.", min=1.0, max=10.0),
    _f("pre_roll", "Seconds before the moment", "float", "Finding moments", "", min=0, max=60),
    _f("post_roll", "Seconds after the moment", "float", "Finding moments", "", min=0, max=90),
    _f("min_clip_len", "Shortest clip (seconds)", "float", "Finding moments", "", min=5, max=120),
    _f("max_clip_len", "Longest clip (seconds)", "float", "Finding moments", "Under a minute tends to do best on short-form platforms.", min=10, max=300),
    _f("max_clips_per_day", "Most clips to make per day", "int", "Finding moments", "", min=1, max=5000),
    _f("vertical", "Make clips vertical (9:16)", "bool", "Clip format"),
    _f("download_retries", "Download attempts", "int", "Network", "Interrupted downloads resume where they stopped.", min=1, max=50),
    _f("network_wait_minutes", "Wait for internet before each retry (minutes)", "int", "Network", "", min=1, max=720),
    _f("live_reconnect_minutes", "Reconnect to a dropped live stream for (minutes)", "int", "Network", "0 means don’t reconnect.", min=0, max=120),
    _f("captions", "Burn in captions by default", "bool", "Captions and hooks", "Uses local Whisper (free). The first run downloads the model."),
    _f("hook_trim", "Trim clips to start on the hook by default", "bool", "Captions and hooks", "Also needs Whisper."),
    _f("caption_model", "Whisper model", "choice", "Captions and hooks",
       "small is the default: clearly clearer than base, and still fine on a normal PC. medium and large are slower.",
       choices=["tiny", "base", "small", "medium", "large-v3"]),
    _f("caption_device", "Caption device", "choice", "Captions and hooks",
       "cpu works everywhere. cuda is much faster when this PC has an NVIDIA GPU. A missing GPU just skips captions; the clip is still made.",
       choices=["cpu", "cuda"]),
    _f("caption_language", "Caption language", "text", "Captions and hooks", "Leave blank to detect automatically. A code such as en is more accurate when you know the language."),
    _f("caption_prompt", "Caption context / glossary", "text", "Captions and hooks", "Optional words, streamer names, or game terms to help Whisper spell them right."),
    _f("caption_size", "Caption size", "int", "Captions and hooks", "", min=30, max=200),
    _f("require_review", "Hold new clips for my approval", "bool", "Review and posting", "Strongly recommended: only approved clips are posted."),
    _f("posts_per_day", "Default posts per day per account", "int", "Review and posting", "", min=1, max=100),
    _f("post_windows", "Posting windows (local hours)", "windows", "Review and posting", "For example 8-10, 12-14, 18-22.", ),
    _f("min_post_gap_min", "Minimum minutes between posts", "int", "Review and posting", "", min=1, max=720),
]
SETTING_KEYS = {f["key"]: f for f in SCHEMA}


def windows_text(w):
    return ", ".join("%d-%d" % (a, b) for a, b in w)


def coerce(key, value, as_config=False):
    f = SETTING_KEYS[key]
    t = f["type"]
    try:
        if t == "bool":
            if isinstance(value, str):
                value = value.strip().lower() in ("1", "true", "yes", "on")
            return bool(value)
        if t in ("int", "float"):
            v = int(value) if t == "int" else float(value)
            if v < f["min"] or v > f["max"]:
                raise ValueError("%s must be between %s and %s" % (f["label"], f["min"], f["max"]))
            return v
        if t == "choice":
            if value not in f["choices"]:
                raise ValueError("%s must be one of %s" % (f["label"], ", ".join(f["choices"])))
            return value
        if t == "text":
            v = (value or "").strip()
            return v or None
        if t == "windows":
            parts = value if isinstance(value, list) else [x for x in str(value).replace(";", ",").split(",") if x.strip()]
            out = []
            for part in parts:
                a, b = part if isinstance(part, (list, tuple)) else str(part).split("-")
                a, b = int(a), int(b)
                if not (0 <= a < b <= 24):
                    raise ValueError("each window needs start < end, between 0 and 24")
                out.append((a, b))
            if not out:
                raise ValueError("add at least one posting window")
            return tuple(out) if as_config else [list(x) for x in out]
    except (TypeError, ValueError) as e:
        if isinstance(e, ValueError) and str(e) and not str(e).startswith(("invalid literal", "could not convert")):
            raise
        raise ValueError("%s is not valid" % f["label"])
    raise ValueError("unknown setting type")


def settings_values(cfg):
    out = {}
    for k, f in SETTING_KEYS.items():
        v = getattr(cfg, k)
        out[k] = windows_text(v) if f["type"] == "windows" else v
    return out


def save_settings(values, path="settings.json"):
    """Validate and merge into settings.json. Returns the Config that results."""
    clean = {}
    for k, v in values.items():
        if k not in SETTING_KEYS:
            raise ValueError("unknown setting %r" % k)
        clean[k] = coerce(k, v)
    cur = {}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                cur = json.load(f)
        except (OSError, ValueError):
            cur = {}
    cur.update(clean)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cur, f, indent=2)
    os.replace(tmp, path)
    cfg = Config.load(path)
    if cfg.min_clip_len >= cfg.max_clip_len:
        raise ValueError("Shortest clip must be less than longest clip")
    return cfg
