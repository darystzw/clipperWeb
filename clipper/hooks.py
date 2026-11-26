"""Hook trimming: start the clip on its strongest sentence, end on a finished sentence.

Pure heuristics over Whisper's word timings (no extra model): questions, exclamations, punchy words and numbers
score up; sentences that open with a continuation word ("and", "but", "so"...) score down; long setup before
the loudest moment is penalised, so the clip opens close to the payoff.
"""
import re
from dataclasses import dataclass
from typing import Optional

HOOK_WORDS = {
    "never", "always", "worst", "best", "insane", "crazy", "secret", "wait", "no", "nobody", "everyone",
    "literally", "actually", "wrong", "truth", "lied", "stop", "why", "how", "what", "mistake", "biggest",
    "impossible", "illegal", "shocking", "unbelievable", "problem", "nothing", "everything", "dead",
}
CONTINUATION = {"and", "but", "so", "because", "which", "that", "then", "or", "also", "like", "um", "uh",
                "well", "anyway", "cause", "yeah", "right", "okay", "ok"}


@dataclass
class Trim:
    start: float                   # seconds, relative to the original clip start
    end: float
    hook: Optional[str]            # text of the opening sentence
    changed: bool


def _norm(w):
    return re.sub(r"[^\w']", "", w.text.lower())


def sentences(words, gap=0.8):
    out, cur = [], []
    for i, w in enumerate(words):
        cur.append(w)
        ends = w.text[-1:] in ".?!"
        pause = i + 1 < len(words) and words[i + 1].start - w.end > gap
        if ends or pause:
            out.append(cur)
            cur = []
    if cur:
        out.append(cur)
    return out


def hook_score(sent):
    text = " ".join(w.text for w in sent)
    low = [_norm(w) for w in sent]
    score = 0.0
    if "?" in text:
        score += 2.0
    if "!" in text:
        score += 1.5
    score += min(sum(1 for t in low if t in HOOK_WORDS), 3) * 1.0
    if re.search(r"\d", text):
        score += 0.5
    n = len(sent)
    score += 1.0 if 3 <= n <= 18 else (-1.0 if (n < 3 or n > 30) else 0.0)
    if low and low[0] in CONTINUATION:
        score -= 2.0
    return score


def _short(text, limit=90):
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return cut.rstrip(",;:- ") + "…"


def trim(words, duration, peak, cfg):
    """Return the best [start, end] inside the original clip (times relative to its start)."""
    sents = sentences(words)
    if not sents:
        return Trim(0.0, duration, None, False)
    min_len, pad = cfg.min_clip_len, cfg.hook_pad

    # ---- start: best-scoring sentence that begins at or before the peak ----
    cands = [s for s in sents if s[0].start <= peak and duration - s[0].start >= min_len]
    start, hook_sent = 0.0, sents[0]
    if cands:
        def key(s):
            setup = peak - s[0].start
            return (hook_score(s) - 0.15 * max(0.0, setup - cfg.hook_max_setup), s[0].start)
        best = max(cands, key=key)
        if best is not sents[0] or best[0].start > 0.8:
            start = max(0.0, best[0].start - pad)
        hook_sent = best

    # ---- end: drop dead air / an unfinished last sentence, never cutting the payoff ----
    end = duration
    last = sents[-1]
    floor = max(peak + 3.0, start + min_len)
    if last[-1].text[-1:] not in ".?!" and len(sents) > 1:
        prev_end = sents[-2][-1].end + 0.4
        if prev_end >= floor:
            end = prev_end
    tail = words[-1].end + 0.5
    if end > tail and end - words[-1].end > 1.5 and tail >= floor:
        end = tail
    end = min(end, duration)

    if end - start < min_len:                       # never trim below the minimum clip length
        end = duration
    if end - start < min_len:
        start = 0.0
    hook = _short(" ".join(w.text for w in hook_sent))
    return Trim(start, end, hook, start > 0.0 or end < duration - 0.05)


def shift_words(words, start, end):
    """Keep words inside [start, end] and re-time them to the trimmed clip."""
    from .captions import Word
    out = []
    for w in words:
        if w.end >= start - 0.01 and w.start <= end + 0.01:
            out.append(Word(max(w.start - start, 0.0), min(w.end - start, end - start), w.text))
    return out
