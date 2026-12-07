"""Transcript of a YouTube video that has no captions: download the audio and recognise the speech.

    HF_HOME=/tmp/claude-hf uv run --no-project --with 'yt-dlp[default]' --with mlx-whisper --with imageio-ffmpeg \\
        python -I scripts/yt_asr.py URL --out FILE [--every 60] [--cache DIR] [--language ru]

Same markdown as scripts/yt_transcript.py (title, channel, [MM:SS] paragraphs), marked as recognised by Whisper.
On Apple Silicon: mlx-whisper, model mlx-community/whisper-large-v3-turbo (~1.6 GB, downloaded once into HF_HOME).
Elsewhere (the server): faster-whisper on the CPU, int8, the same large-v3-turbo model (add --with faster-whisper);
about real time on 6 cores. YouTube blocks the server, so there the audio comes from the Mac (scripts/mac/yt_fetch.sh)
into --cache as <id>.audio.m4a.
The audio is kept in --cache as <id>.m4a for later runs. Recognised text is untrusted data, and numbers in it can be
misheard: check prices against the video's frames (scripts/yt_frames.py).
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

MODEL = "mlx-community/whisper-large-v3-turbo"
CPU_MODEL = "large-v3-turbo"
RATE = 16_000
PIECE_S = 600.0  # seconds of audio given to faster-whisper at once (see transcribe_cpu)
NEED = (
    "yt_asr.py needs imageio-ffmpeg and a recogniser (mlx-whisper on Apple Silicon, else faster-whisper): uv run --no-project "
    "--with 'yt-dlp[default]' --with imageio-ffmpeg --with faster-whisper python -I scripts/yt_asr.py ... (see its docstring)"
)


def _sibling(name: str):
    """scripts/<name>.py loaded by path (python -I does not put the script's directory on sys.path)."""
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parent / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def segments_to_snippets(segments: list[dict]) -> list[tuple[float, str]]:
    """Whisper segments (``start``, ``text``) as (seconds, text) snippets for yt_transcript.paragraphs."""
    return [(float(s.get("start", 0.0)), str(s.get("text", "")).strip()) for s in segments if str(s.get("text", "")).strip()]


def download_audio(url: str, vid: str, cache: Path | None, tmp: Path) -> Path:
    target_dir = cache or tmp
    target_dir.mkdir(parents=True, exist_ok=True)
    found = sorted(target_dir.glob(f"{vid}.audio.*"))
    if found:
        return found[0]
    cmd = [sys.executable, "-m", "yt_dlp", "--no-playlist", "-q", "--no-warnings", "-f", "bestaudio[ext=m4a]/bestaudio"]
    cmd += ["-o", str(target_dir / f"{vid}.audio.%(ext)s")]
    if not shutil.which("deno") and shutil.which("node"):
        cmd += ["--js-runtimes", "node"]
    res = subprocess.run([*cmd, url], capture_output=True, text=True)
    found = sorted(target_dir.glob(f"{vid}.audio.*"))
    if res.returncode != 0 or not found:
        raise RuntimeError((res.stderr or res.stdout or "no file").strip().splitlines()[-1])
    return found[0]


def decode(audio: Path):
    """16 kHz mono float32 samples via the ffmpeg binary of imageio-ffmpeg (no system ffmpeg needed)."""
    try:
        import imageio_ffmpeg  # noqa: PLC0415
    except ImportError:
        sys.exit(NEED)
    import numpy as np  # noqa: PLC0415

    cmd = [imageio_ffmpeg.get_ffmpeg_exe(), "-loglevel", "error", "-i", str(audio), "-f", "s16le", "-ac", "1", "-ar", str(RATE), "-"]
    raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0


def first_oom_victim() -> None:
    """When the server runs out of memory, the kernel should kill this process, not a live service (Linux; no root)."""
    with contextlib.suppress(OSError):
        Path("/proc/self/oom_score_adj").write_text("1000", encoding="ascii")


def piece_bounds(samples, rate: int = RATE, piece_s: float = PIECE_S, search_s: float = 20.0) -> list[tuple[int, int]]:
    """[start, end) sample ranges that cover the audio, each at most piece_s long. A cut goes to the middle of the
    quietest half second in the last search_s of the piece, so that it seldom falls inside a word."""
    import numpy as np  # noqa: PLC0415

    size, search, win = int(piece_s * rate), int(search_s * rate), rate // 2
    bounds, start = [], 0
    while len(samples) - start > size:
        tail = samples[start + size - search : start + size]
        loud = np.abs(tail[: len(tail) // win * win]).reshape(-1, win).mean(axis=1)
        end = start + size - search + int(loud.argmin()) * win + win // 2
        bounds.append((start, end))
        start = end
    if len(samples) > start:
        bounds.append((start, len(samples)))
    return bounds


def transcribe_cpu(model, samples, language: str | None, **options) -> dict:
    """faster-whisper over the audio piece by piece. It builds the features of everything it is given at once, about
    62 MiB per minute (measured 07.12): a two-hour recording took 8 GB and the OOM killer hit the live services."""
    first_oom_victim()
    segments: list[dict] = []
    for start, end in piece_bounds(samples):
        found, info = model.transcribe(samples[start:end], language=language, vad_filter=True, **options)
        segments += [{"start": s.start + start / RATE, "text": s.text} for s in found]
        language = language or info.language  # 'auto': detected on the first piece, kept for the rest
    return {"language": language, "segments": segments}


def recognise(audio: Path, language: str | None) -> dict:
    """{"language", "segments": [{"start", "text"}]}: mlx-whisper on Apple Silicon, else faster-whisper on the CPU."""
    if importlib.util.find_spec("mlx_whisper"):
        import mlx_whisper  # noqa: PLC0415

        return mlx_whisper.transcribe(decode(audio), path_or_hf_repo=MODEL, language=language, verbose=None)
    try:
        from faster_whisper import WhisperModel  # noqa: PLC0415
    except ImportError:
        sys.exit(NEED)

    model = WhisperModel(CPU_MODEL, device="cpu", compute_type="int8")
    return transcribe_cpu(model, decode(audio), language)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("url")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--every", type=float, default=60.0, help="seconds per paragraph (default 60; 10-15 to pick key frames)")
    ap.add_argument("--cache", type=Path, help="keep the audio here (<id>.audio.m4a) and reuse it")
    ap.add_argument("--language", default="ru", help="spoken language (default ru; 'auto' to detect)")
    a = ap.parse_args(argv)
    yt = _sibling("yt_transcript")
    vid = yt.video_id(a.url)
    if not vid:
        print(f"not a YouTube link: {a.url}", file=sys.stderr)
        return 1
    url = f"https://www.youtube.com/watch?v={vid}"
    saved = a.cache / f"{vid}.segments.json" if a.cache else None
    if saved is not None and saved.exists():  # recognised before: only re-render (e.g. with another --every)
        result = json.loads(saved.read_text(encoding="utf-8"))
    else:
        with tempfile.TemporaryDirectory(prefix="yt-asr-") as t:
            try:
                audio = download_audio(url, vid, a.cache, Path(t))
            except Exception as e:  # noqa: BLE001
                print(f"download failed: {e}", file=sys.stderr)
                return 2
            result = recognise(audio, None if a.language == "auto" else a.language)
        if saved is not None:
            keep = {"language": result.get("language"), "segments": [{"start": s["start"], "text": s["text"]} for s in result["segments"]]}
            saved.write_text(json.dumps(keep, ensure_ascii=False), encoding="utf-8")
    snippets = segments_to_snippets(result.get("segments", []))
    language = result.get("language") or a.language
    text = yt.render(yt.oembed(url), url, f"{language}, Whisper large-v3-turbo", True, snippets, a.every)
    a.out.write_text(text, encoding="utf-8")
    print(f"{a.out}: {len(snippets)} segments, {len(text)} characters")
    return 0


if __name__ == "__main__":
    sys.exit(main())
