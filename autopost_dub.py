"""English dub of a non-English streamer clip (user, 10 Dec): the streamer's voice is taken out with a small
voice-separation model (UVR MDX-Net Kim_Vocal_2, ~65 MB, run by the onnxruntime that came with faster-whisper),
the clip's own English captions (Gemini's translation, already burned in by NeonClipping) are read line by line
by one US voice timed to those captions, and mixed over the game sound that is left."""
import difflib
import json
import re
import subprocess
import time
import urllib.request
from pathlib import Path

import numpy as np

import autopost_myth as M

MODEL = "Kim_Vocal_2.onnx"
MODEL_URL = "https://github.com/TRvlvr/model_repo/releases/download/all_public_uvr_models/" + MODEL
N_FFT, HOP, DIM_T = 7680, 1024, 256  # Kim_Vocal_2's settings in UVR's model data; dim_f comes from the model
SR = 44100
WINDOW = np.hanning(N_FFT + 1)[:-1]  # periodic Hann, as torch.stft uses
VOICE = "Fenrir"  # the one fixed US male voice of the AI GTA Shorts (user, 5 Dec)
STYLE = "[excited, hyped young American gamer streamer, fast, laughing]"
GAP, MAX_WORDS = 0.7, 16  # a caption line ends at a pause, a sentence end or 16 words
TEMPO = (0.9, 1.4)  # how far a line may be slowed or sped up to fit its captions


class DubError(Exception):
    pass


def model_path(data: Path) -> Path:
    """The separation model on D:, downloaded once."""
    path = data / "models" / MODEL
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_suffix(".part")
        with urllib.request.urlopen(MODEL_URL, timeout=300) as r:
            part.write_bytes(r.read())
        if part.stat().st_size < 10_000_000:
            part.unlink()
            raise DubError("the voice-separation model did not download")
        part.replace(path)
    return path


