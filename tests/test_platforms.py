"""Run: python tests/test_platforms.py   Uses a fake HTTP session shaped like the documented TikTok/Instagram APIs."""
import json, os, sys, tempfile
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from clipper import accounts as accts
from clipper.config import Config
from clipper.db import DB
from clipper.instagram import InstagramUploader
from clipper.scheduler import run_posting
from clipper.tiktok import TikTokUploader, plan_chunks
from clipper.uploaders import AuthError, QuotaExceeded, get_uploader
from datetime import date, datetime, timedelta

TMP = tempfile.mkdtemp()
VIDEO = os.path.join(TMP, "v.mp4")
open(VIDEO, "wb").write(os.urandom(3 * 1024 * 1024))


class Resp:
    def __init__(self, data, status=200):
        self._d, self.status_code, self.text = data, status, json.dumps(data)
    def json(self):
        return self._d


class Fake:
    """router(method, url, kw) -> Resp ; records every call."""
    def __init__(self, router):
        self.router, self.calls = router, []
    def request(self, method, url, **kw):
        if hasattr(kw.get("data"), "read"):
            kw = dict(kw, data=kw["data"].read())       # consume the file like requests would
        self.calls.append((method, url, kw))
        return self.router(method, url, kw)
    def urls(self):
        return [(m, u) for m, u, _ in self.calls]


def tok_file(**extra):
    p = os.path.join(TMP, "tok%d.json" % len(os.listdir(TMP)))
    json.dump(dict({"access_token": "act.x", "refresh_token": "rft.x", "expires_at": 9e12, "open_id": "o"}, **extra), open(p, "w"))
    return p


def creds_file():
    p = os.path.join(TMP, "app.json")
    json.dump({"client_key": "ck", "client_secret": "cs", "redirect_uri": "https://x/cb"}, open(p, "w"))
    return p


def ok(data):
    return Resp({"data": data, "error": {"code": "ok", "message": ""}})


def test_chunks():
    assert plan_chunks(10 * 1024 * 1024) == (10 * 1024 * 1024, 1)
    c, n = plan_chunks(100 * 1024 * 1024)
    assert c == 32 * 1024 * 1024 and n == 3 and c * n <= 100 * 1024 * 1024 < c * (n + 1)   # remainder goes in the last chunk
    print("ok tiktok chunk math")


def test_tiktok_draft():
    def router(m, u, kw):
        if u.endswith("/inbox/video/init/"):
            si = kw["json"]["source_info"]
            assert si["source"] == "FILE_UPLOAD" and si["video_size"] == os.path.getsize(VIDEO) and si["total_chunk_count"] == 1
            return ok({"publish_id": "v_inbox_file~v2.1", "upload_url": "https://open-upload.tiktokapis.com/video/?x=1"})
        if m == "PUT":
            assert kw["headers"]["Content-Range"] == "bytes 0-%d/%d" % (os.path.getsize(VIDEO) - 1, os.path.getsize(VIDEO))
            assert len(kw["data"]) == os.path.getsize(VIDEO)
            return Resp({}, 201)
        if u.endswith("/status/fetch/"):
            return ok({"status": "SEND_TO_USER_INBOX"})
        raise AssertionError(u)
    f = Fake(router)
    up = TikTokUploader(creds_file(), tok_file(), {"mode": "draft"}, session=f, sleep=lambda s: None)
    url = up.upload(VIDEO, "t")
    assert url == "tiktok-draft:v_inbox_file~v2.1", url
    assert all(c[2]["headers"]["Authorization"] == "Bearer act.x" for c in f.calls if "json" in c[2])
    print("ok tiktok draft flow ->", url)


def test_tiktok_direct_and_private():
    seen = {}
    def router(m, u, kw):
        if u.endswith("creator_info/query/"):
            return ok({"privacy_level_options": ["SELF_ONLY", "PUBLIC_TO_EVERYONE"], "max_video_post_duration_sec": 600})
        if u.endswith("/video/init/"):
            seen.update(kw["json"])
            return ok({"publish_id": "v_pub_file~1", "upload_url": "https://up/"})
        if m == "PUT":
            return Resp({}, 201)
        return ok({"status": "PUBLISH_COMPLETE"})
    up = TikTokUploader(creds_file(), tok_file(), {"mode": "direct"}, session=Fake(router), sleep=lambda s: None)
    assert up.upload(VIDEO, "hello", "#tag") == "tiktok:v_pub_file~1"
    assert seen["post_info"]["privacy_level"] == "SELF_ONLY" and seen["post_info"]["title"] == "hello\n#tag"
    # asking for a level the creator doesn't offer fails clearly
    up = TikTokUploader(creds_file(), tok_file(), {"mode": "direct", "privacy_level": "FOLLOWER_OF_CREATOR"},
                        session=Fake(router), sleep=lambda s: None)
    try:
        up.upload(VIDEO, "x"); assert False
    except RuntimeError as e:
        assert "not allowed" in str(e)
    print("ok tiktok direct defaults to private and validates privacy level")


