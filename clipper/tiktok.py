"""TikTok Content Posting API.

mode "draft" (default): video.upload scope. The clip lands in the creator's TikTok inbox and they tap Post
in the app. TikTok allows at most 5 pending drafts per 24h.
mode "direct": video.publish scope. Posts straight away, but TikTok forces unaudited apps to private
(privacy_level SELF_ONLY), and its Content Sharing Guidelines list "a utility tool to upload to accounts you
or your team manage" as NOT acceptable for the audit, so expect to stay private unless your use case qualifies.
"""
import getpass
import os
import secrets
import time
from urllib.parse import parse_qs, quote, unquote, urlparse

from .uploaders import (AuthError, QuotaExceeded, new_session, read_json, video_duration, write_private_json)

API = "https://open.tiktokapis.com"
QUOTA_CODES = {"spam_risk_too_many_posts", "reached_active_user_cap"}
AUTH_CODES = {"access_token_invalid", "scope_not_authorized", "spam_risk_user_banned_from_posting",
              "unaudited_client_can_only_post_to_private_accounts", "url_ownership_unverified"}
MB = 1024 * 1024


def plan_chunks(size):
    """TikTok chunking: one chunk up to 64MB, otherwise 32MB chunks with the remainder folded into the last."""
    if size <= 64 * MB:
        return size, 1
    chunk = 32 * MB
    return chunk, size // chunk


