"""Instagram Reels wrapper for autopost (stdlib only).

Verified against Meta's docs (2026-11-21): resumable Reels upload "is available
only for apps that have implemented Facebook Login for Business", and the docs
list only graph.facebook.com / rupload.facebook.com. So GRAPH is
graph.facebook.com, NOT graph.instagram.com.

Flow: the user supplies a long-lived Facebook USER token (Graph API Explorer with
instagram_basic, instagram_content_publish, instagram_manage_insights,
pages_show_list, pages_read_engagement, pages_manage_posts, business_management;
pages_manage_posts is what lets the same token post Facebook Page Reels; extended in
the Access Token Debugger). connect() looks up /me/accounts, picks the first Page with a linked
Instagram professional account, and stores that Page's token (which does not
expire when derived from a long-lived user token) plus the IG user id.
"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API_VERSION = "v26.0"  # latest per developers.facebook.com/docs/graph-api/changelog/versions
GRAPH = "https://graph.facebook.com"
RUPLOAD = "https://rupload.facebook.com/ig-api-upload"
POLLS, POLL_EVERY = 60, 10


class InstagramError(Exception):
    """`code` is Meta's error code (190 = token invalid), `status` the HTTP status,
    `network` marks a connection failure. `transient` errors say nothing about the clip."""

    def __init__(self, message, code=None, status=None, network=False):
        super().__init__(message)
        self.code, self.status, self.network = code, status, network

    @property
    def transient(self) -> bool:
        return self.network or (self.status or 0) >= 500


def _default_http(req):
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        code = None
        try:
            err = json.loads(raw)["error"]
            msg, code = err["message"], err.get("code")
        except (ValueError, KeyError, TypeError):
            msg = raw[:300]
        raise InstagramError(f"HTTP {e.code}: {msg}", code=code, status=e.code) from None
    except urllib.error.URLError as e:
        raise InstagramError(f"network error: {e.reason}", network=True) from None


def _iso(dt):
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def load(home: Path) -> dict:
    p = Path(home) / "instagram.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def save(home: Path, cfg: dict) -> None:
    p = Path(home) / "instagram.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def _call(http, method, url, token=None, form=None, headers=None, data=None):
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
    req = urllib.request.Request(url, data=data, method=method)
    if token:
        req.add_header("Authorization", f"OAuth {token}")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    secrets = [t for t in [token, *urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
                           .get("access_token", [])] if t]

    def scrub(text):  # a token must never reach a log line
        for t in secrets:
            text = text.replace(t, "***")
        return text
    try:
        out = json.loads((http or _default_http)(req) or b"{}")
    except InstagramError as e:
        raise InstagramError(scrub(str(e)), code=e.code, status=e.status, network=e.network) from None
    if isinstance(out, dict) and "error" in out:
        raise InstagramError(scrub(str(out["error"].get("message", out["error"]))),
                             code=out["error"].get("code"))
    return out


def connect(home: Path, token: str, http=None) -> str:
    fields = "id,name,access_token,instagram_business_account{id,username}"
    q = urllib.parse.urlencode({"fields": fields, "access_token": token})
    pages = _call(http, "GET", f"{GRAPH}/{API_VERSION}/me/accounts?{q}").get("data", [])
    for page in pages:
        acct = page.get("instagram_business_account")
        if acct:
            save(home, {"access_token": page["access_token"], "user_token": token,
                        "user_id": str(acct["id"]), "page_id": str(page.get("id", "")), "username": acct["username"],
                        "page_name": page.get("name", ""),
                        "obtained_at": _iso(datetime.now(timezone.utc))})
            return acct["username"]
    raise InstagramError(
        "No Instagram professional account is linked to your Facebook Pages. "
        "Link it in the Instagram app: Settings > Account type and tools, then connect again.")


def refresh_if_needed(home: Path, now: datetime, http=None) -> bool:
    """No-op. A Page token derived from a long-lived user token does not expire
    under Facebook Login, so there is nothing to refresh. An expired or revoked
    token surfaces as InstagramError from post_reel and the user reconnects."""
    return False


IG_MAX_HEIGHT = 1280


def _small_copy(path: Path) -> Path | None:
    """A 720x1280 / 30 fps copy next to the clip (D:, never C:), or None to send the file as it is.
    Meta's upload server answers ProcessingFailedError for 1080x1920 Reels longer than ~30 s (tested:
    1080p 30 s ok, 45/60 s fail even at 35 MB or 30 fps; 720p 60 s ok), and the container never finishes."""
    import subprocess
    try:
        h = int(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                "stream=height", "-of", "csv=p=0", str(path)],
                               capture_output=True, text=True, timeout=60).stdout.strip() or 0)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None  # not a readable video: send it unchanged and let Meta judge it
    if h <= IG_MAX_HEIGHT:
        return None
    out = path.with_name(path.stem + "-ig.mp4")
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(path), "-vf", "scale=-2:1280", "-r", "30",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-maxrate", "4M", "-bufsize", "8M",
                        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-ar", "48000",
                        "-movflags", "+faststart", str(out)], capture_output=True, text=True, timeout=900)
    if r.returncode or not out.exists():
        out.unlink(missing_ok=True)
        raise InstagramError(f"could not make the 720p Instagram copy: {r.stderr[-200:]}")
    return out


def prepare_reel(home: Path, path: Path, caption: str, http=None, sleep=time.sleep, cover_url: str = "") -> str:
    """Create the container, upload the video, wait for FINISHED; return the container id
    without publishing (the cloud bot publishes it at its slot)."""
    cfg = load(home)
    tok, uid = cfg["access_token"], cfg["user_id"]
    base = f"{GRAPH}/{API_VERSION}"
    form = {"media_type": "REELS", "upload_type": "resumable", "caption": caption}
    if cover_url:  # a public image link; works with resumable uploads (tested 2026-11-23)
        form["cover_url"] = cover_url
    cid = _call(http, "POST", f"{base}/{uid}/media", tok, form=form)["id"]
    small = _small_copy(Path(path))
    try:
        body = (small or Path(path)).read_bytes()
    finally:
        if small:
            small.unlink(missing_ok=True)
    _call(http, "POST", f"{RUPLOAD}/{API_VERSION}/{cid}", tok, data=body,
          headers={"offset": "0", "file_size": str(len(body))})
    for _ in range(POLLS):
        st = _call(http, "GET", f"{base}/{cid}?fields=status_code", tok).get("status_code")
        if st == "FINISHED":
            break
        if st == "ERROR":
            raise InstagramError(f"Instagram processing failed for container {cid}")
        sleep(POLL_EVERY)
    else:
        raise InstagramError(f"Instagram processing timed out for container {cid}")
    return cid


def post_reel(home: Path, path: Path, caption: str, http=None, sleep=time.sleep):
    cid = prepare_reel(home, path, caption, http, sleep)
    cfg = load(home)
    tok, uid = cfg["access_token"], cfg["user_id"]
    base = f"{GRAPH}/{API_VERSION}"
    try:
        mid = _call(http, "POST", f"{base}/{uid}/media_publish", tok,
                    form={"creation_id": cid})["id"]
    except Exception:
        # The reply may have been lost after Meta published: never post the same reel twice.
        try:
            st = _call(http, "GET", f"{base}/{cid}?fields=status_code", tok).get("status_code")
        except Exception:
            st = None
        if st == "PUBLISHED":
            return cid, ""
        raise
    try:  # the reel is already public: a failed permalink lookup must not look like a failed post
        link = _call(http, "GET", f"{base}/{mid}?fields=permalink", tok)["permalink"]
    except Exception:
        link = ""
    return mid, link