def test_tiktok_errors_and_refresh():
    def err(code):
        return lambda m, u, kw: Resp({"data": {}, "error": {"code": code, "message": "m"}})
    for code, exc in (("spam_risk_too_many_posts", QuotaExceeded), ("reached_active_user_cap", QuotaExceeded),
                      ("spam_risk_too_many_pending_share", QuotaExceeded), ("access_token_invalid", AuthError),
                      ("scope_not_authorized", AuthError), ("unaudited_client_can_only_post_to_private_accounts", AuthError),
                      ("invalid_param", RuntimeError)):
        up = TikTokUploader(creds_file(), tok_file(), {}, session=Fake(err(code)), sleep=lambda s: None)
        try:
            up.upload(VIDEO, "x"); assert False, code
        except Exception as e:
            assert type(e) is exc, (code, type(e))
    # expired access token is refreshed (and the rotated token saved) before the call
    def router(m, u, kw):
        if u.endswith("/oauth/token/"):
            assert kw["data"]["grant_type"] == "refresh_token" and kw["data"]["refresh_token"] == "rft.old"
            return Resp({"access_token": "act.new", "refresh_token": "rft.new", "expires_in": 86400, "open_id": "o"})
        if u.endswith("/inbox/video/init/"):
            assert kw["headers"]["Authorization"] == "Bearer act.new"
            return ok({"publish_id": "p", "upload_url": "https://up/"})
        if m == "PUT":
            return Resp({}, 201)
        return ok({"status": "SEND_TO_USER_INBOX"})
    tf = tok_file(); d = json.load(open(tf)); d.update(access_token="act.old", refresh_token="rft.old", expires_at=1); json.dump(d, open(tf, "w"))
    TikTokUploader(creds_file(), tf, {}, session=Fake(router), sleep=lambda s: None).upload(VIDEO, "x")
    assert json.load(open(tf))["refresh_token"] == "rft.new"
    try:
        TikTokUploader(creds_file(), os.path.join(TMP, "nope.json"), {}, session=Fake(router)).upload(VIDEO, "x"); assert False
    except AuthError:
        pass
    print("ok tiktok error mapping + token refresh")


def ig_router(state):
    def router(m, u, kw):
        p = kw.get("params", {})
        if u.endswith("/content_publishing_limit"):
            return Resp({"data": [{"quota_usage": state.get("usage", 3), "config": {"quota_total": 100}}]})
        if u.endswith("/17841/media") and m == "POST":
            assert p["media_type"] == "REELS" and p["upload_type"] == "resumable" and p["caption"] == "cap\n\ndesc"
            return Resp({"id": "C1", "uri": "x"})
        if "rupload.facebook.com/ig-api-upload/v25.0/C1" in u:
            assert kw["headers"]["Authorization"] == "OAuth tokx" and kw["headers"]["offset"] == "0"
            assert kw["headers"]["file_size"] == str(os.path.getsize(VIDEO)) and len(kw["data"]) == os.path.getsize(VIDEO)
            return Resp({"success": True})
        if u.endswith("/C1"):
            state["polls"] = state.get("polls", 0) + 1
            return Resp({"status_code": state.get("final", "FINISHED") if state["polls"] > 1 else "IN_PROGRESS"})
        if u.endswith("/media_publish"):
            assert p["creation_id"] == "C1"
            return Resp({"id": "M9"})
        if u.endswith("/M9"):
            return Resp({"permalink": "https://www.instagram.com/reel/abc/"})
        raise AssertionError((m, u))
    return router


def ig_token():
    p = os.path.join(TMP, "ig%d.json" % len(os.listdir(TMP)))
    json.dump({"ig_user_id": "17841", "access_token": "tokx", "saved_at": __import__("time").time()}, open(p, "w"))
    return p


def test_instagram_flow():
    st = {}
    f = Fake(ig_router(st))
    url = InstagramUploader(ig_token(), session=f, sleep=lambda s: None).upload(VIDEO, "cap", "desc")
    assert url == "https://www.instagram.com/reel/abc/"
    order = [u.split("/", 3)[3] if "rupload" not in u else "rupload" for _, u in f.urls()]
    assert order.index("rupload") < max(i for i, o in enumerate(order) if o.endswith("media_publish"))   # upload before publish
    assert st["polls"] == 2                                                                                 # waited for FINISHED
    print("ok instagram create -> upload -> wait -> publish ->", url)


