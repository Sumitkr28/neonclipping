"""Cover image for a vertical gaming Short/Reel: the most striking frame of the clip itself.

Candidate moments are the loudest audio peaks (shouts, laughs) plus a few evenly spaced frames;
each is scored on webcam-face sharpness, gameplay sharpness/colour and loudness, and the winner is
saved as a 1080x1920 JPEG with only a mild punch-up (nothing drawn on it). Needs only Pillow and
ffmpeg/ffprobe on PATH; every failure surfaces as CoverError.
"""
import array
import math
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image, ImageChops, ImageEnhance, ImageFilter, ImageStat

W, H = 1080, 1920
HUD = 120           # game HUD bar at the top of the gameplay
GAME_BOTTOM = 1040  # above the burned-in caption line / webcam strip
LAPL = ImageFilter.Kernel((3, 3), [0, 1, 0, 1, -4, 1, 0, 1, 0], scale=1, offset=128)


class CoverError(Exception):
    """The cover could not be made (unreadable video, no usable frame, ...)."""


def _run(args, **kw):
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=120, **kw)


def _duration(video):
    r = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(video)])
    try:
        d = float(r.stdout.decode().strip())
    except ValueError:
        raise CoverError(f"cannot read video: {video}")
    if r.returncode or not d > 0.5:
        raise CoverError(f"cannot read video: {video}")
    return d


def _grab(video, t, path):
    """Fast-seek one full-res frame to `path`; None if it cannot be decoded."""
    r = _run(["ffmpeg", "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", str(video),
              "-frames:v", "1", "-q:v", "2", str(path)])
    return Path(path) if not r.returncode and Path(path).exists() else None


def _windows(video, d, margin):
    """[(rms, centre_time)] per 0.5 s of 8 kHz mono audio within the margins; [] if no audio."""
    r = _run(["ffmpeg", "-v", "error", "-i", str(video), "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"])
    a = array.array("h")
    a.frombytes(r.stdout[:len(r.stdout) // 2 * 2])
    win, out = 4000, []
    for i in range(0, len(a) - win, win):
        seg = a[i:i + win:4]
        t = (i + win / 2) / 8000
        if margin <= t <= d - margin:
            out.append((math.sqrt(sum(x * x for x in seg) / len(seg)), t))
    return out


def _sharp(im):
    return ImageStat.Stat(im.convert("L").filter(LAPL)).var[0]


def _seam_row(smalls):
    """Row (of a 270x480 frame) of the hard seam above the webcam strip (~y 1230), else None."""
    prof = [0.0] * 479
    for im in smalls:
        g = im.convert("L")
        col = ImageChops.difference(g.crop((0, 1, 270, 480)), g.crop((0, 0, 270, 479))).resize((1, 479), Image.BOX)
        for y in range(479):
            prof[y] += col.getpixel((0, y))
    prof = [p / len(smalls) for p in prof]
    mid = sorted(prof[40:440])
    y = max(range(298, 318), key=lambda r: prof[r])  # caption text above must not win
    return y if prof[y] > 2.5 * mid[len(mid) // 2] + 5 else None  # ponytail: unsure -> whole frame


def _choose(video, work):
    """Return (time, frame image) of the best moment; raises CoverError if nothing decodes."""
    d = _duration(video)
    margin = min(1.5, d * 0.15)
    wins = _windows(video, d, margin)
    peaks = []
    for _, t in sorted(wins, reverse=True):
        if all(abs(t - p) >= 2 for p in peaks):
            peaks.append(t)
        if len(peaks) == 6:
            break
    lo, hi = margin, d - margin
    times = peaks + [lo + (hi - lo) * f for f in (0.15, 0.4, 0.65, 0.9) if all(abs(lo + (hi - lo) * f - p) >= 1 for p in peaks)]
    if not times:
        times = [d / 2]
    mx = max((r for r, _ in wins), default=0) or 1

    def loud(t):
        return min(wins, key=lambda w: abs(w[1] - t))[0] / mx if wins else 0.0

    with ThreadPoolExecutor(3) as ex:
        paths = list(ex.map(lambda it: _grab(video, it[1], work / f"c{it[0]}.jpg"), enumerate(times)))
    cands = []
    for t, p in zip(times, paths):
        if p is not None:
            im = Image.open(p).convert("RGB")
            cands.append((t, im.resize((W, H)) if im.size != (W, H) else im))
    if not cands:
        raise CoverError("no usable frame found")

    seam = _seam_row([im.resize((270, 480)) for _, im in cands])
    cam_y = (seam + 2) * 4 if seam is not None else None
    rows = []
    for t, im in cands:
        game = im.crop((0, HUD, W, GAME_BOTTOM if cam_y else H)).resize((540, 460 if cam_y else 900))
        g = game.convert("L")
        m = ImageStat.Stat(g).mean[0]
        sd = [ImageStat.Stat(c).stddev[0] for c in game.split()]
        gs = _sharp(game) + 2 * (sum(x * x for x in sd) / 3) ** 0.5
        face = _sharp(im.crop((0, cam_y, W, H)).resize((540, max(8, (H - cam_y) // 2)))) if cam_y else 0.0
        ok = 40 < m < 235 and (face > 20 if cam_y else True)  # not black / blown out / blurred face
        rows.append((t, im, gs, face, loud(t), ok))
    mg = max(r[2] for r in rows) or 1
    mf = max(r[3] for r in rows) or 1

    def score(r):
        s = r[2] / mg + r[4] + (2.0 * r[3] / mf if cam_y else 1.0 * r[2] / mg)
        return s if r[5] else s - 10
    best = max(rows, key=score)
    return best[0], best[1]


def pick_moment(video_path: Path) -> float:
    """Time (seconds) of the frame make_cover would use. Raises CoverError."""
    video_path = Path(video_path)
    work = None
    try:
        work = Path(tempfile.mkdtemp(prefix=".cover_", dir=video_path.parent))
        return _choose(video_path, work)[0]
    except CoverError:
        raise
    except Exception as e:
        raise CoverError(f"{type(e).__name__}: {e}") from e
    finally:
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)


def make_cover(video_path: Path, text: str, out_path: Path) -> Path:
    """Write the clip's best frame as a 1080x1920 JPEG to `out_path`; `text` is unused. Raises CoverError only."""
    video_path, out_path = Path(video_path), Path(out_path)
    work = None
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix=".cover_", dir=out_path.parent))
        _, im = _choose(video_path, work)
        im = ImageEnhance.Contrast(ImageEnhance.Color(im).enhance(1.1)).enhance(1.1)
        im = im.filter(ImageFilter.UnsharpMask(radius=1.5, percent=40, threshold=2))
        for q in (90, 80, 70):
            im.save(out_path, "JPEG", quality=q)
            if out_path.stat().st_size < 1_900_000:
                break
        return out_path
    except CoverError:
        raise
    except Exception as e:  # contract: never another exception type
        raise CoverError(f"{type(e).__name__}: {e}") from e
    finally:
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)
