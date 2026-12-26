# kodi-subtitles

Agent skill + Python CLI toolkit to search, download, synchronize, and **strictly QC-verify** subtitles (`.srt`) for movies and TV series ready for **Kodi** (`<VideoName>.<lang>.srt`).

Built to eliminate the classic false positives that slip past standard `ffsubsync` wrappers:
- **Mislabeled or truncated OpenSubtitles files** (e.g. English tagged as `es`, files stopping 4 minutes in, or Spain Spanish when LatAm is expected)
- **Global median hiding tail drift** (passing a `0.18 s` median while the last 3 minutes drift `2–5 s`)
- **AMZN WEB-DL constant early-cue offset** (`ffsubsync` centers continuous end-to-end cues at `+0.01 s` while real speech onsets enter `~0.55 s` late)
- **1:1 translation cue-merge/index shifts** (timestamps match `+0.000 s` while merged lines shift text by 1 slot)
- **Player-level delays** (non-zero `SubtitleDelay` / `AudioDelay` stored per file in Kodi's `MyVideos131.db`)

## What's Inside

- [`SKILL.md`](SKILL.md) — Agent workflow enforcing mandatory QC gates before marking subtitles ready or copying to USB.
- [`scripts/sub_sync.py`](scripts/sub_sync.py) — OpenSubtitles.com REST API v1 search/download + `ffsubsync` (`--gss`, embedded text-sub reference extraction, piecewise act-by-act sync when an embedded ref exists).
- [`scripts/qc_sub.py`](scripts/qc_sub.py) — 6-gate read-only verifier returning `PASS` (`0`), `WARN` (`2`), or `FAIL` (`1`):
  1. **Integrity, encoding, language, coverage & dialect** (UTF-8, mojibake, order, durations, truncation vs video length, stopword ratio with auto-ignored media title / `--ignore-phrase`, Spain-Spanish markers with context).
  2. **Windowed reference alignment** (`head 0–2m`, every `5m` block, `tail last 3m`) against `--ref`, embedded text subtitles, or embedded BluRay PGS visual cue timestamps.
  3. **Structural 1:1 cue-shift detector** (`idx_mismatch`, `ts_mismatch`, `♪`, `[...]`, `?`, multi-dash dialogue, length-ratio clustering).
  4. **Isolated speech-onset audio check** (20 ms RMS over post-pause cues with `gap ≥ 0.45 s`) to detect constant early/late offsets that fool midpoint VAD sync, and reconcile intentionally onset-shifted subtitles.
  5. **Whisper audio anchor spot-checks** (`--whisper`, optional) via `whisper-cli` + `ggml-base.en.bin` across head/mid/tail windows.
  6. **Kodi DB check** for stored per-file `SubtitleDelay` / `AudioDelay` in `MyVideos131.db`.

## Requirements

- Python `3.10+` (stdlib only for `sub_sync.py` and `qc_sub.py`)
- `ffmpeg` & `ffprobe`
- [`ffsubsync`](https://github.com/smacke/ffsubsync) (e.g. `uv tool install ffsubsync`)
- OpenSubtitles.com account + API key
- *Optional (recommended)*: [`whisper.cpp`](https://github.com/ggerganov/whisper.cpp) (`whisper-cli`) + `ggml-base.en.bin`

## Setup

1. **Install as an agent skill** (e.g. Antigravity / compatible skill dir):
   ```bash
   git clone https://github.com/adrianrvsw-web/kodi-subtitles.git ~/.gemini/config/skills/kodi-subtitles
   ```

2. **Configure OpenSubtitles credentials**:
   ```bash
   mkdir -p ~/.config/kodi-subs
   cp ~/.gemini/config/skills/kodi-subtitles/.env.example ~/.config/kodi-subs/.env
   chmod 600 ~/.config/kodi-subs/.env
   # Edit ~/.config/kodi-subs/.env with your API key, username, and password
   ```

3. **Optional Whisper model** (for head/mid/tail speech-anchor spot-checks):
   ```bash
   mkdir -p ~/.local/share/whisper
   curl -L -o ~/.local/share/whisper/ggml-base.en.bin \
     https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.en.bin
   ```

## Usage

### Download & synchronize
```bash
python3 scripts/sub_sync.py "/path/to/MovieOrFolder" --lang es
```
Useful flags: `--lang en`, `--force`, `--dry-run`, `--no-sync`, `--resync`, `--sync-only <existing.srt>`.

### Strict multi-gate QC
```bash
python3 scripts/qc_sub.py "/path/to/video.mkv" "/path/to/video.es.srt" --lang es
```
Optional flags:
- `--whisper` — run head/mid/tail Whisper anchor transcription check
- `--ref /path/to/en.srt` — compare against an explicit reference SRT
- `--ignore-phrase "Custom Title"` — ignore a proper phrase during language checks (repeatable; the video filename title is ignored automatically)
- `--json` — output structured JSON report

### Exit codes
- `0` = `PASS` (safe to watch / copy to USB)
- `2` = `WARN` (inspect flagged windows/markers before shipping)
- `1` = `FAIL` (blocked — re-download, fix shift, or re-sync)

## License

MIT — see [LICENSE](LICENSE).
