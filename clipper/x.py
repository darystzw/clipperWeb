"""X (Twitter) API v2: chunked video upload (INIT/APPEND/FINALIZE/STATUS) then POST /2/tweets.

Cost note: X's API is pay-per-use (no free tier for new developers). Creating a post is billed per request, and a
post containing a URL costs ~13x more, so URLs are stripped from captions unless options.allow_links is true.
Standard accounts are limited to 280 characters, so captions are trimmed to options.max_chars (default 280).
"""
import base64
import getpass
import hashlib
import os
import re
import secrets
import time
from urllib.parse import parse_qs, quote, unquote, urlparse

from .uploaders import AuthError, QuotaExceeded, new_session, read_json, write_private_json

API = "https://api.x.com"
SCOPES = "media.write users.read tweet.read tweet.write offline.access"
URL_RE = re.compile(r"(https?://\S+|www\.\S+)", re.I)


def pkce_pair():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def build_caption(title, description, max_chars=280, allow_links=False):
    text = title + ("\n" + description if description else "")
    if not allow_links:
        text = URL_RE.sub("", text)
    text = re.sub(r"[ \t]+", " ", text).strip()
    if len(text) > max_chars:
        cut = text[:max_chars]
        text = (cut.rsplit(" ", 1)[0] if " " in cut[max_chars // 2:] else cut).rstrip()
    return text


class XUploader:
    platform = "x"

    def __init__(self, creds_path, token_path, options=None, session=None, sleep=time.sleep, now=time.time):
        o = options or {}
        self.creds_path, self.token_path = creds_path, token_path
        self.max_chars = int(o.get("max_chars", 280))
        self.allow_links = bool(o.get("allow_links", False))
        self.chunk = int(o.get("chunk_bytes", 4 * 1024 * 1024))
        self.s = session or new_session()
        self.sleep, self.now = sleep, now

    # ---- auth (OAuth 2.0 authorization code + PKCE) --------------
    def _creds(self):
        if not os.path.exists(self.creds_path):
            raise AuthError("missing %s (client_id [+ client_secret], redirect_uri from developer.x.com)" % self.creds_path)
        return read_json(self.creds_path)

    def auth_url(self, state, challenge):
        c = self._creds()
        return ("https://x.com/i/oauth2/authorize?response_type=code&client_id=%s&redirect_uri=%s&scope=%s"
                "&state=%s&code_challenge=%s&code_challenge_method=S256"
                % (c["client_id"], quote(c["redirect_uri"], safe=""), quote(SCOPES), state, challenge))

    def save_credentials(self, client_id, client_secret, redirect_uri):
        if not (client_id and redirect_uri):
            raise ValueError("client_id and redirect_uri are required (client_secret is optional for public clients)")
        write_private_json(self.creds_path, {"client_id": client_id.strip(), "client_secret": (client_secret or "").strip(),
                                             "redirect_uri": redirect_uri.strip()})

    def begin_auth(self):
        verifier, challenge = pkce_pair()
        state = secrets.token_urlsafe(12)
        return self.auth_url(state, challenge), {"state": state, "verifier": verifier}

    def finish_auth(self, pasted, ctx):
        q = parse_qs(urlparse(pasted.strip()).query)
        if "error" in q:
            raise AuthError("X said: %s" % q.get("error_description", q["error"])[0])
        if q.get("state", [ctx["state"]])[0] != ctx["state"]:
            raise AuthError("state mismatch; start the login again")
        code = q.get("code", [pasted.strip()])[0]
        self.exchange(unquote(code), ctx["verifier"])

    def authorize(self):
        if not os.path.exists(self.creds_path):
            print("In developer.x.com: create an app, enable OAuth 2.0 (user auth) with read+write, add a redirect URI,")
            print("and add credits (the X API is pay-per-use).")
            self.save_credentials(input("client_id: "), getpass.getpass("client_secret (blank for a public client): "),
                                  input("redirect_uri (must match the registered one): "))
        url, ctx = self.begin_auth()
        print("\nOpen this URL, log in with the X account to post to, and approve:\n\n" + url)
        self.finish_auth(input("\nPaste the full URL you were redirected to: "), ctx)
        print("signed in; token saved")

    def _token_post(self, data):
        c = self._creds()
        kw = {"data": dict(data, client_id=c["client_id"]), "timeout": 60}
        if c.get("client_secret"):
            kw["auth"] = (c["client_id"], c["client_secret"])       # confidential clients use HTTP Basic here
        d = self.s.request("POST", API + "/2/oauth2/token", **kw).json()
        if "access_token" not in d:
            raise AuthError("token request failed: %s" % (d.get("error_description") or d.get("error") or d))
        tok = {"access_token": d["access_token"], "refresh_token": d.get("refresh_token"),
               "expires_at": self.now() + int(d.get("expires_in", 7200))}
        write_private_json(self.token_path, tok)
        return tok

    def exchange(self, code, verifier):
        return self._token_post({"grant_type": "authorization_code", "code": code,
                                 "redirect_uri": self._creds()["redirect_uri"], "code_verifier": verifier})

    def _access(self):
        if not os.path.exists(self.token_path):
            raise AuthError("not signed in")
        tok = read_json(self.token_path)
        if tok["expires_at"] - 300 < self.now():                    # access tokens last 2h; refresh tokens rotate
            if not tok.get("refresh_token"):
                raise AuthError("token expired and no refresh token (was offline.access granted?)")
            tok = self._token_post({"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]})
        return tok["access_token"]

    # ---- API plumbing --------------------------------------------
    def _check(self, r):
        try:
            d = r.json()
        except ValueError:
            d = {}
        if r.status_code == 401:
            raise AuthError("401 from X: %s" % (d.get("detail") or d.get("title") or "unauthorized"))
        blob = (str(d.get("title", "")) + str(d.get("type", ""))).lower()
        if r.status_code == 402 or "creditsdepleted" in blob or "usagecapexceeded" in blob:
            raise QuotaExceeded("X API credits/usage cap reached: add credits in the X Developer Console")
        if r.status_code == 429:
            raise RuntimeError("X rate limit hit (15-minute window); will retry later")
        if r.status_code >= 400:
            raise RuntimeError("X API %s: %s" % (r.status_code, d.get("detail") or d.get("title") or d))
        return d

    def _media(self, method, token, fields=None, params=None):
        kw = {"headers": {"Authorization": "Bearer " + token}, "timeout": 300}
        if params:
            kw["params"] = params
        if fields:
            kw["files"] = {k: (None, str(v)) if k != "media" else ("chunk", v, "application/octet-stream")
                           for k, v in fields.items()}
        return self._check(self.s.request(method, API + "/2/media/upload", **kw))

    # ---- upload --------------------------------------------------
    def upload(self, path, title, description=""):
        token = self._access()
        size = os.path.getsize(path)
        text = build_caption(title, description, self.max_chars, self.allow_links)

        init = self._media("POST", token, {"command": "INIT", "media_type": "video/mp4", "total_bytes": size,
                                           "media_category": "tweet_video"})
        mid = (init.get("data") or init)["id"]

        with open(path, "rb") as f:
            i = 0
            while True:
                chunk = f.read(self.chunk)
                if not chunk:
                    break
                self._media("POST", token, {"command": "APPEND", "media_id": mid, "segment_index": i, "media": chunk})
                i += 1

        fin = self._media("POST", token, {"command": "FINALIZE", "media_id": mid})
        info = (fin.get("data") or {}).get("processing_info")
        for _ in range(60):
            if not info or info.get("state") == "succeeded":
                break
            if info.get("state") == "failed":
                raise RuntimeError("X video processing failed: %s" % (info.get("error") or info))
            self.sleep(max(int(info.get("check_after_secs", 5)), 1))
            st = self._media("GET", token, params={"command": "STATUS", "media_id": mid})
            info = (st.get("data") or {}).get("processing_info")
        else:
            raise RuntimeError("X still processing the video after 5 minutes; not posting (media %s)" % mid)

        r = self.s.request("POST", API + "/2/tweets", timeout=60, json={"text": text, "media": {"media_ids": [mid]}},
                           headers={"Authorization": "Bearer " + token})
        d = self._check(r)
        return "https://x.com/i/status/%s" % d["data"]["id"]
