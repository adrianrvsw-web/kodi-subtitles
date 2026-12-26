#!/usr/bin/env python3
"""Strict quality-control verifier for Kodi .srt subtitles.

Runs multi-gate checks to eliminate false positives:
  1) Integrity, encoding, language, truncation coverage, and Spain-dialect check
  2) Reference alignment (embedded text sub, --ref SRT, or embedded PGS visual cues)
     with head / 5-min windows / tail checks (not just a global median!)
  3) Structural 1:1 cue-shift detector (catches merged/shifted translations like S03E08)
  4) Isolated speech-onset audio check (catches constant AMZN early-cue offset like S00E01)
  5) Whisper anchor check in head / mid / tail windows via whisper-cli + ggml-base.en.bin
  6) Optional Kodi MyVideos131.db SubtitleDelay/AudioDelay check

Exit codes:
  0 = PASS
  2 = WARN (review required before shipping/copying to USB)
  1 = FAIL (do not ship; re-download, fix shift, or re-sync)
"""

from __future__ import annotations

import argparse
import bisect
import json
import math
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

DEFAULT_WHISPER_MODEL = Path.home() / ".local" / "share" / "whisper" / "ggml-base.en.bin"
DEFAULT_KODI_DB = Path.home() / "Library" / "Application Support" / "Kodi" / "userdata" / "Database" / "MyVideos131.db"

TS_RE = re.compile(
    r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})"
)
MOJIBAKE_RE = re.compile(r"(?:Ã[\x80-\xbf]|Â[\xa0-\xbf]|ï¿½|\ufffd)")

EN_STOP = {
    "the", "and", "that", "have", "for", "not", "with", "you", "this",
    "but", "from", "they", "would", "there", "what", "about", "which",
}
ES_STOP = {
    "que", "de", "la", "el", "en", "no", "un", "una", "por", "con",
    "para", "es", "pero", "los", "las", "su", "como", "más",
}
# Strict Spain-Spanish markers (words rarely used neutrally in LatAm)
SPAIN_TERMS = [
    "vosotros", "vosotras", "vuestro", "vuestra", "vuestros", "vuestras",
    "sois", "habéis", "estáis", "queréis", "podéis", "sabéis", "tenéis",
    "hacéis", "decís", "vais", "mirad", "escuchad", "ordenador", "móvil",
    "gilipollas", "capullo", "hostia", "ostia", "cojones", "joder", "coño",
]


def fmt_ts(sec: float) -> str:
    sec = max(0.0, sec)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60
    return f"{h:02d}:{m:02d}:{s:06.3f}"


def parse_srt(path: Path) -> tuple[str, str, list[dict]]:
    raw = path.read_bytes()
    enc = "utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8"
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        enc = "cp1252"
        text = raw.decode("cp1252", errors="replace")

    blocks = re.split(r"\r?\n\r?\n+", text.strip())
    cues: list[dict] = []
    for b in blocks:
        lines = [ln.rstrip("\r") for ln in b.splitlines()]
        if len(lines) < 2:
            continue
        ts_idx = 1 if "-->" in lines[1] else (0 if "-->" in lines[0] else -1)
        if ts_idx == -1:
            continue
        m = TS_RE.search(lines[ts_idx])
        if not m:
            continue
        g = list(map(int, m.groups()))
        start = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000.0
        end = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000.0
        idx_str = lines[0].strip() if ts_idx == 1 else ""
        body = "\n".join(lines[ts_idx + 1 :])
        cues.append({
            "idx": idx_str,
            "ts_line": lines[ts_idx].strip(),
            "start": start,
            "end": end,
            "text": body,
        })
    return enc, text, cues


def ffprobe_json(video_path: Path, extra_args: list[str]) -> dict:
    ffprobe = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
    cmd = [ffprobe, "-v", "error", "-print_format", "json", *extra_args, str(video_path)]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not res.stdout.strip():
        return {}
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError:
        return {}


def get_video_info(video_path: Path) -> tuple[float, list[dict]]:
    data = ffprobe_json(video_path, ["-show_format", "-show_streams"])
    dur = float((data.get("format") or {}).get("duration") or 0.0)
    streams = data.get("streams") or []
    return dur, streams


