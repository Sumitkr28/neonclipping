"""Facebook Page Reels wrapper for autopost (stdlib only).

Verified against Meta's Reels Publishing API docs (2026-11-22): start POST
/{page-id}/video_reels -> upload to rupload.facebook.com/video-upload/{ver}/{video-id}
(Authorization: OAuth <token>, offset, file_size) -> finish POST /{page-id}/video_reels with
video_id, video_state=SCHEDULED and scheduled_publish_time (unix seconds; must be more than
10 minutes and within 29 days from now). Needs pages_show_list, pages_read_engagement,
pages_manage_posts on a Page token. Uses the Page token and `page_id` in instagram.json.
"""
import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import autopost_instagram as ig

BASE = f"{ig.GRAPH}/{ig.API_VERSION}"
RUPLOAD = f"https://rupload.facebook.com/video-upload/{ig.API_VERSION}"
MIN_LEAD_MIN, MAX_LEAD_DAYS = 10, 29


class FacebookError(Exception):
    """`transient` errors (network, HTTP 5xx) say nothing about the clip."""

    def __init__(self, message, transient=False, code=None):
        super().__init__(message)
        self.transient, self.code = transient, code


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
        raise FacebookError(f"HTTP {e.code}: {msg}", transient=e.code >= 500 or e.code == 429,
                            code=code) from None
    except urllib.error.URLError as e:
        raise FacebookError(f"network error: {e.reason}", transient=True) from None


def _call(http, method, url, token, form=None, headers=None, data=None):
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"OAuth {token}")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        out = json.loads((http or _default_http)(req) or b"{}")
    except FacebookError as e:  # the token must never reach a log line
        raise FacebookError(str(e).replace(token, "***"), e.transient, e.code) from None
    except ValueError:
        raise FacebookError("Facebook sent an unreadable reply") from None
    if isinstance(out, dict) and "error" in out:
        msg = str(out["error"].get("message", "error")).replace(token, "***")
        raise FacebookError(msg, code=out["error"].get("code"))
    if isinstance(out, dict) and out.get("success") is False:
        raise FacebookError("Facebook answered success: false")
    return out


def _cfg(home):
    cfg = ig.load(home)
    if not cfg.get("access_token") or not cfg.get("page_id"):
        raise FacebookError("Facebook is not connected: the saved Instagram login has no Page id. Run "
                            "connect-instagram <token> again with pages_manage_posts granted",
                            code="no_page")
    return cfg["access_token"], str(cfg["page_id"])


def _too_close(publish_at, clock):
    if publish_at - clock() < timedelta(minutes=MIN_LEAD_MIN + 1):
        raise FacebookError("slot is less than 11 minutes away", code="too_close")


def schedule_reel(home: Path, path: Path, description: str, publish_at: datetime, http=None,
                  resume=None, on_progress=None, clock=None) -> str:
    """Upload the video and have Facebook publish it at publish_at; return the video_id.

    on_progress(video_id, phase) is called right after start ("started") and after the upload
    ("uploaded"): the caller saves it, and a retry passes it back as resume={"video_id", "phase"} so the
    same video is finished instead of a second one started. The lead time is checked against the clock
    right before start and right before finish (the upload can take minutes)."""
    clock = clock or (lambda: datetime.now(timezone.utc))
    tok, page = _cfg(home)
    _too_close(publish_at, clock)
    phase = (resume or {}).get("phase")
    if resume and phase in ("started", "uploaded"):
        vid = resume["video_id"]
    else:
        vid = str(_call(http, "POST", f"{BASE}/{page}/video_reels", tok, form={"upload_phase": "start"})["video_id"])
        phase = "started"
        if on_progress:
            on_progress(vid, phase)
    if phase == "started":
        body = Path(path).read_bytes()
        _call(http, "POST", f"{RUPLOAD}/{vid}", tok, data=body,
              headers={"offset": "0", "file_size": str(len(body)),
                       "Content-Type": "application/octet-stream"})
        if on_progress:
            on_progress(vid, "uploaded")
    _too_close(publish_at, clock)
    _call(http, "POST", f"{BASE}/{page}/video_reels", tok, form={
        "upload_phase": "finish", "video_id": vid, "video_state": "SCHEDULED",
        "scheduled_publish_time": str(int(publish_at.timestamp())), "description": description})
    return vid


def delete_video(home: Path, video_id: str, http=None) -> None:
    tok, _ = _cfg(home)
    _call(http, "DELETE", f"{BASE}/{video_id}", tok)


def _multipart(fields: dict, image: Path) -> tuple[bytes, str]:
    import uuid
    b = uuid.uuid4().hex
    out = b"".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                   for k, v in fields.items())
    out += (f'--{b}\r\nContent-Disposition: form-data; name="source"; filename="cover.jpg"\r\n'
            "Content-Type: image/jpeg\r\n\r\n").encode() + Path(image).read_bytes() + f"\r\n--{b}--\r\n".encode()
    return out, f"multipart/form-data; boundary={b}"


def set_thumbnail(home: Path, video_id: str, image: Path, http=None) -> None:
    """The Reel's cover (works while it is still scheduled; tested 2026-11-23)."""
    tok, _ = _cfg(home)
    body, ctype = _multipart({"is_preferred": "true"}, image)
    _call(http, "POST", f"{BASE}/{video_id}/thumbnails", tok, data=body, headers={"Content-Type": ctype})


def public_image_url(home: Path, image: Path, http=None) -> str:
    """A public CDN link to the image, for Instagram's cover_url (it only takes URLs): the image is
    stored as an unpublished Page photo, which never shows on the Page."""
    tok, page = _cfg(home)
    body, ctype = _multipart({"published": "false"}, image)
    pid = _call(http, "POST", f"{BASE}/{page}/photos", tok, data=body, headers={"Content-Type": ctype})["id"]
    images = _call(http, "GET", f"{BASE}/{pid}?fields=images", tok).get("images") or []
    if not images:
        raise FacebookError("Facebook stored the cover but returned no image link")
    return max(images, key=lambda i: i.get("height", 0))["source"]