class TikTokUploader:
    platform = "tiktok"

    def __init__(self, creds_path, token_path, options=None, session=None, sleep=time.sleep, now=time.time):
        self.creds_path, self.token_path = creds_path, token_path
        self.opts = options or {}
        self.mode = self.opts.get("mode", "draft")
        if self.mode not in ("draft", "direct"):
            raise ValueError("tiktok mode must be 'draft' or 'direct'")
        self.s = session or new_session()
        self.sleep, self.now = sleep, now

    # ---- auth ----------------------------------------------------
    def _creds(self):
        if not os.path.exists(self.creds_path):
            raise AuthError("missing %s (client_key, client_secret, redirect_uri from developers.tiktok.com)" % self.creds_path)
        return read_json(self.creds_path)

    def save_credentials(self, client_key, client_secret, redirect_uri):
        if not (client_key and client_secret and redirect_uri):
            raise ValueError("client_key, client_secret and redirect_uri are all required")
        write_private_json(self.creds_path, {"client_key": client_key.strip(), "client_secret": client_secret.strip(),
                                             "redirect_uri": redirect_uri.strip()})

    def begin_auth(self):
        """Returns (login_url, ctx). Open the URL, approve, then pass the redirected URL to finish_auth."""
        c = self._creds()
        state = secrets.token_urlsafe(12)
        scope = "video.upload" if self.mode == "draft" else "video.publish"
        url = ("https://www.tiktok.com/v2/auth/authorize/?client_key=%s&response_type=code&scope=%s&redirect_uri=%s&state=%s"
               % (c["client_key"], quote(scope + ",user.info.basic"), quote(c["redirect_uri"], safe=""), state))
        return url, {"state": state}

    def finish_auth(self, pasted, ctx=None):
        pasted = pasted.strip()
        q = parse_qs(urlparse(pasted).query)
        if "error" in q:
            raise AuthError("TikTok said: %s" % q.get("error_description", q["error"])[0])
        if ctx and q.get("state", [ctx["state"]])[0] != ctx["state"]:
            raise AuthError("state mismatch; start the login again")
        code = q.get("code", [pasted])[0]
        self._token_request({"grant_type": "authorization_code", "code": unquote(code),
                             "redirect_uri": self._creds()["redirect_uri"]})

    def authorize(self):
        if not os.path.exists(self.creds_path):
            print("Create an app at developers.tiktok.com, add Login Kit + Content Posting API, register a redirect URI.")
            self.save_credentials(input("client_key: "), getpass.getpass("client_secret: "),
                                  input("redirect_uri (must match the registered one): "))
        url, ctx = self.begin_auth()
        print("\nOpen this URL, log in with the TikTok account to post to, and approve:\n\n" + url)
        self.finish_auth(input("\nAfter approving, paste the full URL you were redirected to (or just the code): "), ctx)
        print("signed in; token saved")

    def _token_request(self, extra):
        c = self._creds()
        r = self.s.request("POST", API + "/v2/oauth/token/", timeout=60,
                           data=dict(client_key=c["client_key"], client_secret=c["client_secret"], **extra))
        d = r.json()
        if "access_token" not in d:
            raise AuthError("token request failed: %s" % (d.get("error_description") or d.get("error") or d))
        tok = {"access_token": d["access_token"], "refresh_token": d.get("refresh_token"),
               "open_id": d.get("open_id"), "expires_at": self.now() + int(d.get("expires_in", 86400))}
        write_private_json(self.token_path, tok)
        return tok

    def _access(self):
        if not os.path.exists(self.token_path):
            raise AuthError("not signed in")
        tok = read_json(self.token_path)
        if tok["expires_at"] - 300 < self.now():           # access tokens last 24h; refresh before expiry
            if not tok.get("refresh_token"):
                raise AuthError("token expired and no refresh token")
            tok = self._token_request({"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]})
        return tok["access_token"]

    # ---- API plumbing --------------------------------------------
    def _call(self, path, body):
        r = self.s.request("POST", API + path, timeout=60, json=body,
                           headers={"Authorization": "Bearer " + self._access(),
                                    "Content-Type": "application/json; charset=UTF-8"})
        if r.status_code == 401:
            raise AuthError("401 from TikTok")
        d = r.json()
        err = d.get("error") or {}
        code = err.get("code", "ok")
        if code != "ok":
            msg = "%s: %s" % (code, err.get("message", ""))
            if code in QUOTA_CODES or "too_many_pending" in code:
                raise QuotaExceeded(msg)
            if code in AUTH_CODES:
                if code.startswith("unaudited"):
                    msg += " (your TikTok app is unaudited; use mode 'draft', or set the TikTok account private)"
                raise AuthError(msg)
            raise RuntimeError(msg)
        return d.get("data") or {}

    def _send(self, upload_url, path, size, chunk, total):
        with open(path, "rb") as f:
            for i in range(total):
                start = i * chunk
                end = size - 1 if i == total - 1 else start + chunk - 1
                f.seek(start)
                data = f.read(end - start + 1)
                r = self.s.request("PUT", upload_url, data=data, timeout=300, headers={
                    "Content-Type": "video/mp4", "Content-Length": str(len(data)),
                    "Content-Range": "bytes %d-%d/%d" % (start, end, size)})
                if r.status_code not in (200, 201, 206):
                    raise RuntimeError("TikTok chunk upload failed: HTTP %s" % r.status_code)

    def _wait(self, publish_id, done):
        for _ in range(24):
            st = self._call("/v2/post/publish/status/fetch/", {"publish_id": publish_id})
            if st.get("status") == "FAILED":
                raise RuntimeError("TikTok processing failed: %s" % st.get("fail_reason"))
            if st.get("status") in done:
                return st
            self.sleep(5)
        return None

    # ---- upload --------------------------------------------------
    def upload(self, path, title, description=""):
        size = os.path.getsize(path)
        chunk, total = plan_chunks(size)
        source = {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk, "total_chunk_count": total}
        if self.mode == "draft":
            init = self._call("/v2/post/publish/inbox/video/init/", {"source_info": source})
            done, tag = {"SEND_TO_USER_INBOX"}, "tiktok-draft"
        else:
            info = self._call("/v2/post/publish/creator_info/query/", {})
            limit = info.get("max_video_post_duration_sec")
            if limit and video_duration(path) > limit:
                raise RuntimeError("clip longer than this creator's %ss limit" % limit)
            privacy = self.opts.get("privacy_level", "SELF_ONLY")
            if info.get("privacy_level_options") and privacy not in info["privacy_level_options"]:
                raise RuntimeError("privacy_level %s not allowed for this creator (%s)" % (privacy, info["privacy_level_options"]))
            caption = (title + ("\n" + description if description else ""))[:2200]
            init = self._call("/v2/post/publish/video/init/", {
                "post_info": {"title": caption, "privacy_level": privacy,
                              "disable_duet": bool(info.get("duet_disabled", False)),
                              "disable_stitch": bool(info.get("stitch_disabled", False)),
                              "disable_comment": bool(info.get("comment_disabled", False))},
                "source_info": source})
            done, tag = {"PUBLISH_COMPLETE"}, "tiktok"
        pid = init["publish_id"]
        self._send(init["upload_url"], path, size, chunk, total)
        st = self._wait(pid, done)
        return "%s:%s%s" % (tag, pid, "" if st else "?unconfirmed")
