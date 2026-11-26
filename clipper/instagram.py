"""Instagram Reels through the Graph API content-publishing flow (Business/Creator account required):
create resumable container -> upload bytes to rupload.facebook.com -> wait for FINISHED -> media_publish.
Meta caps API publishing at 100 posts per account per rolling 24h."""
import getpass
import os
import time

from .uploaders import AuthError, QuotaExceeded, new_session, read_json, write_private_json

QUOTA_ERROR_CODES = {4, 17, 32, 613}       # app/user rate-limit family (best effort; the pre-check below is the main guard)


class InstagramUploader:
    platform = "instagram"

    def __init__(self, token_path, options=None, session=None, sleep=time.sleep):
        self.token_path = token_path
        o = options or {}
        self.version = o.get("graph_version", "v25.0")
        self.host = o.get("graph_host", "graph.facebook.com")
        self.share_to_feed = o.get("share_to_feed", True)
        self.s = session or new_session()
        self.sleep = sleep

    def save_token(self, ig_user_id, access_token):
        """Verify the token against Instagram, then save it. Returns the account's username."""
        ig_user_id, access_token = ig_user_id.strip(), access_token.strip()
        if not (ig_user_id and access_token):
            raise ValueError("Instagram user id and access token are both required")
        r = self.s.request("GET", self._url("/" + ig_user_id), timeout=60,
                           params={"fields": "username", "access_token": access_token})
        d = r.json()
        if "error" in d:
            raise AuthError(d["error"].get("message", "token rejected"))
        write_private_json(self.token_path, {"ig_user_id": ig_user_id, "access_token": access_token, "saved_at": time.time()})
        return d.get("username", "?")

    def authorize(self):
        print("In developers.facebook.com, create an app with Instagram content publishing for your Business/Creator")
        print("account, then generate a (long-lived) access token and note the Instagram user id.")
        name = self.save_token(input("Instagram user id: "), getpass.getpass("Access token: "))
        print("signed in as @%s; token saved" % name)

    def _tok(self):
        if not os.path.exists(self.token_path):
            raise AuthError("not signed in")
        t = read_json(self.token_path)
        if time.time() - t.get("saved_at", time.time()) > 50 * 86400:
            print("warning: Instagram token is >50 days old; long-lived tokens last 60 days, refresh it soon")
        return t

    def _url(self, path):
        return "https://%s/%s%s" % (self.host, self.version, path)

    def _check(self, r):
        d = r.json()
        if isinstance(d, dict) and "error" in d:
            e = d["error"]
            msg = "%s (code %s/%s)" % (e.get("message"), e.get("code"), e.get("error_subcode"))
            if e.get("code") == 190 or r.status_code == 401:
                raise AuthError(msg)
            if e.get("code") in QUOTA_ERROR_CODES or e.get("error_subcode") == 2207042:
                raise QuotaExceeded(msg)
            raise RuntimeError(msg)
        return d

    def _graph(self, method, path, tok, **kw):
        params = dict(kw.pop("params", {}), access_token=tok["access_token"])
        return self._check(self.s.request(method, self._url(path), timeout=120, params=params, **kw))

    def upload(self, path, title, description=""):
        tok = self._tok()
        uid = tok["ig_user_id"]
        try:                                            # don't start an upload we know Meta will refuse
            lim = self._graph("GET", "/%s/content_publishing_limit" % uid, tok, params={"fields": "quota_usage,config"})
            row = (lim.get("data") or [{}])[0]
            if row and row.get("quota_usage", 0) >= (row.get("config") or {}).get("quota_total", 100):
                raise QuotaExceeded("Instagram publishing limit reached for this account")
        except (AuthError, QuotaExceeded):
            raise
        except Exception:
            pass                                        # the limit check is best-effort

        caption = (title + ("\n\n" + description if description else ""))[:2200]
        c = self._graph("POST", "/%s/media" % uid, tok, params={
            "media_type": "REELS", "upload_type": "resumable", "caption": caption,
            "share_to_feed": "true" if self.share_to_feed else "false"})
        cid = c["id"]

        size = os.path.getsize(path)
        with open(path, "rb") as f:
            r = self.s.request("POST", "https://rupload.facebook.com/ig-api-upload/%s/%s" % (self.version, cid),
                               data=f, timeout=600,
                               headers={"Authorization": "OAuth " + tok["access_token"], "offset": "0",
                                        "file_size": str(size)})
        up = self._check(r)
        if up.get("success") is False:
            raise RuntimeError("Instagram upload rejected: %s" % up)

        status = None
        for _ in range(60):
            status = self._graph("GET", "/" + cid, tok, params={"fields": "status_code,status"})
            code = status.get("status_code")
            if code == "FINISHED":
                break
            if code in ("ERROR", "EXPIRED"):
                raise RuntimeError("Instagram processing %s: %s" % (code, status.get("status")))
            self.sleep(5)
        else:
            raise RuntimeError("Instagram still processing after 5 minutes (container %s); not publishing" % cid)

        pub = self._graph("POST", "/%s/media_publish" % uid, tok, params={"creation_id": cid})
        media_id = pub["id"]
        try:
            link = self._graph("GET", "/" + media_id, tok, params={"fields": "permalink"}).get("permalink")
        except Exception:
            link = None
        return link or "instagram:%s" % media_id
