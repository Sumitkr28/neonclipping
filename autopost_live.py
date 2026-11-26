"""Live streams for autopost (user's choice): /live <link> starts watching, /livenow clips the last 45 s,
/livestop (or the stream ending) stops and turns everything recorded into clips with the full pipeline.

NeonClipping records the stream and cuts a clip around every chat spike (live_session.py). This module adds
what autopost needs around it: the user's layout (webcam found from a 12 s sample), the job record so the
clips are titled, scheduled and posted like any other, a snapshot file so clips survive an app restart, and
the final build from the whole recording.
"""
import re
import shutil
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

SAMPLE_SECONDS = 12
BEFORE, AFTER = 30, 15  # 45 s clips around each chat spike (user, 24 Nov: all clips 45 s)


def stream_sample(url: str, out: Path, run=subprocess.run, seconds: int = SAMPLE_SECONDS) -> bool:
    """A few seconds of the live stream as an mp4 (to find the webcam); False when it cannot be read."""
    r = run([sys.executable, "-m", "streamlink", "--stream-url", url, "best"], capture_output=True, text=True, timeout=60)
    hls = (r.stdout or "").strip().splitlines()[-1:] if r.returncode == 0 else []
    if not hls or not hls[0].startswith("http"):
        return False
    r = run(["ffmpeg", "-y", "-v", "error", "-t", str(seconds), "-i", hls[0], "-c", "copy", str(out)],
            capture_output=True, text=True, timeout=120)
    return r.returncode == 0 and out.exists() and out.stat().st_size > 50_000


def who(url: str, info=None) -> tuple[str, str]:
    """(channel name for the credit, @handle or '') from the link; YouTube asks `info` (one lookup)."""
    m = re.search(r"(twitch\.tv|kick\.com)/([A-Za-z0-9_]+)", url)
    if m:
        return f"{m.group(1)}/{m.group(2)}", ""
    if info:
        try:
            title, channel, _ = info(url)
            import autopost
            return channel, autopost.source_handle(url)
        except Exception:
            pass
    return "", ""


def start(url: str, state: dict, config: dict, neon, data: Path, sample=stream_sample, info=None) -> str:
    """Start watching; returns the live id. The clips job is recorded at once so they post like any other."""
    if (state.get("live") or {}).get("id"):
        raise RuntimeError("A live stream is already being watched: /livestop it first")
    neon.ensure_running()
    m = config["make"]
    layout, cam, game = config.get("layout_no_facecam", "fill"), None, None
    sid = uuid.uuid4().hex
    try:
        if sample(url, data / f"{sid}.mp4"):
            fc = neon.detect(sid)
            if fc.get("found") and fc.get("confidence", 0) >= 0.5:
                layout, cam, game = config.get("layout_facecam", "bottom"), fc["cam"], fc["game"]
    except Exception:
        pass  # no webcam info: the no-webcam layout works for any stream
    finally:
        for f in data.glob(f"{sid}*"):
            f.unlink(missing_ok=True) if f.is_file() else shutil.rmtree(f, ignore_errors=True)
    channel, handle = who(url, info)
    body = {"url": url, "layout": layout, "caption_style": m.get("caption_style"), "language": m.get("language"),
            "hook_mode": "ai", "hook_style": m.get("hook_style"), "hook_duration": m.get("hook_duration"),
            "before": BEFORE, "after": AFTER}
    if cam and game:
        body.update(cam=cam, game=game)
    if config.get("credit_on_screen") and channel:
        body["credit"] = f"Clip: {channel}"[:46]
    lid = neon.live_start({k: v for k, v in body.items() if v is not None})
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state["live"] = {"id": lid, "url": url, "started": now, "layout": layout, "cam": cam, "game": game,
                     "channel": channel, "handle": handle}
    state["jobs"][lid] = {"url": url, "title": f"LIVE {channel or url}", "channel": channel, "video_id": "",
                          "added": now, "approved": not config["review"], "layout": layout, "live": True,
                          **({"handle": handle} if handle else {})}
    return lid


def snapshot(lid: str, live_state: dict, data: Path) -> int:
    """Write the session's finished clips as a NeonClipping job file, so autopost sees and keeps them."""
    import json
    clips = [c for c in live_state.get("clips") or [] if c.get("file") and (data / f"{c['file']}.mp4").exists()]
    (data / f"{lid}.state.json").write_text(json.dumps({"id": lid, "status": "done", "live": True, "clips": clips}),
                                            encoding="utf-8")
    return len(clips)


def build_recording(state: dict, config: dict, neon, data: Path, run=subprocess.run) -> str | None:
    """Everything recorded -> one source video -> NeonClipping's full moment finder. Returns the job id."""
    live = state.get("live") or {}
    folder = data / f"live_{live.get('id')}"
    rec = folder / "recording.ts"
    if not rec.exists() or rec.stat().st_size < 5_000_000:
        return None
    sid = uuid.uuid4().hex
    src = data / f"{sid}.mp4"
    r = run(["ffmpeg", "-y", "-v", "error", "-i", str(rec), "-c", "copy", "-bsf:a", "aac_adtstoasc",
             "-movflags", "+faststart", str(src)], capture_output=True, text=True, timeout=3600)
    if r.returncode or not src.exists():
        raise RuntimeError(f"could not turn the recording into a video: {(r.stderr or '')[-150:]}")
    shutil.rmtree(folder, ignore_errors=True)  # the .ts is as big as the video: keep only the mp4
    minutes = max(1, int(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                         str(src)], capture_output=True, text=True).stdout.strip().split(".")[0] or 60) // 60)
    body = {**config["make"], "id": sid, "layout": live.get("layout") or "fill",
            "count": max(config["make"].get("count", 3), min(8, minutes // 15))}
    if live.get("cam") and live.get("game"):
        body.update(cam=live["cam"], game=live["game"])
    if config.get("credit_on_screen") and live.get("channel"):
        body["credit"] = f"Clip: {live['channel']}"[:46]
    job = neon.make(body)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state["jobs"][job] = {"url": live.get("url", ""), "title": f"{live.get('channel') or 'Live'} stream recording",
                          "channel": live.get("channel", ""), "video_id": "", "added": now,
                          "approved": not config["review"], "layout": body["layout"],
                          **({"handle": live["handle"]} if live.get("handle") else {})}
    return job


def step(state: dict, config: dict, neon, data: Path, log, stop: bool = False, build=build_recording) -> str:
    """Each run while watching (and on /livestop): save the clips made so far; when the stream ended or the
    user stopped, build the full recording and finish. Returns a short status line."""
    live = state.get("live") or {}
    lid = live.get("id")
    if not lid:
        return "No live stream is being watched."
    try:
        if stop:
            neon.live_stop(lid)
        st = neon.live(lid)
    except Exception as e:  # 404: NeonClipping restarted, the session is gone; what was saved stays
        log(f"Live session {lid} unreachable: {e!r}")
        st = {"status": "lost", "clips": []}
    n = snapshot(lid, st, data) if st.get("clips") else 0
    if st.get("status") in ("starting", "recording") and not stop:
        live["clips_so_far"] = n  # the bot's "what are you doing?"
        return f"🔴 Watching: {n} clips so far."
    job = None
    try:
        job = build(state, config, neon, data)
    except Exception as e:
        log(f"Live recording not built: {e!r}")
    state["live"] = None
    return f"⏹ Live finished: {n} moment clips" + (f", and the full recording is being clipped (job {job})." if job else ".")