def test_instagram_errors():
    f = Fake(ig_router({"usage": 100}))
    try:
        InstagramUploader(ig_token(), session=f, sleep=lambda s: None).upload(VIDEO, "cap", "desc"); assert False
    except QuotaExceeded:
        pass
    assert not any(u.endswith("/media") for _, u in f.urls()), "must not start an upload at the cap"
    f = Fake(ig_router({"final": "ERROR"}))
    try:
        InstagramUploader(ig_token(), session=f, sleep=lambda s: None).upload(VIDEO, "cap", "desc"); assert False
    except RuntimeError as e:
        assert "ERROR" in str(e)
    assert not any(u.endswith("/media_publish") for _, u in f.urls()), "must not publish a failed container"
    bad = Fake(lambda m, u, kw: Resp({"error": {"message": "Invalid OAuth access token", "code": 190}}, 400))
    try:
        InstagramUploader(ig_token(), session=bad, sleep=lambda s: None).upload(VIDEO, "cap", "desc"); assert False
    except AuthError:
        pass
    print("ok instagram quota pre-check, failed processing, expired token")


def test_registry_and_scheduler_auth_pause():
    p = os.path.join(TMP, "accs.json")
    t = accts.add(p, "tiktok", "tt", options={"mode": "draft"})
    i = accts.add(p, "instagram", "ig")
    assert t.client_secrets == "tiktok_app.json"
    cfg = Config(); cfg.token_dir = os.path.join(TMP, "toks")
    assert type(get_uploader(t, cfg)).__name__ == "TikTokUploader" and type(get_uploader(i, cfg)).__name__ == "InstagramUploader"
    cfg.db_path = os.path.join(TMP, "s.db"); db = DB(cfg.db_path)
    for n in range(10):
        db.add_clip("s", VIDEO, 0, 30, score=float(n))
    class Expired:
        platform = "instagram"; calls = 0
        def upload(self, *a):
            Expired.calls += 1; raise AuthError("token expired")
    clock = [datetime(2026, 11, 25, 7)]
    def sleep(_):
        clock[0] += timedelta(seconds=30)
        if clock[0].hour >= 23: raise SystemExit
    try:
        run_posting(cfg, db, [i], {i.id: Expired()}, now_fn=lambda: clock[0], sleep_fn=sleep)
    except SystemExit:
        pass
    assert Expired.calls == 1, Expired.calls            # expired login: one try, pause, no clips burned
    assert db.stats()["posts"] == {}
    print("ok registry builds uploaders; auth error pauses account without burning clips")


# ---------------- X ----------------
from clipper.x import XUploader, build_caption, pkce_pair
import base64, hashlib


def x_creds(secret="cs"):
    p = os.path.join(TMP, "x_app%d.json" % len(os.listdir(TMP)))
    json.dump({"client_id": "cid", "client_secret": secret, "redirect_uri": "https://x/cb"}, open(p, "w"))
    return p


def fields(kw):
    return {k: v[1] for k, v in kw["files"].items()}


def x_router(state):
    def router(m, u, kw):
        assert kw.get("headers", {}).get("Authorization", "Bearer act.x") == "Bearer act.x"
        if u.endswith("/2/media/upload") and m == "POST":
            f = fields(kw); c = f["command"]
            state.setdefault("cmds", []).append(c)
            if c == "INIT":
                assert f["media_type"] == "video/mp4" and f["media_category"] == "tweet_video" and int(f["total_bytes"]) == os.path.getsize(VIDEO)
                return Resp({"data": {"id": "M1", "media_key": "13_M1"}})
            if c == "APPEND":
                assert f["media_id"] == "M1" and int(f["segment_index"]) == state.get("seg", 0)
                state["seg"] = state.get("seg", 0) + 1
                state["bytes"] = state.get("bytes", 0) + len(f["media"])
                return Resp({}, 204)
            if c == "FINALIZE":
                return Resp({"data": {"id": "M1", "processing_info": {"state": "pending", "check_after_secs": 1}}})
        if u.endswith("/2/media/upload") and m == "GET":
            assert kw["params"] == {"command": "STATUS", "media_id": "M1"}
            state["polls"] = state.get("polls", 0) + 1
            return Resp({"data": {"processing_info": {"state": "succeeded" if state["polls"] > 1 else "in_progress", "check_after_secs": 1}}})
        if u.endswith("/2/tweets"):
            state["tweet"] = kw["json"]
            return Resp({"data": {"id": "999", "text": kw["json"]["text"]}}, 201)
        raise AssertionError((m, u))
    return router