def _stft(x: np.ndarray) -> np.ndarray:
    """[channels, samples] -> [channels, bins, frames], like torch.stft(center=True, reflect padding)."""
    x = np.pad(x, ((0, 0), (N_FFT // 2, N_FFT // 2)), mode="reflect")
    n = 1 + (x.shape[1] - N_FFT) // HOP
    idx = np.arange(N_FFT)[None, :] + HOP * np.arange(n)[:, None]
    return np.fft.rfft(x[:, idx] * WINDOW, axis=-1).transpose(0, 2, 1)


def _istft(spec: np.ndarray, length: int) -> np.ndarray:
    frames = np.fft.irfft(spec.transpose(0, 2, 1), n=N_FFT, axis=-1) * WINDOW
    total = N_FFT + HOP * (frames.shape[1] - 1)
    out, norm = np.zeros((spec.shape[0], total)), np.zeros(total)
    for i in range(frames.shape[1]):
        out[:, i * HOP:i * HOP + N_FFT] += frames[:, i]
        norm[i * HOP:i * HOP + N_FFT] += WINDOW ** 2
    return (out / np.maximum(norm, 1e-8))[:, N_FFT // 2:N_FFT // 2 + length]


def separate(mix: np.ndarray, session) -> np.ndarray:
    """The voice in a [2, samples] 44.1 kHz mix, chunk by chunk (UVR's MDX-Net recipe)."""
    inp = session.get_inputs()[0]
    dim_f = inp.shape[2]
    chunk, trim = HOP * (DIM_T - 1), N_FFT // 2
    gen = chunk - 2 * trim
    n = mix.shape[1]
    pad = gen - n % gen
    padded = np.concatenate([np.zeros((2, trim)), mix, np.zeros((2, pad + trim))], 1)
    out = []
    for i in range(0, n + pad, gen):
        s = _stft(padded[:, i:i + chunk])
        x = np.stack([s[0].real, s[0].imag, s[1].real, s[1].imag])[None, :, :dim_f].astype(np.float32)
        y = session.run(None, {inp.name: x})[0][0]
        v = np.zeros_like(s)
        v[0, :dim_f], v[1, :dim_f] = y[0] + 1j * y[1], y[2] + 1j * y[3]
        out.append(_istft(v, chunk)[:, trim:-trim])
    return np.concatenate(out, 1)[:, :n]


def caption_lines(words: list[dict]) -> list[tuple[float, float, str]]:
    """The clip's caption words as spoken lines: (start, end, text)."""
    lines, cur = [], []
    for w in words:
        text = str(w.get("text", "")).strip()
        if not text:
            continue
        if cur and (w["start"] - cur[-1]["end"] > GAP or len(cur) >= MAX_WORDS
                    or cur[-1]["text"].rstrip()[-1:] in ".?!"):
            lines.append(cur)
            cur = []
        cur.append({**w, "text": text})
    if cur:
        lines.append(cur)
    return [(ln[0]["start"], ln[-1]["end"], " ".join(w["text"] for w in ln)) for ln in lines]


def _ffmpeg(args: list[str], stdin: bytes | None = None) -> bytes:
    r = subprocess.run(["ffmpeg", "-y", "-v", "error", *args], input=stdin, capture_output=True)
    if r.returncode:
        raise DubError(f"ffmpeg: {r.stderr.decode(errors='replace')[-300:]}")
    return r.stdout


def line_cuts(lines: list[tuple[float, float, str]], heard: list[tuple[float, float, str]], length: float) -> list[float]:
    """Where each caption line starts in one voice take (user, 10 Dec: cut at pauses, the voice ran 4 s ahead of the
    captions). heard: Whisper's (start, end, word) of the take, matched to the caption words in order. A line the
    voice skipped gets no time; a line whose first words were not heard starts that many words before its first
    heard one. Returns len(lines) + 1 times, from 0 to length."""
    norm = lambda w: re.sub(r"[^a-z0-9]", "", w.lower())
    cap = [norm(w) for _, _, t in lines for w in t.split()]
    at = {}  # caption word -> heard word
    for i, j, n in difflib.SequenceMatcher(None, cap, [norm(w) for _, _, w in heard], autojunk=False).get_matching_blocks():
        at.update({i + k: j + k for k in range(n)})
    cuts, first = [0.0], 0
    for _, _, t in lines[:-1]:
        first += len(t.split())  # the next line's first caption word
        nxt = next((x for x in sorted(at) if x >= first), None)
        lo = max((at[x] + 1 for x in at if x < first), default=0)  # never back into words already said
        h = len(heard) if nxt is None else min(max(at[nxt] - (nxt - first), lo), len(heard))
        t0 = length if h >= len(heard) else (heard[h][0] if h == 0 else (heard[h - 1][1] + heard[h][0]) / 2)
        cuts.append(max(t0, cuts[-1]))
    return cuts + [length]


def _hear(data: Path, take: Path) -> list[tuple[float, float, str]]:
    """Whisper's words of the English voice take, with their times (the model already used for captions)."""
    from faster_whisper import WhisperModel
    m = WhisperModel("small", device="cpu", compute_type="int8", download_root=str(data / "models"))
    segs, _ = m.transcribe(str(take), language="en", word_timestamps=True)
    return [(w.start, w.end, w.word) for s in segs for w in (s.words or [])]


def dub_clip(home: Path, data: Path, cid: str, tts=None, session=None, hear=None) -> Path:
    """Replace the streamer's voice in data/<cid>.mp4 with an English one reading its captions (in place)."""
    clip, meta = data / f"{cid}.mp4", data / f"{cid}.json"
    words = (json.loads(meta.read_text(encoding="utf-8")).get("settings") or {}).get("words") or []
    lines = caption_lines(words)
    if not lines:
        raise DubError("the clip has no English captions to read")
    if session is None:
        import onnxruntime
        session = onnxruntime.InferenceSession(str(model_path(data)), providers=["CPUExecutionProvider"])
    mix = np.frombuffer(_ffmpeg(["-i", str(clip), "-vn", "-ac", "2", "-ar", str(SR), "-f", "f32le", "-"]),
                        np.float32).reshape(-1, 2).T.astype(np.float64)
    game = (mix - separate(mix, session)).T.astype(np.float32)
    work = data / f"{cid}-dub"
    work.mkdir(exist_ok=True)
    try:
        _ffmpeg(["-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", "-", str(work / "game.wav")], game.tobytes())
        # one voice call per clip (Gemini TTS allows 10 a day): every line on its own paragraph; Whisper finds where
        # each line starts in the take, it is cut there and each line starts with its captions
        take = work / "voice.wav"
        for wait in (0, 65):  # HTTP 429: the per-minute limit, wait it out once
            time.sleep(wait)
            try:
                (tts or M.gemini_tts)(home, "\n\n".join(text for _, _, text in lines), take, voice=VOICE, style=STYLE)
                break
            except M.MythError as e:
                if "429" not in str(e) or wait:
                    raise
        length = M._probe(take)["duration"]
        cuts = line_cuts(lines, (hear or (lambda t: _hear(data, t)))(take), length)
        keep = [n for n in range(len(lines)) if cuts[n + 1] - cuts[n] > 0.05]  # a skipped line has no voice
        filters = [f"[2:a]aresample={SR},aformat=channel_layouts=stereo,asplit={len(keep)}"
                   + "".join(f"[p{n}]" for n in keep)]
        for n in keep:
            start, end, _ = lines[n]
            said = cuts[n + 1] - cuts[n]
            tempo = min(max(said / max(end - start, 0.5), TEMPO[0]), TEMPO[1])  # match the captions' pace
            ms = int(start * 1000)
            filters.append(f"[p{n}]atrim={cuts[n]:.3f}:{cuts[n + 1]:.3f},asetpts=PTS-STARTPTS,atempo={tempo:.3f},"
                           f"adelay={ms}|{ms},volume=1.6[v{n}]")
        mixed = "".join(f"[v{n}]" for n in keep)
        graph = ";".join(filters) + f";[1:a]volume=0.9[g];[g]{mixed}amix=inputs={len(keep) + 1}:duration=first:normalize=0[a]"
        part = work / "dubbed.mp4"
        _ffmpeg(["-i", str(clip), "-i", str(work / "game.wav"), "-i", str(take), "-filter_complex", graph, "-map", "0:v",
                 "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(part)])
        part.replace(clip)
        return clip
    finally:
        for f in work.glob("*"):
            f.unlink(missing_ok=True)
        work.rmdir()


if __name__ == "__main__":  # self-check of the maths: a pure tone survives STFT -> iSTFT unchanged
    t = np.sin(np.linspace(0, 2000, HOP * (DIM_T - 1)))[None].repeat(2, 0)
    assert np.allclose(_istft(_stft(t), t.shape[1]), t, atol=1e-6)
    assert caption_lines([{"start": 0, "end": 0.4, "text": "Bro"}, {"start": 0.5, "end": 0.9, "text": "look!"},
                          {"start": 2.0, "end": 2.4, "text": "Run"}]) == [(0, 0.9, "Bro look!"), (2.0, 2.4, "Run")]
    print("ok")
