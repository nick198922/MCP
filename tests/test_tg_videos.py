"""Pure parts of scripts/tg_videos.py: ffmpeg duration parsing and the order of an export's videos."""

import os
import sys
import unicodedata
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import tg_videos  # noqa: E402


def export(tmp_path: Path) -> Path:
    root = tmp_path / "ChatExport_2026-10-21"
    (root / "video_files").mkdir(parents=True)
    (root / "files").mkdir()
    (root / "video_files" / unicodedata.normalize("NFD", "240612_Обратный бычий спред.mp4")).write_bytes(b"v")
    return root


def test_duration_and_broken_video():
    assert tg_videos.parse_duration("  Duration: 00:05:54.67, start: 0.000000, bitrate: 1201 kb/s") == pytest.approx(354.67)
    assert tg_videos.parse_duration("[mov,mp4] moov atom not found\n x.mp4: Invalid data found") is None
    assert tg_videos.parse_duration("no duration line") is None


# `ffmpeg -i` on a Telegram GIF of @qivty (post 6295, 2026-12-07): a video stream only.
SILENT = """  Duration: 00:00:02.10, start: 0.000000, bitrate: 383 kb/s
  Stream #0:0[0x1](und): Video: h264 (Constrained Baseline) (avc1 / 0x31637661), yuv420p(progressive), 320x208, 379 kb/s, 10 fps
    Metadata:
      handler_name    : VideoHandler
"""
SOUND = SILENT + "  Stream #0:1[0x2](und): Audio: aac (LC) (mp4a / 0x6134706D), 44100 Hz, stereo, fltp, 128 kb/s (default)\n"


def test_video_without_sound_is_finished_without_whisper(tmp_path, monkeypatch):
    assert tg_videos.has_audio(SOUND) and not tg_videos.has_audio(SILENT)
    root, out = tmp_path / "qivty-live", tmp_path / "out"
    (root / "video_files").mkdir(parents=True)
    (root / "video_files" / "6295.mp4").write_bytes(b"v")
    steps = []
    monkeypatch.setattr(tg_videos, "media_info", lambda video: SILENT)
    monkeypatch.setattr(tg_videos, "recogniser", lambda *a: pytest.fail("Whisper loaded for a video without sound"))
    monkeypatch.setattr(tg_videos, "frames", lambda video, dst, title, text, every, limit, threshold: steps.append(every) or 2)
    assert tg_videos.main([str(root), "--out", str(out), "--only", "6295"]) == 0
    text = (out / "6295" / "transcript.md").read_text(encoding="utf-8")  # channel_watch.transcript_ready: no retry
    assert "без звуку" in text
    assert steps == [1.0]  # not the default 15 s: the clip lasts 2 s


def test_videos_newest_first(tmp_path):
    root = export(tmp_path)
    old = root / "video_files" / "230322_Fed.mp4"
    old.write_bytes(b"v")
    (root / "files" / "clip.MOV").write_bytes(b"v")
    (root / "files" / "doc.pdf").write_bytes(b"p")
    (root / "video_files" / "230322_Fed.mp4_thumb.jpg").write_bytes(b"t")
    os.utime(old, (1_000_000, 1_000_000))
    names = [unicodedata.normalize("NFC", p.name) for p in tg_videos.videos(root)]
    assert set(names) == {"240612_Обратный бычий спред.mp4", "clip.MOV", "230322_Fed.mp4"}
    assert names[-1] == "230322_Fed.mp4"
