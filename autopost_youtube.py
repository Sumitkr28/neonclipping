"""YouTube Data API wrapper for autopost: connect, upload (scheduled private), status."""
import json
from datetime import datetime, timezone
from pathlib import Path

from google.auth.exceptions import RefreshError
from httplib2 import HttpLib2Error
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

# "youtube" (manage) is needed by videos.update: holding, re-slotting or skipping a scheduled Short.
# upload + readonly alone could upload but never un-schedule (HTTP 403 insufficient scopes).
SCOPES = ["https://www.googleapis.com/auth/youtube"]
RECONNECT_MSG = "Reconnect YouTube: python autopost.py connect-youtube"
QUOTA_REASONS = {"quotaExceeded", "uploadLimitExceeded"}


class QuotaExceeded(Exception):
    pass


class AuthError(Exception):
    pass


def _token_path(home: Path) -> Path:
    return Path(home) / "youtube_token.json"


def _save(home: Path, creds) -> None:
    _token_path(home).write_text(creds.to_json(), encoding="utf-8")


def connect(home: Path) -> str:
    flow = InstalledAppFlow.from_client_secrets_file(str(Path(home) / "client_secret.json"), SCOPES)
    creds = flow.run_local_server(port=0)
    _save(home, creds)
    svc = build("youtube", "v3", credentials=creds)
    resp = svc.channels().list(part="snippet", mine=True).execute()
    return resp["items"][0]["snippet"]["title"]


def service(home: Path):
    path = _token_path(home)
    if not path.exists():
        raise AuthError(RECONNECT_MSG)
    try:
        creds = Credentials.from_authorized_user_file(str(path), SCOPES)
        if not creds.valid:
            if creds.refresh_token:
                creds.refresh(Request())
                _save(home, creds)
            else:
                raise AuthError(RECONNECT_MSG)
    except (RefreshError, ValueError, KeyError, json.JSONDecodeError) as e:
        raise AuthError(RECONNECT_MSG) from e
    return build("youtube", "v3", credentials=creds)


def _reason(err: HttpError) -> str:
    try:
        return json.loads(err.content.decode("utf-8"))["error"]["errors"][0]["reason"]
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return ""


def upload(home: Path, path: Path, title: str, description: str, publish_at: datetime,
           tags: list[str], svc=None, category: str = "20", language: str = "en", synthetic: bool = False,
           audio_language: str = "", privacy: str = "private") -> str:
    """`synthetic`: YouTube's "altered or synthetic content" label, required for realistic AI video."""
    svc = svc or service(home)
    body = {
        "snippet": {"title": title, "description": description, "tags": tags,
                    "categoryId": category, "defaultLanguage": language, "defaultAudioLanguage": audio_language or language},
        "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False},
    }
    if publish_at is not None:  # None: stays private (a sample for the user to check first)
        body["status"]["publishAt"] = (publish_at.astimezone(timezone.utc).replace(microsecond=0)
                                       .strftime("%Y-%m-%dT%H:%M:%SZ"))
    if synthetic:
        body["status"]["containsSyntheticMedia"] = True
    media = MediaFileUpload(str(path), mimetype="video/mp4", chunksize=-1, resumable=True)
    try:
        req = svc.videos().insert(part="snippet,status", body=body, media_body=media)
        response, drops = None, 0
        while response is None:
            try:
                _, response = req.next_chunk(num_retries=3)
            except (OSError, HttpLib2Error):
                # Connection dropped mid-upload. Calling next_chunk() again on the SAME request asks
                # the server how much it has, and returns the video if it is complete: no duplicate.
                drops += 1
                if drops > 3:
                    raise
    except HttpError as e:
        if _reason(e) in QUOTA_REASONS:
            raise QuotaExceeded(str(e)) from e
        raise
    return response["id"]


def set_schedule(home: Path, video_id: str, publish_at: datetime | None, svc=None, synthetic: bool = False) -> None:
    """Re-slot (or, with None, hold) an uploaded video without re-uploading it."""
    svc = svc or service(home)
    status = {"privacyStatus": "private", "selfDeclaredMadeForKids": False,
              "embeddable": True, "publicStatsViewable": True}  # 27 Dec: left out, an update turns them off
    if synthetic:
        status["containsSyntheticMedia"] = True
    if publish_at is not None:
        status["publishAt"] = (publish_at.astimezone(timezone.utc).replace(microsecond=0)
                               .strftime("%Y-%m-%dT%H:%M:%SZ"))
    svc.videos().update(part="status", body={"id": video_id, "status": status}).execute()


def delete_video(home: Path, video_id: str, svc=None) -> None:
    """Only ever called through autopost.delete_own_upload, which refuses any video autopost did not upload."""
    (svc or service(home)).videos().delete(id=video_id).execute()


def set_thumbnail(home: Path, video_id: str, image: Path, svc=None) -> None:
    """Custom cover (JPEG, 9:16 works for Shorts; ~50 quota units). Shown on the channel page, search and
    subscriptions, not in the swipe feed. Best after processing has finished."""
    (svc or service(home)).thumbnails().set(
        videoId=video_id, media_body=MediaFileUpload(str(image), mimetype="image/jpeg")).execute()


def thumbnail_urls(home: Path, video_ids: list[str], svc=None) -> dict[str, str]:
    """{video_id: URL of its current vertical (Shorts) thumbnail}; the URL changes when the thumbnail does."""
    svc, out = svc or service(home), {}
    for i in range(0, len(video_ids), 50):
        for item in svc.videos().list(part="snippet", id=",".join(video_ids[i:i + 50])).execute().get("items", []):
            th = item["snippet"].get("thumbnails") or {}
            best = th.get("shortsAspectRatio") or th.get("maxres") or th.get("high") or {}
            if best.get("url"):
                out[item["id"]] = best["url"]
    return out


def read_status(home: Path, video_id: str, svc=None) -> dict:
    svc = svc or service(home)
    return svc.videos().list(part="status", id=video_id).execute()["items"][0]["status"]


def is_locked(status: dict) -> bool:
    return "publishAt" not in status or status.get("uploadStatus") in ("rejected", "failed")


def channel_titles(home: Path, svc=None, limit: int = 500) -> list[str]:
    """Every video title on this login's channel, newest first (1 quota unit per 50)."""
    svc = svc or service(home)
    up = svc.channels().list(part="contentDetails", mine=True).execute()["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
    titles, tok = [], None
    while len(titles) < limit:
        r = svc.playlistItems().list(part="snippet", playlistId=up, maxResults=50, pageToken=tok).execute()
        titles += [i["snippet"]["title"] for i in r.get("items", [])]
        tok = r.get("nextPageToken")
        if not tok:
            break
    return titles[:limit]


def top_shorts(home: Path, query: str, after_iso: str, svc=None) -> list[dict]:
    """The most-viewed US Shorts for `query` since `after_iso`: search.list (100 units) + videos.list (1)."""
    svc = svc or service(home)
    found = svc.search().list(part="id", q=query, type="video", videoDuration="short", order="viewCount",
                              publishedAfter=after_iso, regionCode="US", maxResults=50).execute()
    ids = [i["id"]["videoId"] for i in found.get("items", []) if i.get("id", {}).get("videoId")]
    if not ids:
        return []
    items = svc.videos().list(part="snippet,statistics", id=",".join(ids)).execute().get("items", [])
    return [{"title": i["snippet"].get("title", ""), "description": i["snippet"].get("description", ""),
             "views": int(i.get("statistics", {}).get("viewCount", 0))} for i in items]
