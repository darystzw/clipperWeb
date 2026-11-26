"""Uploaders go through each platform's OFFICIAL API. No browser automation."""
import json
import os
import subprocess


class QuotaExceeded(Exception):
    """Platform daily cap / quota reached: pause this account until tomorrow."""


class AuthError(Exception):
    """Login/permission problem: pause this account until the user fixes it (clipper accounts auth ID)."""


_NET_NAMES = {"ConnectionError", "Timeout", "ReadTimeout", "ConnectTimeout", "ChunkedEncodingError", "SSLError", "ProxyError",
              "IncompleteRead", "RemoteDisconnected", "TransportError", "ConnectionResetError", "ConnectionAbortedError",
              "ProtocolError", "ServerNotFoundError"}


def is_network_error(e):
    """True for dropped connections / timeouts / DNS failures (retry later), not for rejected requests."""
    import socket
    if isinstance(e, (ConnectionError, TimeoutError, socket.timeout, socket.gaierror)):
        return True
    return any(c.__name__ in _NET_NAMES for c in type(e).__mro__)


def read_json(path):
    with open(path) as f:
        return json.load(f)


def write_private_json(path, obj):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as f:
        json.dump(obj, f, indent=2)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def new_session():
    import requests
    return requests.Session()


def video_duration(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                          "default=nw=1:nk=1", path], capture_output=True, text=True).stdout.strip()
    return float(out or 0)


class DryRunUploader:
    platform = "dryrun"

    def authorize(self):
        print("dry-run accounts need no login")

    def upload(self, path, title, description=""):
        print("[dry-run] would upload %s as %r" % (path, title))
        return "dryrun://" + os.path.basename(path)


class YouTubeUploader:
    """YouTube Data API v3. Create an OAuth client in Google Cloud Console, save it as client_secret.json.
    The default quota (10,000 units, ~100 per upload) is the real daily ceiling; check your project's quota page."""
    platform = "youtube"
    SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]

    def __init__(self, client_secrets="client_secret.json", token="token.json"):
        self.client_secrets, self.token, self._svc = client_secrets, token, None

    def authorize(self):
        self._service()

    def save_client_secrets(self, text):
        data = json.loads(text)
        if not isinstance(data, dict) or not ("installed" in data or "web" in data):
            raise ValueError("this doesn't look like a Google OAuth client file (create a 'Desktop app' client and download its JSON)")
        write_private_json(self.client_secrets, data)

    def _service(self):
        if self._svc:
            return self._svc
        from google.oauth2.credentials import Credentials
        from google.auth.transport.requests import Request
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build
        creds = None
        if os.path.exists(self.token):
            creds = Credentials.from_authorized_user_file(self.token, self.SCOPES)
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            else:
                creds = InstalledAppFlow.from_client_secrets_file(self.client_secrets, self.SCOPES).run_local_server(port=0)
            with open(self.token, "w") as f:
                f.write(creds.to_json())
        self._svc = build("youtube", "v3", credentials=creds)
        return self._svc

    def upload(self, path, title, description=""):
        from googleapiclient.errors import HttpError
        from googleapiclient.http import MediaFileUpload
        body = {"snippet": {"title": title[:100], "description": description, "categoryId": "20"},
                "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False}}
        try:
            req = self._service().videos().insert(
                part="snippet,status", body=body, media_body=MediaFileUpload(path, resumable=True))
            resp = None
            while resp is None:
                _, resp = req.next_chunk(num_retries=5)
            return "https://youtube.com/shorts/" + resp["id"]
        except HttpError as e:
            if e.resp.status == 403 and b"uota" in e.content:
                raise QuotaExceeded(str(e))
            raise


def token_path(acc, cfg):
    return acc.token or os.path.join(cfg.token_dir, acc.id + ".token.json")


def get_uploader(acc, cfg, session=None):
    """Build the uploader for an account. Each account has its own token file."""
    token = token_path(acc, cfg)
    opts = acc.options or {}
    if acc.platform == "dryrun":
        return DryRunUploader()
    if acc.platform == "youtube":
        os.makedirs(os.path.dirname(token) or ".", exist_ok=True)
        return YouTubeUploader(acc.client_secrets, token)
    if acc.platform == "tiktok":
        from .tiktok import TikTokUploader
        return TikTokUploader(acc.client_secrets, token, opts, session=session)
    if acc.platform == "x":
        from .x import XUploader
        return XUploader(acc.client_secrets, token, opts, session=session)
    if acc.platform == "instagram":
        from .instagram import InstagramUploader
        return InstagramUploader(token, opts, session=session)
    raise ValueError("no uploader for platform %r" % acc.platform)
