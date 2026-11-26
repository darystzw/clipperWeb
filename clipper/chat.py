"""Chat-velocity signals for live streams. Read-only; each counter records message arrival times."""
import re
import socket
import threading
import time
from bisect import bisect_left, bisect_right


class _Stamps:
    def __init__(self):
        self.stamps = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)

    def add(self, t=None):
        with self._lock:
            self.stamps.append(t if t is not None else time.time())

    def start(self):
        self._t.start()
        return self

    def stop(self):
        self._stop.set()

    def count_between(self, a, b):
        with self._lock:
            return bisect_right(self.stamps, b) - bisect_left(self.stamps, a)

    def _run(self):
        raise NotImplementedError


class TwitchChatCounter(_Stamps):
    """Anonymous Twitch IRC (no key needed)."""

    def __init__(self, channel):
        super().__init__()
        self.channel = channel.lower().lstrip("#")

    def _run(self):
        while not self._stop.is_set():
            try:
                s = socket.create_connection(("irc.chat.twitch.tv", 6667), timeout=30)
                s.sendall(b"NICK justinfan12345\r\nJOIN #" + self.channel.encode() + b"\r\n")
                buf = b""
                while not self._stop.is_set():
                    data = s.recv(4096)
                    if not data:
                        break
                    buf += data
                    *lines, buf = buf.split(b"\r\n")
                    for ln in lines:
                        if ln.startswith(b"PING"):
                            s.sendall(b"PONG :tmi.twitch.tv\r\n")
                        elif b" PRIVMSG " in ln:
                            self.add()
            except OSError:
                time.sleep(5)


class YouTubeChatCounter(_Stamps):
    """YouTube live chat via pytchat (reads the public chat page; no API key, no quota).
    It's unofficial, so if YouTube changes its page pytchat may need an update."""

    def __init__(self, video):
        super().__init__()
        self.video_id = parse_youtube_id(video)

    def _run(self):
        import pytchat
        while not self._stop.is_set():
            try:
                chat = pytchat.create(video_id=self.video_id, interruptable=False)
                while chat.is_alive() and not self._stop.is_set():
                    for _ in chat.get().sync_items():
                        self.add()
                    time.sleep(1)
            except Exception:
                time.sleep(5)


class CombinedChat:
    def __init__(self, counters):
        self.counters = counters

    def count_between(self, a, b):
        return sum(c.count_between(a, b) for c in self.counters)

    def stop(self):
        for c in self.counters:
            c.stop()


_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")


def parse_youtube_id(s):
    """Accepts a bare 11-char id or a watch / youtu.be / live / shorts URL."""
    s = s.strip()
    if _ID.match(s):
        return s
    for pat in (r"[?&]v=([A-Za-z0-9_-]{11})", r"youtu\.be/([A-Za-z0-9_-]{11})",
                r"youtube\.com/(?:live|embed|shorts)/([A-Za-z0-9_-]{11})"):
        m = re.search(pat, s)
        if m:
            return m.group(1)
    raise ValueError("can't find a YouTube video id in %r (use the stream's watch URL or its 11-char id)" % s)
