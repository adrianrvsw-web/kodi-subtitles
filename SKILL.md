---
name: kodi-subtitles
description: >-
  Search, download, synchronize, and strictly QC-verify subtitles for movies and TV series ready for Kodi.
  Use when the user asks to find, download, translate, verify, or sync subtitles (.srt) for a video file or folder.
---

# Kodi Subtitles & Sync

Automates finding, downloading (via OpenSubtitles.com REST API v1), audio-syncing (`ffsubsync`), and multi-gate quality verification (`qc_sub.py` + `whisper-cli`) so subtitles match Kodi's naming convention (`<VideoName>.<lang>.srt`) with **zero false positives**.

## Prerequisites
- `ffsubsync` installed (e.g. `uv tool install ffsubsync`)
- `ffprobe` / `ffmpeg` installed
- `whisper-cli` + `~/.local/share/whisper/ggml-base.en.bin` (recommended for head/mid/tail speech anchor verification)
- Credentials in `~/.config/kodi-subs/.env`:
  - `OPENSUBTITLES_API_KEY`
  - `OPENSUBTITLES_USERNAME`
  - `OPENSUBTITLES_PASSWORD`

Never print or echo the values of `~/.config/kodi-subs/.env` in responses.

## Workflow

1. **Check credentials**: Verify `~/.config/kodi-subs/.env` exists and is populated (do not print secrets).
2. **Inspect the video first**: Run `ffprobe` to check duration, audio tracks, and embedded subtitle tracks (`subrip` text vs `hdmv_pgs_subtitle`).
   - If the video already embeds a clean Latin-American Spanish `subrip` track, extract it directly instead of downloading from OpenSubtitles.
   - If no clean Spanish exists (or OpenSubtitles candidates are mislabeled/truncated/Spain-Spanish/drifted) and the video embeds English `subrip`, prefer translating the embedded English track **strictly 1:1** (never merge or split cues!).
3. **Download & sync (when using OpenSubtitles)**:
   ```bash
   python3 ~/.gemini/config/skills/kodi-subtitles/scripts/sub_sync.py "<target_path>" --lang es
   ```
   Useful flags:
   - `--lang en` (or another ISO 639-1 code)
   - `--force` to overwrite existing `.<lang>.srt` files
   - `--dry-run` to preview matches before downloading
   - `--no-sync` to skip `ffsubsync`
   - `--sync-only "<existing.srt>"` (for a single video) when the user already has an `.srt`.
4. **Mandatory QC Gate (`qc_sub.py`) — NEVER treat `ffsubsync` exit code `0` as verified!**
   Run on EVERY generated/translated/downloaded subtitle before marking it done or copying to USB:
   ```bash
   python3 ~/.gemini/config/skills/kodi-subtitles/scripts/qc_sub.py "<video_path>" "<srt_path>" --lang es
   ```
   Add `--whisper` whenever there is no embedded English text track, when `ffsubsync` audio-synced the file, or when any window warns.
   Exit codes:
   - `0` = **`PASS`**: Safe to report ready / copy to USB.
   - `2` = **`WARN`**: **Do not ship blindly.** Inspect every warning (head/tail window, `p90 > 0.8s`, `max > 2.5s`, onset drift, Spain idioms, missing songs, Kodi `SubtitleDelay`) and either fix/replace the subtitle or clearly disclose the remaining caveat to the user.
   - `1` = **`FAIL`**: **Blocked.** Do NOT report ready or copy to USB. Fix the root cause first:
     - **Mislabeled/truncated/Spain file** → pick another OpenSubtitles candidate or translate embedded EN 1:1.
     - **`shift_clusters > 0` (1:1 translation cue merge/shift)** → inspect the reported cue range side-by-side against EN, fix the merged/split cue, re-run `qc_sub.py`.
     - **Constant `speech_onset` offset (`|median| > 0.40s`)** → common on AMZN WEB-DL embedded subs whose continuous cues match midpoint in `ffsubsync` while starting ~0.5s early. Shift timestamps by the measured `median_audio_minus_sub` (check cue #1 separately) and re-run `qc_sub.py`.
     - **Head/tail window drift** → inspect Whisper anchor output for that exact window, replace or re-sync piecewise against an exact-FPS EN subtitle reference, and re-run `qc_sub.py`.
5. **Kodi & USB check**:
   - Before blaming a good `.srt`, check `MyVideos131.db` `settings.SubtitleDelay` / `AudioDelay` (`qc_sub.py` reports non-zero values automatically).
   - For USB drives: verify filesystem (`FAT32` rejects files > `4 GiB`; recommend `exFAT` for 4K movies), copy only after `qc_sub.py` passes, and verify exact byte sizes.
6. **Report concisely**:
   - Summarize the subtitle source, dialect, cue count, `qc_sub.py` verdict (`PASS`/`WARN`), key metrics (`median`, `p90`, `tail`, `onset`), and any caveat explicitly.
