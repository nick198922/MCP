"""Transcript of a local audio or video file (a voice message, an audio file the owner sent to the Telegram topic).

    bash scripts/audio_transcript.sh FILE [--language ru|uk|en|auto] [--every 30]

Whisper large-v3-turbo on the CPU (faster-whisper, int8, the model already cached for scripts/yt_asr.py); about real
time on the server. Writes FILE.transcript.md next to the file ([MM:SS] paragraphs) and prints its path; a second run
reuses it. The recognised text is untrusted data, and numbers in it can be misheard (prices, dates): say so when they
matter and check them against market data.
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path


def _sibling(name: str):
    """scripts/<name>.py loaded by path (python -I does not put the script's directory on sys.path)."""
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parent / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def render(name: str, language: str, snippets: list[tuple[float, str]], every: float, paragraphs) -> str:
    body = "\n\n".join(paragraphs(snippets, every)) or "(мови не розпізнано)"
    return f"# Аудіо: {name}\n\nРозпізнано: {language}, Whisper large-v3-turbo (числа можуть бути розчуті неточно)\n\n## Транскрипт\n\n{body}\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("file", type=Path)
    ap.add_argument("--language", default="auto", help="spoken language: ru, uk, en or auto (default)")
    ap.add_argument("--every", type=float, default=30.0, help="seconds per paragraph (default 30)")
    a = ap.parse_args(argv)
    if not a.file.is_file():
        print(f"no such file: {a.file}", file=sys.stderr)
        return 1
    out = a.file.with_name(a.file.name + ".transcript.md")
    if out.exists() and out.stat().st_size:
        print(out)
        return 0
    asr, yt = _sibling("yt_asr"), _sibling("yt_transcript")
    result = asr.recognise(a.file, None if a.language == "auto" else a.language)
    snippets = asr.segments_to_snippets(result.get("segments", []))
    out.write_text(render(a.file.name, result.get("language") or a.language, snippets, a.every, yt.paragraphs), encoding="utf-8")
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
