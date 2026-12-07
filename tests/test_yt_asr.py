"""scripts/yt_asr.py without network, audio or Whisper: segment conversion and the shared transcript layout."""

import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import yt_asr  # noqa: E402


def test_segments_become_paragraph_snippets():
    segs = [{"start": 0.0, "text": " перший "}, {"start": 7.5, "text": ""}, {"start": 61.2, "text": "другий"}]
    snippets = yt_asr.segments_to_snippets(segs)
    assert snippets == [(0.0, "перший"), (61.2, "другий")]
    yt = yt_asr._sibling("yt_transcript")
    md = yt.render({"title": "T", "author_name": "C"}, "https://www.youtube.com/watch?v=x", "ru, Whisper", True, snippets, 60.0)
    assert "[00:00] перший" in md and "[01:01] другий" in md and "Whisper" in md


def test_long_audio_is_cut_at_quiet_spots():
    rate = 100
    samples = np.ones(150 * rate, dtype=np.float32)
    samples[52 * rate : 53 * rate] = 0.0  # a pause in the last 20 s of the first 60 s piece
    bounds = yt_asr.piece_bounds(samples, rate=rate, piece_s=60, search_s=20)
    assert 52 * rate <= bounds[0][1] <= 53 * rate
    assert bounds[0][0] == 0 and bounds[-1][1] == len(samples)
    assert all(a[1] == b[0] for a, b in zip(bounds, bounds[1:], strict=False))  # nothing lost, nothing twice
    assert all(0 < end - start <= 60 * rate for start, end in bounds)
    assert yt_asr.piece_bounds(samples[: 60 * rate], rate=rate, piece_s=60, search_s=20) == [(0, 60 * rate)]
    assert yt_asr.piece_bounds(samples[:0], rate=rate) == []


def test_cpu_recognition_goes_piece_by_piece_with_times_of_the_whole_audio(monkeypatch):
    victim, calls = [], []
    monkeypatch.setattr(yt_asr, "first_oom_victim", lambda: victim.append(True))  # never for the test process itself

    class Model:
        def transcribe(self, samples, language, vad_filter, beam_size):
            calls.append((len(samples), language))
            return iter([SimpleNamespace(start=1.0, text="слово")]), SimpleNamespace(language="uk")

    samples = np.zeros(25 * 60 * yt_asr.RATE, dtype=np.float32)
    result = yt_asr.transcribe_cpu(Model(), samples, None, beam_size=1)
    bounds = yt_asr.piece_bounds(samples)
    assert victim and len(calls) == len(bounds) == 3
    assert max(n for n, _ in calls) <= yt_asr.PIECE_S * yt_asr.RATE
    assert [lang for _, lang in calls] == [None, "uk", "uk"]  # the detected language holds for the rest
    assert [s["start"] for s in result["segments"]] == [1.0 + start / yt_asr.RATE for start, _ in bounds]
    assert result["language"] == "uk"
