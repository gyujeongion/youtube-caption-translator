"""Download caption tracks that are already on a YouTube video as SRT files.

    python3 download_caption.py --video <videoId> --lang en --out video.en.srt
    python3 download_caption.py --video <videoId> --all --out-dir <folder>   # every track -> <videoId>.<lang>.srt
    python3 download_caption.py --video <videoId> --all --out-dir <folder> --dry-run
    python3 download_caption.py --video <videoId> --public --out-dir <folder>   # public video, no quota (needs yt-dlp)

Used by the multi-language expansion (step 7 in SKILL.md): the reviewed pivot-language
track that is already published is the timing and meaning skeleton for every other
language, so you do not need the original editor SRT on disk.

Only works for videos on the authorized channel (captions.download needs owner access).
Auto-generated (ASR) tracks are skipped unless --include-asr is given, and are saved as
<videoId>.<lang>.asr.srt. --lang prefers the uploaded track and falls back to the ASR one.

Quota: captions.list 50 units + captions.download 200 units per track.
--token follows the same convention as upload_caption.py.
"""
from __future__ import annotations

import argparse
import os
import pathlib
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _common as C  # noqa: E402
from upload_caption import QUOTA_DOWNLOAD, QUOTA_LIST, access_token, download, find_track, is_asr, list_tracks  # noqa: E402

TRACK_LANG = re.compile(r"[A-Za-z]{2,3}(?:-(?:[A-Z]{2}|[A-Z][a-z]{3}|\d{3})(?=-|$))?")


def public_tracks(video: str) -> dict[str, bytes]:
    """{language: SRT bytes} of the uploaded captions of a public video, through yt-dlp (no API quota)."""
    tool = C.find_ytdlp()
    if not tool:
        raise SystemExit("error: --public needs yt-dlp")
    with tempfile.TemporaryDirectory() as d:
        r = subprocess.run([*tool, "-q", "--no-warnings", "--skip-download", "--write-subs", "--sub-langs", "all,-live_chat",
                            "--sub-format", "srt", "-o", os.path.join(d, "x"), "--", video], capture_output=True, timeout=180)
        if r.returncode:
            raise SystemExit("error: yt-dlp: " + r.stderr.decode("utf-8", "replace").strip()[-300:])
        # YouTube appends a track id to the language: x.zh-TW-AbCd-EfGh123.srt
        return {TRACK_LANG.match(p.name[2:-4]).group(): p.read_bytes() for p in sorted(pathlib.Path(d).glob("x.*.srt"))}


def pick_tracks(tracks: list[dict], lang: str | None, include_asr: bool) -> list[dict]:
    """Filter the captions.list items: one language, or all (ASR skipped unless asked)."""
    out = []
    for t in tracks:
        s = t.get("snippet", {})
        if is_asr(t) and not include_asr:
            continue
        if lang and s.get("language") != lang:
            continue
        out.append(t)
    return out


def main(argv: list[str] | None = None) -> int:
    C.setup_utf8_io()
    ap = argparse.ArgumentParser(description="Download a video's caption tracks as SRT.")
    ap.add_argument("--video", required=True)
    ap.add_argument("--token", default=None,
                    help="token filename or path (default: prefs token_file, else my_channel_token.json)")
    ap.add_argument("--lang", help="language code of the one track to download")
    ap.add_argument("--out", help="output path for --lang (default: <videoId>.<lang>.srt)")
    ap.add_argument("--all", action="store_true", help="download every track into --out-dir")
    ap.add_argument("--public", action="store_true",
                    help="fetch every uploaded track of a public video with yt-dlp instead of the API (no quota)")
    ap.add_argument("--out-dir", default=".")
    ap.add_argument("--include-asr", action="store_true", help="also download auto-generated (ASR) tracks")
    ap.add_argument("--dry-run", action="store_true", help="list what would be downloaded; download nothing")
    a = ap.parse_args(argv)
    if sum(map(bool, (a.all, a.lang, a.public))) != 1:
        raise SystemExit("error: give exactly one of --lang LANG, --all or --public")
    if a.public:
        folder = C.expand_path(a.out_dir)
        got = public_tracks(a.video)
        if not got:
            raise SystemExit(f"no uploaded caption track on {a.video} (or the video is not public)")
        for lang, raw in got.items():
            path = folder / f"{a.video}.{lang}.srt"
            if a.dry_run:
                print(f"DRY RUN: would save '{lang}' -> {path}")
                continue
            folder.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
            print(f"saved {path}")
        print("quota used this run ~0 units")
        return 0

    at = access_token(a.token or C.default_token_name())
    found = list_tracks(a.video, at)
    uploaded = find_track(found, a.lang) if a.lang else None
    tracks = [uploaded] if uploaded else pick_tracks(found, a.lang, a.include_asr or bool(a.lang))
    used = QUOTA_LIST
    if not tracks:
        raise SystemExit(f"no matching caption track on {a.video}" + (f" for '{a.lang}'" if a.lang else ""))

    for t in tracks:
        lang = t["snippet"]["language"]
        name = f"{a.video}.{lang}{'.asr' if is_asr(t) else ''}.srt"
        path = C.expand_path(a.out_dir) / name if a.all else C.expand_path(a.out or name)
        if a.dry_run:
            print(f"DRY RUN: would download '{lang}' -> {path}")
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(download(t["id"], at))
        used += QUOTA_DOWNLOAD
        print(f"saved {path}")
    print(f"quota used this run ~{used} units")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