def test_x_flow():
    st = {}
    up = XUploader(x_creds(), tok_file(), {"chunk_bytes": 1024 * 1024}, session=Fake(x_router(st)), sleep=lambda s: None)
    url = up.upload(VIDEO, "Highlight #4", "watch https://example.com/x now www.foo.com ok")
    assert url == "https://x.com/i/status/999"
    assert st["cmds"] == ["INIT", "APPEND", "APPEND", "APPEND", "FINALIZE"], st["cmds"]       # 3MB in 1MB chunks
    assert st["bytes"] == os.path.getsize(VIDEO) and st["polls"] == 2
    assert st["tweet"]["media"] == {"media_ids": ["M1"]}
    assert "http" not in st["tweet"]["text"] and "www" not in st["tweet"]["text"]             # links cost ~13x, so stripped
    print("ok x chunked upload -> processing wait -> post ->", url)


def test_x_caption_and_pkce():
    assert len(build_caption("a" * 50, "word " * 100)) <= 280
    assert build_caption("hi", "see https://a.b/c", allow_links=True).endswith("https://a.b/c")
    assert build_caption("hi", "see https://a.b/c") == "hi\nsee"
    v, c = pkce_pair()
    assert c == base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).decode().rstrip("=") and 43 <= len(v) <= 128
    url = XUploader(x_creds(), tok_file()).auth_url("st", c)
    assert "code_challenge_method=S256" in url and "tweet.write" in url and "media.write" in url and "offline.access" in url
    print("ok x caption trimming/link stripping + PKCE")


def test_x_errors_and_refresh():
    def mk(status, body):
        def router(m, u, kw):
            if u.endswith("/2/media/upload"):
                return Resp(body, status)
            raise AssertionError(u)
        return router
    for status, body, exc in ((401, {"title": "Unauthorized"}, AuthError),
                              (402, {"title": "CreditsDepleted"}, QuotaExceeded),
                              (403, {"title": "UsageCapExceeded", "type": "https://x/usage-capped"}, QuotaExceeded),
                              (429, {}, RuntimeError),
                              (403, {"detail": "You are not allowed to create a Tweet with duplicate content."}, RuntimeError)):
        up = XUploader(x_creds(), tok_file(), session=Fake(mk(status, body)), sleep=lambda s: None)
        try:
            up.upload(VIDEO, "t"); assert False, status
        except Exception as e:
            assert type(e) is exc, (status, type(e), e)
    # failed processing must not post
    def router(m, u, kw):
        if u.endswith("/2/tweets"): raise AssertionError("posted despite failed processing")
        if m == "POST":
            c = fields(kw)["command"]
            if c == "INIT": return Resp({"data": {"id": "M1"}})
            if c == "FINALIZE": return Resp({"data": {"processing_info": {"state": "failed", "error": {"message": "bad codec"}}}})
        return Resp({}, 204)
    try:
        XUploader(x_creds(), tok_file(), session=Fake(router), sleep=lambda s: None).upload(VIDEO, "t"); assert False
    except RuntimeError as e:
        assert "processing failed" in str(e)
    # expired token: refresh with Basic auth, rotated refresh token saved, new token used
    inner = x_router({})
    def r2(m, u, kw):
        if u.endswith("/2/oauth2/token"):
            assert kw["auth"] == ("cid", "cs") and kw["data"]["grant_type"] == "refresh_token" and kw["data"]["refresh_token"] == "rt.old"
            return Resp({"access_token": "act.new", "refresh_token": "rt.new", "expires_in": 7200})
        assert kw["headers"]["Authorization"] == "Bearer act.new"
        return inner(m, u, dict(kw, headers={"Authorization": "Bearer act.x"}))
    tf = tok_file(); d = json.load(open(tf)); d.update(refresh_token="rt.old", expires_at=1); json.dump(d, open(tf, "w"))
    XUploader(x_creds(), tf, session=Fake(r2), sleep=lambda s: None).upload(VIDEO, "t")
    assert json.load(open(tf))["refresh_token"] == "rt.new"
    # public client (no secret) sends no Basic auth
    def r3(m, u, kw):
        assert "auth" not in kw
        return Resp({"access_token": "a", "refresh_token": "r", "expires_in": 7200})
    XUploader(x_creds(secret=""), tok_file(), session=Fake(r3)).exchange("code", "ver")
    print("ok x error mapping, no post on failed processing, token refresh")


def test_x_registry_default_title():
    p = os.path.join(TMP, "xacc.json")
    a = accts.add(p, "x", "main")
    assert a.client_secrets == "x_app.json"
    cfg = Config(); cfg.token_dir = os.path.join(TMP, "toks2")
    assert type(get_uploader(a, cfg)).__name__ == "XUploader"
    from clipper.scheduler import make_title
    assert make_title(a, {"id": 7, "source": "s", "score": 3.0}) == "Highlight #7"
    print("ok x registry + default title has no #Shorts")


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
    print("ALL PASSED")
