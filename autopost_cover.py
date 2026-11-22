"""Cover image for a vertical gaming Short/Reel: the most striking frame of the clip itself.

Candidate moments are the loudest audio peaks (shouts, laughs) plus a few evenly spaced frames;
each is scored on webcam-face sharpness, gameplay sharpness/colour and loudness, and the winner is
saved as a 1080x1920 JPEG with a mild punch-up plus a small hook label on the webcam/gameplay seam and a pink "GTA 6" tag. Needs only Pillow and
ffmpeg/ffprobe on PATH; every failure surfaces as CoverError.
"""
import array
import math
import os
import re
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageStat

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
    return best[0], best[1], cam_y


# ---------------------------------------------------------------- label
ARTICLES = {"a", "an", "the"}
MINOR = {"of", "to", "on", "at", "and", "is", "are", "have", "has", "with", "for", "from", "in"}
FONTS = [r"C:\Windows\Fonts\impact.ttf", r"C:\Windows\Fontsrialbd.ttf",
         "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"]
TAG_Y = 1840  # bottom edge, under the faces (like top GTA 6 Shorts covers)
PINK = (255, 45, 155)


def clean_hook(text):
    """Post title -> short uppercase hook ('' if nothing is left). Emoji, #tags, 'POV:', 'GTA 6' dropped."""
    t = re.sub(r"#\w+", " ", text or "")
    t = re.sub(r"[^\w\s:'\-]", " ", t)  # emoji / symbols
    t = re.sub(r"^\s*POV\s*:?", " ", t, flags=re.I)
    t = re.sub(r"\b(?:(?:in|at)\s+)?GTA\s*6\b", " ", t, flags=re.I)
    words = [w.strip(":") for w in t.upper().split()]
    words = [w for w in words if w]
    while words and words[-1] in ("IN", "AT"):
        words.pop()
    if len(" ".join(words)) > 24:
        words = [w for w in words if w.lower() not in ARTICLES] or words
    if len(" ".join(words)) > 28:
        words = [w for w in words if w.lower() not in MINOR] or words
    while len(words) > 1 and len(" ".join(words)) > 28:
        words.pop()
    return " ".join(words)


def _font(size):
    for p in FONTS:
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    try:
        return ImageFont.load_default(size)
    except TypeError:
        return ImageFont.load_default()


def _skin_frac(im, box):
    s = im.crop(box).resize((48, 24)).convert("YCbCr")
    n = sum(1 for _, cb, cr in s.getdata() if 80 <= cb <= 125 and 135 <= cr <= 170)
    return n / (48 * 24)


def _caption_rows(im):
    """(top, bottom) of the burned-in white/cyan caption line just above the seam, else None."""
    band = im.crop((0, 1030, W, 1180)).resize((540, 75))
    rows = []
    for y in range(75):
        n = sum(1 for r, g, b in (band.getpixel((x, y)) for x in range(0, 540, 2))
                if min(r, g, b) > 235 or (g > 190 and b > 190 and r < 120))
        if n > 12:
            rows.append(y)
    return (1030 + rows[0] * 2, 1030 + rows[-1] * 2) if len(rows) >= 5 else None


def _label(im, hook, cam_y):
    d = ImageDraw.Draw(im)
    if hook:
        words = hook.split()
        f100 = _font(100)
        one = f100.getlength(hook)
        size = min(80, 0.65 * W / one * 100)
        lines = [hook]
        if size < 46 and len(words) > 1:  # too wide for one small line: 2 balanced lines
            best = min(range(1, len(words)), key=lambda k: max(f100.getlength(" ".join(words[:k])),
                                                              f100.getlength(" ".join(words[k:]))))
            lines = [" ".join(words[:best]), " ".join(words[best:])]
            size = min(70, 0.65 * W / max(f100.getlength(l) for l in lines) * 100)
        size = int(size)
        f, lh, sw = _font(size), int(size * 1.1), max(5, size // 10)
        bh = lh * len(lines)
        yc = cam_y if cam_y else 1150
        cap = _caption_rows(im)
        if cap:  # keep clear of the clip's own caption: sit on the seam / webcam top
            yc = max(yc, cap[1] + 26 + bh // 2)
        else:
            bw = int(max(f.getlength(l) for l in lines))
            box = (max(0, (W - bw) // 2), yc - bh // 2, min(W, (W + bw) // 2), yc + bh // 2)
            if _skin_frac(im, box) > 0.10:  # would cover a face: nudge up into the gameplay
                yc -= int(bh * 0.7)
        top = yc - bh // 2
        for i, l in enumerate(lines):
            x, y = W / 2, top + i * lh + int(size * 0.88)
            d.text((x + 3, y + 6), l, font=f, anchor="ms", fill="black", stroke_width=sw, stroke_fill="black")
            d.text((x, y), l, font=f, anchor="ms", fill="white", stroke_width=sw, stroke_fill="black")
    f = _font(70)
    d.text((W / 2 + 3, TAG_Y + 5), "GTA 6", font=f, anchor="mm", fill="black", stroke_width=8, stroke_fill="black")
    d.text((W / 2, TAG_Y), "GTA 6", font=f, anchor="mm", fill=PINK, stroke_width=8, stroke_fill=(20, 0, 20))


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
    """Write the clip's best frame as a 1080x1920 JPEG to `out_path`; `text` becomes the hook label. Raises CoverError only."""
    video_path, out_path = Path(video_path), Path(out_path)
    work = None
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix=".cover_", dir=out_path.parent))
        _, im, cam_y = _choose(video_path, work)
        im = ImageEnhance.Contrast(ImageEnhance.Color(im).enhance(1.1)).enhance(1.1)
        im = im.filter(ImageFilter.UnsharpMask(radius=1.5, percent=40, threshold=2))
        _label(im, clean_hook(text), cam_y)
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
