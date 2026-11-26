"""Burned-in captions: local Whisper -> word timings -> ASS subtitles (current word highlighted)."""
import threading
from dataclasses import dataclass

_model = None
_model_key = None
_lock = threading.Lock()


@dataclass
class Word:
    start: float
    end: float
    text: str
    probability: float = None


def _device_compute(cfg):
    device = cfg.caption_device or "cpu"
    compute = cfg.caption_compute
    if device == "cuda" and compute == "int8":
        compute = "float16"
    return device, compute


def _get_model(cfg):
    global _model, _model_key
    key = (cfg.caption_model, *_device_compute(cfg))
    # _model_key stays None when a test has installed a stand-in model.
    if _model is None or (_model_key is not None and _model_key != key):
        from faster_whisper import WhisperModel
        device, compute = key[1], key[2]
        try:
            _model = WhisperModel(cfg.caption_model, device=device, compute_type=compute)
        except Exception as e:
            if device != "cpu":
                print("Whisper %s failed (%s); falling back to cpu/int8" % (device, e), flush=True)
                device, compute = "cpu", "int8"
                _model = WhisperModel(cfg.caption_model, device=device, compute_type=compute)
            else:
                raise
        _model_key = key
    return _model


def load_wav(path):
    """Read our 16 kHz mono 16-bit wav as float32. Handing Whisper an array skips its own audio decoder (PyAV),
    which breaks on some av/faster-whisper version combinations."""
    import wave
    import numpy as np
    with wave.open(path, "rb") as w:
        if w.getsampwidth() != 2 or w.getnchannels() != 1:
            raise ValueError("expected 16-bit mono wav")
        raw = w.readframes(w.getnframes())
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def _clean_words(raw):
    """Drop empty tokens, very unsure words, and the immediate repeats Whisper invents on noisy audio."""
    out = []
    for w in raw:
        text = w.text.strip()
        if not text or not any(c.isalnum() for c in text):
            continue
        prob = getattr(w, "probability", None)
        if prob is not None and prob < 0.2:
            continue
        if out and out[-1].text.lower() == text.lower() and w.start - out[-1].start < 1.5:
            continue
        out.append(Word(float(w.start), float(w.end), text, None if prob is None else float(prob)))
    return out


def transcribe(wav_path, cfg):
    """Word-level timestamps for a short clip. The model loads once and is reused.

    beam_size 5 (instead of greedy) and condition_on_previous_text off cut the repeated
    phrases short clips pick up from silence. A little silence padding keeps word edges.
    """
    audio = load_wav(wav_path)
    opts = dict(
        language=cfg.caption_language, word_timestamps=True, vad_filter=True, beam_size=5,
        condition_on_previous_text=False, compression_ratio_threshold=2.4, no_speech_threshold=0.6)
    prompt = getattr(cfg, "caption_prompt", None)
    if prompt:
        opts["initial_prompt"] = prompt
    with _lock:
        try:
            segs, _ = _get_model(cfg).transcribe(
                audio, vad_parameters={"min_silence_duration_ms": 500, "speech_pad_ms": 400}, **opts)
        except TypeError:
            segs, _ = _get_model(cfg).transcribe(audio, **opts)
        raw = []
        for seg in segs:
            for w in (seg.words or []):
                raw.append(Word(float(w.start), float(w.end), w.word, getattr(w, "probability", None)))
    return _clean_words(raw)


def _ts(t):
    t = max(t, 0.0)
    cs = int(round(t * 100))
    return "%d:%02d:%02d.%02d" % (cs // 360000, cs // 6000 % 60, cs // 100 % 60, cs % 100)


def _clean(t):
    return t.replace("{", "").replace("}", "").replace("\\", "").replace("\n", " ").upper()


def group_words(words, max_words=3, max_gap=0.7):
    chunks, cur = [], []
    for w in words:
        if cur and (len(cur) >= max_words or w.start - cur[-1].end > max_gap):
            chunks.append(cur)
            cur = []
        cur.append(w)
        if w.text[-1] in ".?!":
            chunks.append(cur)
            cur = []
    if cur:
        chunks.append(cur)
    return chunks


def build_ass(words, cfg, width=1080, height=1920):
    head = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: %d\nPlayResY: %d\nWrapStyle: 2\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, "
        "Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Cap,%s,%d,&H00FFFFFF,&H000000FF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,6,2,2,60,60,%d,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    ) % (width, height, cfg.caption_font, cfg.caption_size, cfg.caption_margin_v)
    lines = []
    for chunk in group_words(words, cfg.caption_max_words):
        for i, w in enumerate(chunk):
            start = w.start
            end = chunk[i + 1].start if i + 1 < len(chunk) else w.end + 0.1
            end = max(end, start + 0.05)
            text = " ".join(
                ("{\\c&H0000FFFF&}%s{\\c&H00FFFFFF&}" % _clean(x.text)) if j == i else _clean(x.text)
                for j, x in enumerate(chunk))
            lines.append("Dialogue: 0,%s,%s,Cap,,0,0,0,,%s" % (_ts(start), _ts(end), text))
    return head + "\n".join(lines) + "\n"
