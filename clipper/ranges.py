"""Exact cut windows. An empty list means the job should find moments itself."""
import re

_CLOCK = re.compile(r"^(?:(\d+):)?(\d+):(\d+(?:\.\d+)?)$|^(\d+(?:\.\d+)?)$")
_PAIR = re.compile(r"^\s*(.+?)\s*(?:-|–|—|\bto\b)\s*(.+?)\s*$", re.I)

MAX_RANGE_S = 600
MAX_RANGES = 40
_SUGGEST = re.compile(r"^SUGGEST\s+(\S+)-(\S+)\s+score=([\d.]+)(?:\s+reason=(.+))?\s*$")


def _seconds(tok):
    tok = tok.strip()
    m = _CLOCK.match(tok)
    if not m:
        raise ValueError("could not read time %r (use 90, 1:30, or 1:02:05)" % tok)
    if m.group(4) is not None:
        return float(m.group(4))
    h = int(m.group(1) or 0)
    minutes = int(m.group(2))
    seconds = float(m.group(3))
    if minutes >= 60 or seconds >= 60:
        raise ValueError("minutes and seconds must be under 60 in %r" % tok)
    return h * 3600 + minutes * 60 + seconds


def parse_ranges(text):
    """Parse '1:12-1:48, 5:10-5:40' into [(start, end), ...] seconds. Blank text is no override."""
    text = (text or "").strip()
    if not text:
        return []
    out = []
    for part in re.split(r"[,;\n]+", text):
        part = part.strip()
        if not part:
            continue
        m = _PAIR.match(part)
        if not m:
            raise ValueError("each range needs a start and end, like 1:12-1:48 (got %r)" % part)
        start, end = _seconds(m.group(1)), _seconds(m.group(2))
        if end <= start:
            raise ValueError("end must be after start in %r" % part)
        if end - start < 1:
            raise ValueError("range %r is shorter than 1 second" % part)
        if end - start > MAX_RANGE_S:
            raise ValueError("range %r is longer than 10 minutes; split it" % part)
        out.append((start, end))
    if not out:
        raise ValueError("each range needs a start and end, like 1:12-1:48")
    if len(out) > MAX_RANGES:
        raise ValueError("at most %d ranges per job" % MAX_RANGES)
    return out


def format_clock(seconds):
    """Seconds as a clock the range parser accepts: 90 -> 1:30, 3725 -> 1:02:05."""
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return "%d:%02d:%02d" % (h, m, sec)
    return "%d:%02d" % (m, sec)


def format_range(start, end):
    a = int(round(start))
    b = int(round(end))
    if b <= a:
        b = a + 1
    return "%s-%s" % (format_clock(a), format_clock(b))


def suggestions_from_log(lines):
    """Pull `SUGGEST 1:12-1:48 score=3.2 [reason=...]` lines out of a job log."""
    out = []
    for line in lines:
        m = _SUGGEST.match(line.strip())
        if not m:
            continue
        text = "%s-%s" % (m.group(1), m.group(2))
        out.append({"start": m.group(1), "end": m.group(2), "score": float(m.group(3)),
                    "reason": (m.group(4) or "").strip(), "text": text})
    return out