def pick_embedded_sub(streams: list[dict]) -> tuple[str | None, int | None]:
    """Return ('text'|'pgs'|None, stream_index) preferring non-SDH English text sub."""
    text_codecs = {"subrip", "ass", "ssa", "mov_text", "webvtt"}
    text_cands = []
    pgs_cands = []
    for s in streams:
        if s.get("codec_type") != "subtitle":
            continue
        codec = str(s.get("codec_name") or "").lower()
        tags = s.get("tags") or {}
        lang = str(tags.get("language") or "").lower()
        title = str(tags.get("title") or "").lower()
        idx = int(s["index"])
        is_en = lang in {"en", "eng", "english", ""}
        is_sdh = "sdh" in title or "hi" in title.split()
        if codec in text_codecs:
            text_cands.append((0 if is_en else 1, 1 if is_sdh else 0, idx))
        elif codec == "hdmv_pgs_subtitle":
            pgs_cands.append((0 if is_en else 1, 1 if is_sdh else 0, idx))
    if text_cands:
        text_cands.sort()
        return "text", text_cands[0][2]
    if pgs_cands:
        pgs_cands.sort()
        return "pgs", pgs_cands[0][2]
    return None, None


def extract_pgs_starts(video_path: Path, stream_idx: int) -> list[float]:
    ffprobe = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
    cmd = [
        ffprobe, "-v", "error", "-select_streams", str(stream_idx),
        "-show_packets", "-show_entries", "packet=pts_time,size",
        "-of", "csv=p=0", str(video_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        return []
    starts: list[float] = []
    for line in res.stdout.splitlines():
        parts = line.split(",")
        if len(parts) < 2:
            continue
        try:
            pts, sz = float(parts[0]), int(parts[1])
        except ValueError:
            continue
        if sz > 1000 and (not starts or pts - starts[-1] > 0.25):
            starts.append(pts)
    return starts


def check_integrity(
    enc: str,
    full_text: str,
    cues: list[dict],
    lang: str,
    video_dur: float,
    ignore_phrases: list[str] | None = None,
) -> tuple[str, list[str], dict]:
    status = "PASS"
    notes: list[str] = []

    def bump(level: str) -> None:
        nonlocal status
        order = {"PASS": 0, "WARN": 1, "FAIL": 2}
        if order[level] > order[status]:
            status = level

    if not cues:
        return "FAIL", ["No valid SRT cues parsed"], {"cues": 0}

    order_err = sum(1 for i in range(1, len(cues)) if cues[i]["start"] < cues[i - 1]["start"])
    neg_dur = sum(1 for c in cues if c["end"] <= c["start"])
    empty = sum(1 for c in cues if not c["text"].strip())
    bad_dur = sum(1 for c in cues if (c["end"] - c["start"]) > 20.0)
    mojibake = MOJIBAKE_RE.findall(full_text)

    if enc not in {"utf-8", "utf-8-sig"}:
        bump("WARN")
        notes.append(f"Non-UTF-8 encoding detected ({enc}); convert to UTF-8 for Kodi")
    if mojibake:
        bump("FAIL")
        notes.append(f"Mojibake detected ({len(mojibake)} hits): {mojibake[:5]}")
    if order_err:
        bump("FAIL")
        notes.append(f"Out-of-order cues: {order_err}")
    if neg_dur:
        bump("FAIL")
        notes.append(f"Zero/negative duration cues: {neg_dur}")
    if empty:
        bump("FAIL")
        notes.append(f"Empty text cues: {empty}")
    if bad_dur > 5:
        bump("WARN")
        notes.append(f"Cues longer than 20s: {bad_dur}")

    # Language check (strip configured/detected title phrases before stopword count)
    body_all = " ".join(c["text"] for c in cues)
    body_lang = body_all
    for phrase in (ignore_phrases or []):
        p_clean = phrase.strip()
        if len(p_clean) >= 4:
            body_lang = re.sub(rf"\b{re.escape(p_clean)}\b", " ", body_lang, flags=re.I)
    words = re.findall(r"[a-zA-ZáéíóúüñÁÉÍÓÚÜÑ]+", body_lang.lower())
    en_words = [w for w in words if w in EN_STOP]
    en_cnt = len(en_words)
    en_distinct = len(set(en_words))
    es_cnt = sum(1 for w in words if w in ES_STOP)

    if lang == "es":
        if es_cnt < 15 or en_cnt > max(10, es_cnt * 0.25):
            bump("FAIL")
            notes.append(f"Language mismatch: en_stop={en_cnt}, es_stop={es_cnt} (expected Spanish)")
        elif en_cnt > 5 and en_distinct >= 3:
            bump("WARN")
            notes.append(f"Possible English leaks: en_stop={en_cnt} ({en_distinct} distinct), es_stop={es_cnt}")
    elif lang == "en":
        if en_cnt < 15 or es_cnt > max(10, en_cnt * 0.25):
            bump("FAIL")
            notes.append(f"Language mismatch: en_stop={en_cnt}, es_stop={es_cnt} (expected English)")

    # Coverage check (catch truncated files like S01E04 stopping at 04:11)
    span_start = cues[0]["start"]
    span_end = cues[-1]["end"]
    coverage = (span_end / video_dur) if video_dur > 0 else 0.0
    if video_dur > 180 and span_end < video_dur * 0.78:
        bump("FAIL")
        notes.append(
            f"Truncated subtitle? Ends at {fmt_ts(span_end)} vs video {fmt_ts(video_dur)} ({coverage*100:.1f}%)"
        )
    elif video_dur > 180 and span_end < video_dur * 0.88:
        bump("WARN")
        notes.append(
            f"Short tail coverage: ends at {fmt_ts(span_end)} vs video {fmt_ts(video_dur)} ({coverage*100:.1f}%)"
        )

    # Spain dialect markers (informational warning)
    spain_hits: dict[str, list[str]] = {}
    if lang == "es":
        for term in SPAIN_TERMS:
            ms = [m.group(0) for m in re.finditer(rf".{{0,18}}\b{term}\b.{{0,18}}", body_all, re.I)]
            if ms:
                spain_hits[term] = ms[:2]
        total_spain = sum(len(v) for v in spain_hits.values())
        if len(spain_hits) >= 3 or total_spain >= 5:
            bump("WARN")
            notes.append(f"Spain-Spanish markers ({len(spain_hits)} terms): {list(spain_hits.keys())[:8]}")

    info = {
        "encoding": enc,
        "cues": len(cues),
        "span": f"{fmt_ts(span_start)} .. {fmt_ts(span_end)}",
        "video_dur": fmt_ts(video_dur) if video_dur > 0 else "unknown",
        "coverage_pct": round(coverage * 100, 1) if video_dur > 0 else None,
        "order_err": order_err,
        "neg_dur": neg_dur,
        "empty": empty,
        "mojibake": len(mojibake),
        "en_stop": en_cnt,
        "es_stop": es_cnt,
        "spain_markers": spain_hits,
    }
    return status, notes, info


def check_ref_alignment(
    es_cues: list[dict],
    ref_starts: list[float],
    ref_end: float | None,
    video_dur: float,
    label: str,
) -> tuple[str, list[str], dict]:
    if not ref_starts:
        return "PASS", ["No reference timestamps available"], {}

    status = "PASS"
    notes: list[str] = []

    def bump(level: str) -> None:
        nonlocal status
        order = {"PASS": 0, "WARN": 1, "FAIL": 2}
        if order[level] > order[status]:
            status = level

    # Compare every cue start against nearest ref start
    diffs: list[tuple[float, float, str]] = []
    for c in es_cues:
        s = c["start"]
        j = bisect.bisect_left(ref_starts, s)
        cands = ([ref_starts[j - 1]] if j > 0 else []) + ([ref_starts[j]] if j < len(ref_starts) else [])
        best = min(cands, key=lambda x: abs(x - s))
        diffs.append((s, s - best, c["text"].replace("\n", " / ")[:45]))

    abs_d = sorted(abs(d[1]) for d in diffs)
    med = abs_d[len(abs_d) // 2]
    p90 = abs_d[int(0.90 * (len(abs_d) - 1))]
    mx = abs_d[-1]
    worst = max(diffs, key=lambda x: abs(x[1]))

    if med > 0.40:
        bump("FAIL")
        notes.append(f"Global median diff vs {label} too high: {med:.3f}s")
    if p90 > 0.80:
        bump("WARN")
        notes.append(f"p90 diff vs {label} high: {p90:.3f}s (check non-matching/song cues or drift)")
    if mx > 2.50:
        bump("WARN")
        notes.append(f"Max outlier vs {label}: {worst[1]:+.3f}s at {fmt_ts(worst[0])} | {worst[2]}")

    # Check head (0..120s), tail (last 180s), and 5-min blocks
    dur = video_dur or (ref_end or es_cues[-1]["end"])
    windows: list[tuple[str, float, float]] = [("head(0-2m)", 0.0, 120.0)]
    for b in range(0, int(dur // 300) + 1):
        windows.append((f"{b*5:02d}-{(b+1)*5:02d}m", b * 300.0, (b + 1) * 300.0))
    windows.append(("tail(last3m)", max(0.0, dur - 180.0), dur + 60.0))

    win_report = []
    for name, t0, t1 in windows:
        sub = [d[1] for d in diffs if t0 <= d[0] < t1]
        if not sub:
            continue
        sub_s = sorted(sub)
        smed = sub_s[len(sub_s) // 2]
        sabs = sorted(abs(x) for x in sub)
        p90w = sabs[int(0.90 * (len(sabs) - 1))]
        flag = ""
        if abs(smed) > 0.50:
            bump("FAIL" if name in {"head(0-2m)", "tail(last3m)"} or abs(smed) > 0.80 else "WARN")
            flag = "BAD"
            notes.append(f"Window {name} shifted median={smed:+.3f}s (n={len(sub)})")
        elif p90w > 1.20 and name in {"head(0-2m)", "tail(last3m)"}:
            bump("WARN")
            flag = "WARN"
            notes.append(f"Window {name} has tail/head spread p90={p90w:.3f}s (n={len(sub)})")
        win_report.append({"window": name, "n": len(sub), "signed_med": round(smed, 3), "p90_abs": round(p90w, 3), "flag": flag})

    return status, notes, {
        "ref_source": label,
        "median_abs": round(med, 3),
        "p90_abs": round(p90, 3),
        "max_abs": round(mx, 3),
        "windows": win_report,
    }


def check_structural_1to1(es_cues: list[dict], ref_cues: list[dict]) -> tuple[str, list[str], dict]:
    if len(es_cues) != len(ref_cues):
        return "PASS", [f"Non-1:1 cue count (ES={len(es_cues)} vs EN={len(ref_cues)}); skipping 1:1 shift check"], {
            "mode": "non-1:1",
            "es_cues": len(es_cues),
            "ref_cues": len(ref_cues),
        }

    status = "PASS"
    notes: list[str] = []
    idx_mismatch = sum(1 for i in range(len(es_cues)) if es_cues[i]["idx"] != ref_cues[i]["idx"])
    ts_mismatch = sum(1 for i in range(len(es_cues)) if abs(es_cues[i]["start"] - ref_cues[i]["start"]) > 0.002)

    flags = []
    for i, (ec, nc) in enumerate(zip(es_cues, ref_cues)):
        et, nt = ec["text"].strip(), nc["text"].strip()
        reasons = []
        if ("♪" in nt) != ("♪" in et):
            reasons.append("music")
        if bool(re.match(r"^\[.*\]$", nt)) != bool(re.match(r"^\[.*\]$", et)):
            reasons.append("bracket")
        if ("?" in nt) != ("?" in et):
            reasons.append("qmark")
        if (len(re.findall(r"(?:^|\n)-\s", nt)) >= 2) != (len(re.findall(r"(?:^|\n)-\s", et)) >= 2):
            reasons.append("2dash")
        if len(nt) > 0 and len(et) > 0 and max(len(nt), len(et)) > 15:
            ratio = len(et) / len(nt)
            if ratio > 2.6 or ratio < 0.35:
                reasons.append(f"len({len(nt)}->{len(et)})")
        if reasons:
            flags.append((i + 1, fmt_ts(ec["start"]), reasons, nt.replace("\n", " / ")[:38], et.replace("\n", " / ")[:38]))

    clusters = []
    for fl in flags:
        if clusters and fl[0] - clusters[-1][-1][0] <= 5:
            clusters[-1].append(fl)
        else:
            clusters.append([fl])
    shift_clusters = [c for c in clusters if len(c) >= 3]

    if shift_clusters:
        status = "FAIL"
        for cl in shift_clusters:
            notes.append(f"Cue-shift cluster #{cl[0][0]}..#{cl[-1][0]} ({cl[0][1]}..{cl[-1][1]}, {len(cl)} flags)")
    elif idx_mismatch or ts_mismatch:
        status = "WARN"
        notes.append(f"1:1 timestamp/index mismatch: idx={idx_mismatch}, ts={ts_mismatch}")

    return status, notes, {
        "mode": "1:1",
        "idx_mismatch": idx_mismatch,
        "ts_mismatch": ts_mismatch,
        "raw_flags": len(flags),
        "shift_clusters": len(shift_clusters),
        "cluster_samples": [[x for x in cl[:4]] for cl in shift_clusters[:3]],
    }


def check_speech_onsets(video_path: Path, cues: list[dict], tmp_dir: Path) -> tuple[str, list[str], dict]:
    ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    iso = [i for i in range(1, len(cues)) if cues[i]["start"] - cues[i - 1]["end"] >= 0.45]
    if len(iso) < 5:
        return "PASS", [f"Too few isolated post-pause cues ({len(iso)}) for onset test"], {"isolated_cues": len(iso)}

    wav = tmp_dir / "onset_16k.wav"
    res = subprocess.run(
        [ffmpeg, "-y", "-v", "error", "-i", str(video_path), "-vn", "-ac", "1", "-ar", "16000", str(wav)],
        capture_output=True, text=True,
    )
    if res.returncode != 0 or not wav.exists():
        return "WARN", ["Could not decode audio for onset check"], {}

    with wave.open(str(wav), "rb") as w:
        sr = w.getframerate()
        n = w.getnframes()
        raw = w.readframes(n)
    samples = struct.unpack(f"<{n}h", raw)
    step = sr // 50  # 20ms
    rms = [math.sqrt(sum(x * x for x in samples[i : i + step]) / step) for i in range(0, n - step, step)]
    wav.unlink(missing_ok=True)

    sorted_rms = sorted(rms)
    p10 = sorted_rms[int(0.10 * len(sorted_rms))]
    p50 = sorted_rms[int(0.50 * len(sorted_rms))]
    thr = max(p10 * 3.5, p50 * 0.45, 220.0)

    deltas: list[tuple[float, float]] = []  # (cue_start, audio_onset - cue_start)
    for i in iso:
        c = cues[i]
        if "♪" in c["text"] or "[" in c["text"]:
            continue
        idx = int(c["start"] / 0.02)
        if idx < 25 or idx + 60 >= len(rms):
            continue
        for k in range(idx - 25, idx + 55):
            if rms[k] > thr and rms[k + 1] > thr and max(rms[k - 8 : k]) < thr * 0.85:
                deltas.append((c["start"], k * 0.02 - c["start"]))
                break

    if len(deltas) < 5:
        return "PASS", [f"Too few clean silent-to-speech onsets ({len(deltas)})"], {"clean_onsets": len(deltas)}

    vals = sorted(d[1] for d in deltas)
    p25 = vals[int(0.25 * len(vals))]
    med = vals[len(vals) // 2]
    p75 = vals[int(0.75 * len(vals))]

    status = "PASS"
    notes: list[str] = []
    if abs(med) > 0.40:
        status = "FAIL"
        direction = "EARLY (shift +)" if med > 0 else "LATE (shift -)"
        notes.append(
            f"Speech-onset offset detected! median(audio-sub)={med:+.3f}s -> subtitles are {direction}; suggested shift={med:+.3f}s"
        )
    elif abs(med) > 0.25:
        status = "WARN"
        direction = "EARLY (shift +)" if med > 0 else "LATE (shift -)"
        notes.append(
            f"Mild speech-onset offset: median(audio-sub)={med:+.3f}s ({direction})"
        )

    blocks = []
    max_t = int(cues[-1]["end"] // 300) + 1
    for b in range(max_t):
        sub = sorted(d[1] for d in deltas if b * 300 <= d[0] < (b + 1) * 300)
        if not sub:
            continue
        bmed = sub[len(sub) // 2]
        blocks.append({"block": f"{b*5:02d}-{(b+1)*5:02d}m", "n": len(sub), "med": round(bmed, 3)})
        if len(sub) >= 3 and abs(bmed) > 0.45 and status == "PASS":
            status = "WARN"
            notes.append(f"Onset drift in {b*5:02d}-{(b+1)*5:02d}m: median={bmed:+.3f}s (n={len(sub)})")

    return status, notes, {
        "isolated_cues": len(iso),
        "clean_onsets": len(deltas),
        "p25": round(p25, 3),
        "median_audio_minus_sub": round(med, 3),
        "p75": round(p75, 3),
        "blocks": blocks,
    }


def check_whisper_anchors(
    video_path: Path,
    cues: list[dict],
    video_dur: float,
    model_path: Path,
    tmp_dir: Path,
) -> tuple[str, list[str], dict]:
    whisper_cli = shutil.which("whisper-cli") or "/opt/homebrew/bin/whisper-cli"
    ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    if not Path(whisper_cli).exists() or not model_path.exists():
        return "PASS", ["Whisper anchor skipped (whisper-cli or model missing)"], {"skipped": True}

    # Pick 3 dialogue cues (head ~5%, mid ~50%, tail ~92%) skipping music/bracket cues
    dialogue = [c for c in cues if "♪" not in c["text"] and not re.match(r"^\[.*\]$", c["text"].strip())]
    if len(dialogue) < 3:
        return "PASS", ["Too few dialogue cues for whisper anchor"], {}

    picks = [
        ("head", dialogue[min(len(dialogue) - 1, max(0, int(0.03 * len(dialogue))))]),
        ("mid", dialogue[len(dialogue) // 2]),
        ("tail", dialogue[min(len(dialogue) - 1, int(0.95 * len(dialogue)))]),
    ]
    anchors = []
    for name, cue in picks:
        t0 = max(0.0, cue["start"] - 4.0)
        dur = 22.0
        if video_dur > 0:
            dur = min(dur, max(5.0, video_dur - t0))
        wav = tmp_dir / f"w_{name}.wav"
        out_base = tmp_dir / f"w_{name}"
        subprocess.run(
            [ffmpeg, "-y", "-v", "error", "-ss", f"{t0:.3f}", "-t", f"{dur:.3f}",
             "-i", str(video_path), "-vn", "-ac", "1", "-ar", "16000", str(wav)],
            capture_output=True,
        )
        if not wav.exists():
            continue
        res = subprocess.run(
            [whisper_cli, "-m", str(model_path), "-f", str(wav), "-l", "en",
             "-oj", "-of", str(out_base), "-np", "-t", "4"],
            capture_output=True, text=True,
        )
        jf = tmp_dir / f"w_{name}.json"
        if res.returncode != 0 or not jf.exists():
            continue
        try:
            segs = json.loads(jf.read_text(encoding="utf-8")).get("transcription", [])
        except json.JSONDecodeError:
            continue
        w_lines = []
        for s in segs:
            txt = (s.get("text") or "").strip()
            if not txt or txt.startswith("["):
                continue
            off = s.get("offsets") or {}
            ws = t0 + off.get("from", 0) / 1000.0
            we = t0 + off.get("to", 0) / 1000.0
            w_lines.append({"start": round(ws, 3), "end": round(we, 3), "text": txt[:70]})
        c_lines = [
            {"start": round(c["start"], 3), "end": round(c["end"], 3), "text": c["text"].replace("\n", " / ")[:70]}
            for c in cues if t0 <= c["start"] <= t0 + dur
        ][:5]
        anchors.append({
            "window": name,
            "range": f"{fmt_ts(t0)} .. {fmt_ts(t0 + dur)}",
            "whisper_en": w_lines[:5],
            "sub_cues": c_lines,
        })
        wav.unlink(missing_ok=True)
        jf.unlink(missing_ok=True)

    return "PASS", [f"Captured {len(anchors)} whisper anchor windows (head/mid/tail) for spot-check"], {"anchors": anchors}


def check_kodi_delay(video_path: Path, db_path: Path) -> list[dict]:
    if not db_path.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        cur = conn.cursor()
        rows = cur.execute(
            "SELECT f.strFilename, s.SubtitleDelay, s.AudioDelay, s.SubtitlesOn "
            "FROM settings s JOIN files f ON f.idFile = s.idFile "
            "WHERE f.strFilename = ?",
            (video_path.name,),
        ).fetchall()
        conn.close()
        return [
            {"file": r[0], "SubtitleDelay": r[1], "AudioDelay": r[2], "SubtitlesOn": r[3]}
            for r in rows
            if (r[1] or 0) != 0 or (r[2] or 0) != 0
        ]
    except sqlite3.Error:
        return []


def combine_status(statuses: list[str]) -> str:
    if "FAIL" in statuses:
        return "FAIL"
    if "WARN" in statuses:
        return "WARN"
    return "PASS"


def main() -> int:
    ap = argparse.ArgumentParser(description="Multi-gate QC verifier for Kodi SRT subtitles.")
    ap.add_argument("video", type=Path, help="Path to the video file (.mkv/.mp4)")
    ap.add_argument("srt", type=Path, help="Path to the subtitle file (.srt)")
    ap.add_argument("--lang", default="es", help="Expected subtitle language (default: es)")
    ap.add_argument("--ref", type=Path, default=None, help="Optional reference English SRT")
    ap.add_argument("--no-onset", action="store_true", help="Skip isolated speech-onset check")
    ap.add_argument("--whisper", action="store_true", help="Run head/mid/tail Whisper audio anchor check")
    ap.add_argument("--whisper-model", type=Path, default=DEFAULT_WHISPER_MODEL)
    ap.add_argument("--kodi-db", type=Path, default=DEFAULT_KODI_DB)
    ap.add_argument(
        "--ignore-phrase",
        action="append",
        default=[],
        help="Repeatable phrase (e.g., show title) ignored during language stopword check",
    )
    ap.add_argument("--json", action="store_true", help="Output JSON report")
    args = ap.parse_args()

    if not args.video.exists() or not args.srt.exists():
        print(f"ERROR: missing file: video={args.video.exists()} srt={args.srt.exists()}", file=sys.stderr)
        return 1

    enc, full_text, cues = parse_srt(args.srt)
    video_dur, streams = get_video_info(args.video)

    results: dict = {
        "video": str(args.video),
        "srt": str(args.srt),
        "gates": {},
    }
    statuses: list[str] = []

    # Automatically ignore the video's clean title (TV show or movie stem) when checking stopwords
    ignore_phrases = list(args.ignore_phrase)
    stem_clean = re.split(
        r"(?i)\b(S\d{1,2}E\d{1,2}|\d{1,2}x\d{1,2}|2160p|1080p|720p|480p|4k|web[-.]?dl|bluray)\b",
        args.video.stem,
    )[0]
    stem_title = re.sub(r"[._]+", " ", stem_clean).strip(" -()")
    if len(stem_title.split()) >= 2:
        ignore_phrases.append(stem_title)

    # Gate 1: integrity, encoding, language, coverage, dialect
    st1, n1, i1 = check_integrity(enc, full_text, cues, args.lang, video_dur, ignore_phrases)
    results["gates"]["integrity"] = {"status": st1, "notes": n1, "data": i1}
    statuses.append(st1)

    with tempfile.TemporaryDirectory(prefix="qc_sub_") as td:
        tmp_dir = Path(td)

        # Gate 2 & 3: reference alignment + structural 1:1 shift check
        ref_cues: list[dict] = []
        ref_starts: list[float] = []
        ref_label = ""
        ref_end: float | None = None

        if args.ref and args.ref.exists():
            _, _, ref_cues = parse_srt(args.ref)
            ref_starts = [c["start"] for c in ref_cues]
            ref_end = ref_cues[-1]["end"] if ref_cues else None
            ref_label = f"file:{args.ref.name}"
        else:
            kind, s_idx = pick_embedded_sub(streams)
            if kind == "text" and s_idx is not None:
                ext_srt = tmp_dir / "embedded_ref.srt"
                ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
                subprocess.run([ffmpeg, "-y", "-v", "error", "-i", str(args.video), "-map", f"0:{s_idx}", str(ext_srt)])
                if ext_srt.exists():
                    _, _, ref_cues = parse_srt(ext_srt)
                    ref_starts = [c["start"] for c in ref_cues]
                    ref_end = ref_cues[-1]["end"] if ref_cues else None
                    ref_label = f"embedded_text:stream#{s_idx}"
            elif kind == "pgs" and s_idx is not None:
                ref_starts = extract_pgs_starts(args.video, s_idx)
                ref_end = ref_starts[-1] if ref_starts else None
                ref_label = f"embedded_pgs:stream#{s_idx}"

        if ref_starts:
            st2, n2, i2 = check_ref_alignment(cues, ref_starts, ref_end, video_dur, ref_label)
            results["gates"]["ref_alignment"] = {"status": st2, "notes": n2, "data": i2}
            statuses.append(st2)

        if ref_cues:
            st3, n3, i3 = check_structural_1to1(cues, ref_cues)
            results["gates"]["structural_1to1"] = {"status": st3, "notes": n3, "data": i3}
            statuses.append(st3)

        # Gate 4: isolated speech-onset check (catches constant AMZN offset!)
        if not args.no_onset:
            st4, n4, i4 = check_speech_onsets(args.video, cues, tmp_dir)
            results["gates"]["speech_onset"] = {"status": st4, "notes": n4, "data": i4}
            statuses.append(st4)

            # Reconcile constant offset vs embedded text ref when real audio speech onset PASSes!
            if (
                st4 == "PASS"
                and i4.get("clean_onsets", 0) >= 10
                and abs(i4.get("median_audio_minus_sub", 9.0)) <= 0.15
                and "ref_alignment" in results["gates"]
                and results["gates"]["ref_alignment"]["status"] in {"WARN", "FAIL"}
            ):
                ra = results["gates"]["ref_alignment"]
                wins = [w["signed_med"] for w in ra["data"].get("windows", []) if w.get("n", 0) >= 5]
                if wins and (max(wins) - min(wins)) <= 0.10:
                    shift_val = sum(wins) / len(wins)
                    ra["status"] = "PASS"
                    ra["notes"] = [
                        f"Constant {shift_val:+.3f}s offset vs {ra['data']['ref_source']} "
                        f"confirmed audio-accurate by speech_onset (median={i4['median_audio_minus_sub']:+.3f}s, n={i4['clean_onsets']})"
                    ]
                    if "structural_1to1" in results["gates"]:
                        s11 = results["gates"]["structural_1to1"]
                        if s11["data"].get("idx_mismatch") == 0 and s11["data"].get("shift_clusters") == 0:
                            s11["status"] = "PASS"
                            s11["notes"] = ["1:1 indices & structure intact (constant audio-verified shift applied)"]
                    statuses = [g["status"] for g in results["gates"].values()]

        # Gate 5: Whisper anchor spot-check (head / mid / tail)
        # Run automatically when explicitly requested OR when no text ref exists OR onset/ref warned/failed
        auto_whisper = (
            args.whisper
            or (not ref_cues)
            or (combine_status(statuses) in {"WARN", "FAIL"})
        )
        if auto_whisper and args.whisper_model.exists():
            st5, n5, i5 = check_whisper_anchors(args.video, cues, video_dur, args.whisper_model, tmp_dir)
            results["gates"]["whisper_anchors"] = {"status": st5, "notes": n5, "data": i5}
            statuses.append(st5)

    # Gate 6: Kodi DB delay check
    kodi_delays = check_kodi_delay(args.video, args.kodi_db)
    if kodi_delays:
        results["gates"]["kodi_delay"] = {
            "status": "WARN",
            "notes": [f"Non-zero Kodi delay stored for file: {kodi_delays}"],
            "data": kodi_delays,
        }
        statuses.append("WARN")

    overall = combine_status(statuses)
    results["overall"] = overall

    if args.json:
        print(json.dumps(results, indent=2, ensure_ascii=False))
    else:
        print(f"=== QC REPORT: {overall} ===")
        print(f"Video: {args.video.name} ({fmt_ts(video_dur)})")
        print(f"SRT:   {args.srt.name} ({i1.get('cues')} cues, {i1.get('encoding')}, span {i1.get('span')})")
        for gname, g in results["gates"].items():
            print(f"\n[{g['status']}] {gname}")
            for note in g["notes"]:
                print(f"  - {note}")
            d = g["data"]
            if gname == "integrity":
                print(f"  stats: en_stop={d['en_stop']} es_stop={d['es_stop']} coverage={d['coverage_pct']}% order_err={d['order_err']} neg_dur={d['neg_dur']} mojibake={d['mojibake']}")
                if d.get("spain_markers"):
                    print(f"  spain_samples: {d['spain_markers']}")
            elif gname == "ref_alignment":
                print(f"  stats: ref={d['ref_source']} median={d['median_abs']}s p90={d['p90_abs']}s max={d['max_abs']}s")
                for w in d.get("windows", []):
                    if w["flag"] or w["window"] in {"head(0-2m)", "tail(last3m)"}:
                        print(f"    {w['window']:13s} n={w['n']:3d} med={w['signed_med']:+.3f}s p90={w['p90_abs']:.3f}s {w['flag']}")
            elif gname == "structural_1to1" and d.get("mode") == "1:1":
                print(f"  stats: idx_mismatch={d['idx_mismatch']} ts_mismatch={d['ts_mismatch']} raw_flags={d['raw_flags']} shift_clusters={d['shift_clusters']}")
            elif gname == "speech_onset" and "median_audio_minus_sub" in d:
                print(f"  stats: n={d['clean_onsets']}/{d['isolated_cues']} p25={d['p25']:+.3f}s median={d['median_audio_minus_sub']:+.3f}s p75={d['p75']:+.3f}s")
                for b in d.get("blocks", []):
                    print(f"    {b['block']} n={b['n']:2d} med={b['med']:+.3f}s")
            elif gname == "whisper_anchors" and d.get("anchors"):
                for a in d["anchors"]:
                    print(f"  ({a['window']} {a['range']})")
                    for wl in a["whisper_en"][:3]:
                        print(f"    EN-ASR {fmt_ts(wl['start'])}: {wl['text']}")
                    for cl in a["sub_cues"][:3]:
                        print(f"    SRT    {fmt_ts(cl['start'])}: {cl['text']}")

    return {"PASS": 0, "WARN": 2, "FAIL": 1}[overall]


if __name__ == "__main__":
    raise SystemExit(main())
