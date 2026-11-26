"""Which accounts/platforms to post to. Stored in accounts.json (no secrets inside; tokens live in ./accounts/)."""
import json
import os
import re
from dataclasses import dataclass, asdict, field
from typing import Optional

SUPPORTED = {
    "youtube": "YouTube Shorts (official Data API v3, OAuth per channel)",
    "tiktok": "TikTok Content Posting API: 'draft' (lands in your TikTok inbox, you tap Post) or 'direct'",
    "instagram": "Instagram Reels via Graph API (Business/Creator account, publishes automatically)",
    "x": "X (Twitter) API v2 video posts. Pay-per-use: you buy API credits; no free tier",
    "dryrun": "Prints what would be posted; nothing is uploaded (for testing)",
}
PLANNED = {}


@dataclass
class Account:
    id: str
    platform: str
    label: str
    enabled: bool = True
    posts_per_day: Optional[int] = None      # None = Config default
    post_windows: Optional[list] = None      # e.g. [[8,10],[18,22]] local hours; None = Config default
    source: Optional[str] = None             # only post clips from this stream/video name
    title_template: Optional[str] = None     # {id} {source} {score}
    description: str = ""
    client_secrets: str = "client_secret.json"
    token: Optional[str] = None
    options: Optional[dict] = None           # platform-specific, e.g. {"mode": "draft"} for TikTok


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "account"


def load(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [Account(**a) for a in json.load(f)]


def save(path, accounts):
    with open(path, "w") as f:
        json.dump([asdict(a) for a in accounts], f, indent=2)


def add(path, platform, label, **kw):
    if platform in PLANNED:
        raise ValueError("%s: %s" % (platform, PLANNED[platform]))
    if platform not in SUPPORTED:
        raise ValueError("unknown platform %r. Supported: %s" % (platform, ", ".join(SUPPORTED)))
    accts = load(path)
    acc_id = "%s-%s" % (platform, slug(label))
    if any(a.id == acc_id for a in accts):
        raise ValueError("account %s already exists" % acc_id)
    if platform in ("tiktok", "x") and not kw.get("client_secrets"):
        kw["client_secrets"] = "%s_app.json" % platform
    acc = Account(id=acc_id, platform=platform, label=label, **{k: v for k, v in kw.items() if v is not None})
    accts.append(acc)
    save(path, accts)
    return acc


def remove(path, acc_id):
    accts = load(path)
    keep = [a for a in accts if a.id != acc_id]
    if len(keep) == len(accts):
        raise ValueError("no account %s" % acc_id)
    save(path, keep)


def set_enabled(path, acc_id, enabled):
    accts = load(path)
    for a in accts:
        if a.id == acc_id:
            a.enabled = enabled
            save(path, accts)
            return
    raise ValueError("no account %s" % acc_id)


def update(path, acc_id, **fields):
    allowed = {"enabled", "posts_per_day", "source", "title_template", "description", "options"}
    accts = load(path)
    for a in accts:
        if a.id == acc_id:
            for k, v in fields.items():
                if k not in allowed:
                    raise ValueError("can't change %r" % k)
                if k == "posts_per_day" and v is not None:
                    v = int(v)
                    if not 1 <= v <= 100:
                        raise ValueError("posts per day must be 1-100")
                if k in ("source", "title_template") and isinstance(v, str):
                    v = v.strip() or None
                if k == "options" and v is not None and not isinstance(v, dict):
                    raise ValueError("options must be an object")
                setattr(a, k, v)
            save(path, accts)
            return a
    raise ValueError("no account %s" % acc_id)
