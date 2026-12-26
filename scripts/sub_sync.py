#!/usr/bin/env python3
"""Search, download, and synchronize subtitles for Kodi using OpenSubtitles API v1 and ffsubsync."""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".ts", ".webm"}
API_BASE = "https://api.opensubtitles.com/api/v1"
DEFAULT_ENV_PATH = Path.home() / ".config" / "kodi-subs" / ".env"


def load_env(env_path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if env_path.exists():
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key:
                env[key] = val
    for k in ("OPENSUBTITLES_API_KEY", "OPENSUBTITLES_USERNAME", "OPENSUBTITLES_PASSWORD", "OPENSUBTITLES_USER_AGENT"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


def compute_opensubtitles_hash(file_path: Path) -> tuple[str, int]:
    """Compute the 64-bit OpenSubtitles moviehash and file size."""
    longlongformat = "<q"  # little-endian signed 64-bit
    bytesize = struct.calcsize(longlongformat)
    filesize = file_path.stat().st_size
    if filesize < 65536 * 2:
        raise ValueError(f"File too small for OpenSubtitles hash: {file_path}")

    file_hash = filesize
    with file_path.open("rb") as f:
        for _ in range(65536 // bytesize):
            buf = f.read(bytesize)
            (l_value,) = struct.unpack(longlongformat, buf)
            file_hash = (file_hash + l_value) & 0xFFFFFFFFFFFFFFFF

        f.seek(max(0, filesize - 65536), os.SEEK_SET)
        for _ in range(65536 // bytesize):
            buf = f.read(bytesize)
            (l_value,) = struct.unpack(longlongformat, buf)
            file_hash = (file_hash + l_value) & 0xFFFFFFFFFFFFFFFF

    return f"{file_hash:016x}", filesize


def parse_media_info(stem: str) -> dict[str, str | int | None]:
    """Extract clean title, season, and episode from a video filename stem."""
    m = re.search(r"(?i)\bS(\d{1,2})E(\d{1,2})\b", stem)
    if not m:
        m = re.search(r"(?i)\b(\d{1,2})x(\d{1,2})\b", stem)

    if m:
        raw_title = stem[: m.start()]
        title = re.sub(r"[._]+", " ", raw_title).strip(" -")
        return {"title": title, "season": int(m.group(1)), "episode": int(m.group(2))}

    cleaned = re.split(
        r"(?i)\b(2160p|1080p|720p|480p|4k|web[-.]?dl|webrip|bluray|bdrip|hdtv|x264|x265|hevc|h\.?264|h\.?265)\b",
        stem,
    )[0]
    title = re.sub(r"[._]+", " ", cleaned).strip(" -")
    return {"title": title or stem, "season": None, "episode": None}


def check_embedded_subtitles(video_path: Path, lang: str) -> list[str]:
    """Return list of embedded subtitle stream descriptions matching lang (or all if any)."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return []
    cmd = [
        ffprobe,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_streams",
        "-select_streams",
        "s",
        str(video_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not res.stdout.strip():
        return []
    try:
        streams = json.loads(res.stdout).get("streams", [])
    except json.JSONDecodeError:
        return []

    lang_aliases = {
        "es": {"es", "spa", "spanish", "esp", "lat"},
        "en": {"en", "eng", "english"},
    }.get(lang.lower(), {lang.lower()})

    matches: list[str] = []
    for s in streams:
        tags = s.get("tags") or {}
        s_lang = str(tags.get("language", "")).lower()
        s_title = str(tags.get("title", ""))
        if s_lang in lang_aliases or any(a in s_title.lower() for a in lang_aliases):
            matches.append(f"stream #{s.get('index')} ({s_lang or 'unknown'}: {s_title or 'no title'})")
    return matches


def api_request(
    method: str,
    endpoint: str,
    api_key: str,
    user_agent: str,
    token: str | None = None,
    params: dict[str, str | int] | None = None,
    body: dict | None = None,
) -> dict:
    url = f"{API_BASE}{endpoint}"
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"

    headers = {
        "Api-Key": api_key,
        "User-Agent": user_agent,
        "Accept": "application/json",
    }
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            return json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"OpenSubtitles API {e.code} on {endpoint}: {err_body}") from e


def login_opensubtitles(api_key: str, username: str, password: str, user_agent: str) -> str:
    resp = api_request(
        "POST",
        "/login",
        api_key=api_key,
        user_agent=user_agent,
        body={"username": username, "password": password},
    )
    token = resp.get("token")
    if not token:
        raise RuntimeError(f"Login failed, no token returned: {resp}")
    return token


def pick_best_subtitle(items: list[dict], release_stem: str) -> dict | None:
    if not items:
        return None
    stem_tokens = set(re.findall(r"[a-z0-9]+", release_stem.lower()))

    def score(item: dict) -> tuple[int, int, int, int]:
        attrs = item.get("attributes") or {}
        hash_match = 1 if attrs.get("moviehash_match") else 0
        trusted = 1 if attrs.get("from_trusted") else 0
        release = str(attrs.get("release") or "").lower()
        rel_tokens = set(re.findall(r"[a-z0-9]+", release))
        overlap = len(stem_tokens & rel_tokens)
        downloads = int(attrs.get("download_count") or 0)
        return (hash_match, trusted, overlap, downloads)

    valid = [i for i in items if (i.get("attributes") or {}).get("files")]
    if not valid:
        return None
    return max(valid, key=score)


def search_subtitle(
    api_key: str,
    user_agent: str,
    video_path: Path,
    lang: str,
) -> dict | None:
    moviehash, _ = compute_opensubtitles_hash(video_path)
    # 1) Try exact moviehash first
    res = api_request(
        "GET",
        "/subtitles",
        api_key=api_key,
        user_agent=user_agent,
        params={"moviehash": moviehash, "languages": lang},
    )
    best = pick_best_subtitle(res.get("data", []), video_path.stem)
    if best:
        return best

    # 2) Fallback to parsed title (+ season/episode if TV)
    info = parse_media_info(video_path.stem)
    params: dict[str, str | int] = {"query": str(info["title"]), "languages": lang}
    if info["season"] is not None and info["episode"] is not None:
        params["season_number"] = int(info["season"])
        params["episode_number"] = int(info["episode"])

    res = api_request("GET", "/subtitles", api_key=api_key, user_agent=user_agent, params=params)
    return pick_best_subtitle(res.get("data", []), video_path.stem)


def download_file(url: str, dest: Path, user_agent: str) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": user_agent})
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip" or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
    dest.write_bytes(raw)


def find_ffsubsync() -> str | None:
    found = shutil.which("ffsubsync")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / "ffsubsync"
    return str(candidate) if candidate.exists() else None


def extract_embedded_text_sub(video_path: Path, out_srt: Path) -> bool:
    """Extract the first text-based embedded subtitle stream (subrip/ass/mov_text) as SRT."""
    ffprobe = shutil.which("ffprobe")
    ffmpeg = shutil.which("ffmpeg")
    if not ffprobe or not ffmpeg:
        return False
    cmd = [
        ffprobe, "-v", "quiet", "-print_format", "json",
        "-show_streams", "-select_streams", "s", str(video_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not res.stdout.strip():
        return False
    try:
        streams = json.loads(res.stdout).get("streams", [])
    except json.JSONDecodeError:
        return False

    text_codecs = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt"}
    chosen_idx = None
    for s in streams:
        if str(s.get("codec_name", "")).lower() in text_codecs:
            lang = str((s.get("tags") or {}).get("language", "")).lower()
            if lang in {"en", "eng", "es", "spa"}:
                chosen_idx = s.get("index")
                break
            if chosen_idx is None:
                chosen_idx = s.get("index")
    if chosen_idx is None:
        return False

    ext = subprocess.run(
        [ffmpeg, "-y", "-v", "quiet", "-i", str(video_path), "-map", f"0:{chosen_idx}", str(out_srt)],
        capture_output=True, text=True,
    )
    return ext.returncode == 0 and out_srt.exists() and out_srt.stat().st_size > 0


def parse_srt_cues(srt_path: Path) -> list[tuple[int, int, str]]:
    """Parse SRT file into list of (start_ms, end_ms, text)."""
    raw = srt_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n\s*\n", raw.strip())
    ts_re = re.compile(r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})")
    cues: list[tuple[int, int, str]] = []
    for blk in blocks:
        lines = blk.strip().splitlines()
        if not lines:
            continue
        ts_idx = 0
        m = ts_re.search(lines[0])
        if not m and len(lines) > 1:
            ts_idx = 1
            m = ts_re.search(lines[1])
        if not m:
            continue
        h1, m1, s1, ms1, h2, m2, s2, ms2 = (int(x) for x in m.groups())
        start_ms = ((h1 * 3600 + m1 * 60 + s1) * 1000) + ms1
        end_ms = ((h2 * 3600 + m2 * 60 + s2) * 1000) + ms2
        text = "\n".join(lines[ts_idx + 1 :]).strip()
        if text:
            cues.append((start_ms, end_ms, text))
    return cues


def format_ms(ms: int) -> str:
    ms = max(0, ms)
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, milli = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{milli:03d}"


def write_srt_cues(cues: list[tuple[int, int, str]], out_path: Path, offset_ms: int = 0) -> None:
    parts: list[str] = []
    for idx, (s, e, text) in enumerate(cues, 1):
        parts.append(f"{idx}\n{format_ms(s + offset_ms)} --> {format_ms(e + offset_ms)}\n{text}\n")
    out_path.write_text("\n".join(parts), encoding="utf-8")


def split_cues_into_acts(
    cues: list[tuple[int, int, str]], gap_ms: int = 6000, min_cues: int = 20
) -> list[list[tuple[int, int, str]]]:
    if len(cues) < min_cues * 2:
        return [cues]
    acts: list[list[tuple[int, int, str]]] = [[cues[0]]]
    for prev, cur in zip(cues, cues[1:]):
        if cur[0] - prev[1] >= gap_ms:
            acts.append([cur])
        else:
            acts[-1].append(cur)

    # Merge tiny acts into neighbors
    merged: list[list[tuple[int, int, str]]] = []
    for act in acts:
        if merged and len(act) < min_cues:
            merged[-1].extend(act)
        elif merged and len(merged[-1]) < min_cues:
            merged[-1].extend(act)
        else:
            merged.append(act)
    if len(merged) >= 2 and len(merged[-1]) < min_cues:
        merged[-2].extend(merged[-1])
        merged.pop()
    return merged


def run_ffsubsync(video_path: Path, raw_srt: Path, out_srt: Path) -> bool:
    ffs = find_ffsubsync()
    if not ffs:
        raise RuntimeError("ffsubsync not found. Install it with: uv tool install ffsubsync")
    ffmpeg = shutil.which("ffmpeg")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        ref_srt = tmp_dir / "ref_embedded.srt"
        has_ref = extract_embedded_text_sub(video_path, ref_srt)
        ref_target = ref_srt if has_ref else video_path
        if has_ref:
            print("    Using embedded subtitle track as exact reference")

        global_srt = tmp_dir / "global.srt"
        res = subprocess.run([ffs, str(ref_target), "-i", str(raw_srt), "-o", str(global_srt), "--gss"], capture_output=True, text=True)
        if res.returncode != 0 or not global_srt.exists() or global_srt.stat().st_size == 0:
            print(f"  [warn] ffsubsync failed: {res.stderr.strip() or res.stdout.strip()}", file=sys.stderr)
            return False

        if not has_ref:
            shutil.copy2(global_srt, out_srt)
            return True

        cues = parse_srt_cues(global_srt)
        acts = split_cues_into_acts(cues)
        if len(acts) <= 1:
            shutil.copy2(global_srt, out_srt)
            return True

        print(f"    Running piecewise act-by-act sync ({len(acts)} acts)...")
        ref_cues = parse_srt_cues(ref_srt) if has_ref else []
        final_cues: list[tuple[int, int, str]] = []

        for idx, act in enumerate(acts, 1):
            act_start = act[0][0]
            act_end = act[-1][1]
            win_start = max(0, act_start - 45000)
            win_end = act_end + 45000

            act_in = tmp_dir / f"act_{idx}.srt"
            act_out = tmp_dir / f"act_{idx}_out.srt"

            if has_ref:
                ref_slice = [c for c in ref_cues if c[1] >= win_start and c[0] <= win_end]
                if len(ref_slice) < 5:
                    final_cues.extend(act)
                    continue
                ref_slice_path = tmp_dir / f"ref_{idx}.srt"
                write_srt_cues(ref_slice, ref_slice_path)
                write_srt_cues(act, act_in)
                r = subprocess.run([ffs, str(ref_slice_path), "-i", str(act_in), "-o", str(act_out)], capture_output=True, text=True)
                synced_act = parse_srt_cues(act_out) if r.returncode == 0 and act_out.exists() else []
            elif ffmpeg:
                wav_path = tmp_dir / f"audio_{idx}.wav"
                dur_s = (win_end - win_start) / 1000.0
                ext = subprocess.run(
                    [
                        ffmpeg, "-y", "-v", "quiet",
                        "-ss", f"{win_start / 1000.0:.3f}",
                        "-t", f"{dur_s:.3f}",
                        "-i", str(video_path),
                        "-vn", "-ac", "1", "-ar", "16000", str(wav_path),
                    ],
                    capture_output=True, text=True,
                )
                if ext.returncode != 0 or not wav_path.exists():
                    final_cues.extend(act)
                    continue
                write_srt_cues(act, act_in, offset_ms=-win_start)
                r = subprocess.run([ffs, str(wav_path), "-i", str(act_in), "-o", str(act_out)], capture_output=True, text=True)
                raw_synced = parse_srt_cues(act_out) if r.returncode == 0 and act_out.exists() else []
                synced_act = [(s + win_start, e + win_start, t) for s, e, t in raw_synced]
            else:
                synced_act = []

            if len(synced_act) == len(act):
                median_shift = abs(synced_act[len(act) // 2][0] - act[len(act) // 2][0])
                if median_shift <= 25000:
                    final_cues.extend(synced_act)
                    continue
            final_cues.extend(act)

        # Ensure non-decreasing start times across act boundaries
        cleaned: list[tuple[int, int, str]] = []
        for s, e, t in final_cues:
            if cleaned and s < cleaned[-1][1]:
                s = cleaned[-1][1]
                e = max(e, s + 200)
            cleaned.append((s, e, t))
        write_srt_cues(cleaned, out_srt)
        return True


def collect_videos(target: Path) -> list[Path]:
    if target.is_file():
        return [target] if target.suffix.lower() in VIDEO_EXTS else []
    if target.is_dir():
        return sorted(
            p for p in target.rglob("*") if p.is_file() and p.suffix.lower() in VIDEO_EXTS
        )
    raise FileNotFoundError(f"Target not found: {target}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Search, download, and sync subtitles for Kodi.")
    parser.add_argument("target", type=Path, help="Video file or directory containing videos")
    parser.add_argument("--lang", default="es", help="Subtitle language code (default: es)")
    parser.add_argument("--force", action="store_true", help="Overwrite existing .<lang>.srt files")
    parser.add_argument("--no-sync", action="store_true", help="Skip ffsubsync after downloading")
    parser.add_argument("--sync-only", type=Path, help="Only sync an existing .srt file against a single video")
    parser.add_argument("--resync", action="store_true", help="Re-sync existing .<lang>.srt files in-place without downloading")
    parser.add_argument("--env-file", type=Path, default=DEFAULT_ENV_PATH, help="Path to .env credentials")
    parser.add_argument("--dry-run", action="store_true", help="Preview actions without downloading or syncing")
    args = parser.parse_args()

    videos = collect_videos(args.target.expanduser().resolve())
    if not videos:
        print(f"No video files found in {args.target}")
        return 1

    if args.sync_only:
        if len(videos) != 1:
            print("--sync-only requires target to be a single video file", file=sys.stderr)
            return 1
        video = videos[0]
        raw_srt = args.sync_only.expanduser().resolve()
        out_srt = video.with_name(f"{video.stem}.{args.lang}.srt")
        print(f"Syncing {raw_srt.name} -> {out_srt.name}")
        if args.dry_run:
            return 0
        ok = run_ffsubsync(video, raw_srt, out_srt)
        return 0 if ok else 1

    if args.resync:
        failures = 0
        for video in videos:
            out_srt = video.with_name(f"{video.stem}.{args.lang}.srt")
            print(f"\n[{video.name}]")
            if not out_srt.exists():
                print(f"  [skip] Missing {out_srt.name}")
                continue
            if args.dry_run:
                print(f"  Would resync {out_srt.name}")
                continue
            tmp_out = video.with_name(f"{video.stem}.{args.lang}.resync.srt")
            if run_ffsubsync(video, out_srt, tmp_out):
                tmp_out.replace(out_srt)
                print(f"  Re-synced: {out_srt.name}")
            else:
                tmp_out.unlink(missing_ok=True)
                failures += 1
        return 1 if failures else 0

    env = load_env(args.env_file)
    api_key = env.get("OPENSUBTITLES_API_KEY", "")
    username = env.get("OPENSUBTITLES_USERNAME", "")
    password = env.get("OPENSUBTITLES_PASSWORD", "")
    user_agent = env.get("OPENSUBTITLES_USER_AGENT", "KodiSubSync v1.0")

    if not api_key or (not args.dry_run and (not username or not password)):
        print(
            f"Missing OpenSubtitles credentials in {args.env_file}.\n"
            "Required: OPENSUBTITLES_API_KEY, OPENSUBTITLES_USERNAME, OPENSUBTITLES_PASSWORD",
            file=sys.stderr,
        )
        return 2

    token: str | None = None
    if not args.dry_run:
        token = login_opensubtitles(api_key, username, password, user_agent)

    failures = 0
    for video in videos:
        out_srt = video.with_name(f"{video.stem}.{args.lang}.srt")
        print(f"\n[{video.name}]")
        if out_srt.exists() and not args.force:
            print(f"  Already exists: {out_srt.name} (use --force to overwrite)")
            continue

        embedded = check_embedded_subtitles(video, args.lang)
        if embedded:
            print(f"  Note: embedded '{args.lang}' subtitles detected: {', '.join(embedded)}")

        best = search_subtitle(api_key, user_agent, video, args.lang)
        if not best:
            print(f"  [miss] No '{args.lang}' subtitle found on OpenSubtitles.")
            failures += 1
            continue

        attrs = best["attributes"]
        file_info = attrs["files"][0]
        file_id = file_info["file_id"]
        hash_flag = "HASH MATCH" if attrs.get("moviehash_match") else "text/title match"
        print(f"  Found: {attrs.get('release') or file_info.get('file_name')} ({hash_flag})")

        if args.dry_run:
            continue

        dl_resp = api_request(
            "POST",
            "/download",
            api_key=api_key,
            user_agent=user_agent,
            token=token,
            body={"file_id": file_id},
        )
        link = dl_resp.get("link")
        if not link:
            print(f"  [error] No download link returned: {dl_resp}", file=sys.stderr)
            failures += 1
            continue

        raw_srt = video.with_name(f"{video.stem}.{args.lang}.raw.srt")
        download_file(link, raw_srt, user_agent)

        if args.no_sync:
            raw_srt.replace(out_srt)
            print(f"  Saved (unsynced): {out_srt.name}")
        else:
            print("  Running ffsubsync...")
            if run_ffsubsync(video, raw_srt, out_srt):
                raw_srt.unlink(missing_ok=True)
                print(f"  Saved & synced: {out_srt.name}")
            else:
                raw_srt.replace(out_srt)
                print(f"  Saved fallback (sync failed): {out_srt.name}")

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
