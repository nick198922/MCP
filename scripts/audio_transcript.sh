#!/bin/bash
# Transcript of a voice message / audio file from the Telegram topic (scripts/audio_asr.py): Whisper on the CPU.
#   bash scripts/audio_transcript.sh FILE [--language ru|uk|en|auto] [--every 30]
# Prints the path of FILE.transcript.md. About real time (a 10-minute recording takes about 10 minutes).
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO"
HF_HOME="$HOME/.cache/huggingface" uv run --quiet --no-project --with faster-whisper --with imageio-ffmpeg --with numpy \
  python -I scripts/audio_asr.py "$@"
