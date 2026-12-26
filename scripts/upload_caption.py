"""Upload an SRT caption track to a YouTube video (updates it if the same language already exists).

    python3 upload_caption.py --video <videoId> --srt <file.srt> \
        --lang en --name "English" [--token my_channel_token.json] [--draft] [--dry-run]

    python3 upload_caption.py --video <videoId> --list   # list current tracks

Before anything is sent, the SRT is checked: unreadable or overlapping entries, empty
captions, or a last caption past the end of the video (= the SRT of another cut) stop the
upload. The published version is saved to <config dir>/caption_backup/ before it is replaced;
to undo, upload that file again. Auto-generated (ASR) tracks are never touched.

Stdlib only, no external packages. --token is OPTIONAL: it defaults to the prefs
`token_file`, else my_channel_token.json. It can be a bare filename (resolved
against the config dir: $YTCAPTION_HOME or ~/.claude/credentials/) or an absolute path.

Quota: every run first calls captions.list (50 units), then captions.insert (400)
for a new track or captions.update (450) to replace an existing one, plus 200 to back
up the published version first. Real cost per track is therefore ~450 units new, ~700
replacing (~500 with --current: a folder with the published SRTs, for example from
download_caption.py --public, used as the backup). The default daily quota is 10,000 units. The script prints "quota used this run ~N units" at the end.
--dry-run authenticates and lists tracks (50 units) but uploads nothing.

If the refresh fails with invalid_grant, the token has expired or been
revoked. Re-authorize with reauth_channel.py.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _common as C  # noqa: E402
from _common import config_dir  # noqa: E402
from verify_srt import check_common, parse_text  # noqa: E402

# Credentials live in config_dir(): $YTCAPTION_HOME if set, else ~/.claude/credentials
# (the historical default). Resolved at call time, not import time.
API = "https://www.googleapis.com/youtube/v3/captions"
UPLOAD = "https://www.googleapis.com/upload/youtube/v3/captions"
VIDEOS = "https://www.googleapis.com/youtube/v3/videos"


QUOTA_LIST, QUOTA_INSERT, QUOTA_UPDATE, QUOTA_DOWNLOAD = 50, 400, 450, 200  # units, per Google's quota table
HTTP_TIMEOUT = 60.0
UPLOAD_TIMEOUT = 300.0


def _body_text(e: urllib.error.HTTPError, limit: int | None = None) -> str:
    try:
        text = e.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - a broken error body must not hide the HTTP status
        text = ""
    return text if limit is None else text[:limit]


def raise_for_http(e: urllib.error.HTTPError, what: str, limit: int = 800) -> None:
    """Turn an HTTPError into a one-line SystemExit. quotaExceeded gets a plain-language message
    (a batch that runs out of quota should stop cleanly, not print a traceback)."""
    body = _body_text(e)
    if "quotaExceeded" in body:
        raise SystemExit(f"{what} failed: daily API quota exhausted (quotaExceeded). "
                         "It resets at midnight Pacific Time; resume the remaining uploads then.")
    raise SystemExit(f"{what} failed {e.code}: {body[:limit]}")


def token_path(name: str) -> pathlib.Path:
    return C.resolve_in_config(name)


def access_token(name: str) -> str:
    p = token_path(name)
    try:
        tok = C.read_json(p)
    except FileNotFoundError:
        raise SystemExit(f"Token file not found: {p}\nAuthorize the channel first with reauth_channel.py.") from None
    except ValueError as e:
        raise SystemExit(f"Token file is not valid JSON: {p} ({str(e)[:120]})\n"
                         "Re-authorize with reauth_channel.py.") from None
    cid = tok.get("client_id")
    csec = tok.get("client_secret")
    if not cid:
        secret_name = tok.get("client_secret_file", "")
        cs = C.read_json(C.resolve_in_config(secret_name))
        c = cs.get("installed") or cs.get("web")
        cid, csec = c["client_id"], c["client_secret"]
    data = urllib.parse.urlencode({
        "client_id": cid, "client_secret": csec,
        "refresh_token": tok["refresh_token"], "grant_type": "refresh_token",
    }).encode()
    try:
        return json.load(urllib.request.urlopen(
            "https://oauth2.googleapis.com/token", data, timeout=HTTP_TIMEOUT))["access_token"]
    except urllib.error.HTTPError as e:
        body = _body_text(e)
        if "invalid_grant" in body:
            raise SystemExit(
                f"Token expired or revoked: {p}\n"
                f"Re-authorize with reauth_channel.py.\n{body}")
        raise SystemExit(f"Token refresh failed {e.code}: {body}")


def api_get(url: str, at: str) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {at}"})
    try:
        return json.load(urllib.request.urlopen(req, timeout=HTTP_TIMEOUT))
    except urllib.error.HTTPError as e:
        raise_for_http(e, "API request", 300)
        raise  # unreachable


def list_tracks(video: str, at: str) -> list[dict]:
    q = urllib.parse.urlencode({"part": "snippet", "videoId": video})
    return api_get(f"{API}?{q}", at).get("items", [])


def is_asr(track: dict) -> bool:
    """Auto-generated track. It coexists with an uploaded one in the same language and cannot be updated."""
    return track["snippet"].get("trackKind", "").lower() == "asr"


def find_track(tracks: list[dict], lang: str) -> dict | None:
    return next((t for t in tracks if t["snippet"]["language"] == lang and not is_asr(t)), None)


def download(track_id: str, at: str) -> bytes:
    q = urllib.parse.urlencode({"tfmt": "srt"})
    req = urllib.request.Request(f"{API}/{track_id}?{q}", headers={"Authorization": f"Bearer {at}"})
    try:
        return urllib.request.urlopen(req, timeout=HTTP_TIMEOUT).read()
    except urllib.error.HTTPError as e:
        raise_for_http(e, "Download", 400)
        raise  # unreachable


def video_seconds(video: str, at: str) -> int:
    q = urllib.parse.urlencode({"part": "contentDetails", "id": video})
    items = api_get(f"{VIDEOS}?{q}", at).get("items", [])
    if not items:
        raise SystemExit(f"Video not found: {video}")
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", items[0]["contentDetails"]["duration"])
    day, h, mnt, s = (int(x or 0) for x in m.groups()) if m else (0, 0, 0, 0)
    return ((day * 24 + h) * 60 + mnt) * 60 + s


def preflight(text: str, seconds: int) -> list[str]:
    """Problems that must not reach viewers. Style limits (line length, speed) are verify_srt.py's job."""
    entries, problems = parse_text(text)
    common: list[str] = []
    check_common(entries, common)
    problems += [p for p in common if "overlaps" in p or "before or equal" in p or "is empty" in p]
    if not entries:
        problems.append("no readable captions")
    elif seconds and entries[-1]["end"] / 1000 > seconds + 1:
        problems.append(f"last caption ends at {entries[-1]['end'] / 1000:.0f}s but the video is {seconds}s long "
                        "-- this SRT belongs to another video or cut")
    return problems


def saved_copy(folder: str | None, video: str, track: dict) -> bytes | None:
    """The published version from --current, unless the track changed after that file was saved."""
    p = C.expand_path(folder) / f"{video}.{track['snippet']['language']}.srt" if folder else None
    updated = track["snippet"].get("lastUpdated")
    if not p or not p.exists() or not updated:
        return None
    changed = datetime.datetime.strptime(updated[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
    return p.read_bytes() if p.stat().st_mtime > changed.timestamp() + 1 else None


def same_captions(a: str, b: str) -> bool:
    one, two = ([(e["start"], e["end"], e["text"]) for e in parse_text(x)[0]] for x in (a, b))
    return one == two


def multipart(meta: dict, srt: pathlib.Path) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    # fixed type (mimetypes.guess_type reads the Windows registry and can answer differently per machine);
    # the SRT is re-encoded as BOM-less UTF-8 with LF newlines whatever the editor/Notepad wrote
    ctype = "application/octet-stream"
    try:
        srt_bytes = C.read_text_file(srt).encode("utf-8")
    except ValueError as e:
        raise SystemExit(f"error: {e}") from None
    body = b"".join([
        f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode(),
        json.dumps(meta).encode(), b"\r\n",
        f"--{boundary}\r\nContent-Type: {ctype}\r\n\r\n".encode(),
        srt_bytes, b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ])
    return body, f"multipart/related; boundary={boundary}"


def send(url: str, method: str, meta: dict, srt: pathlib.Path, at: str) -> dict:
    body, ctype = multipart(meta, srt)
    req = urllib.request.Request(url, data=body, method=method, headers={
        "Authorization": f"Bearer {at}", "Content-Type": ctype,
    })
    try:
        return json.load(urllib.request.urlopen(req, timeout=UPLOAD_TIMEOUT))
    except urllib.error.HTTPError as e:
        raise_for_http(e, "Upload")
        raise  # unreachable


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Upload an SRT caption track to a YouTube video, or list tracks.")
    ap.add_argument("--video", required=True)
    ap.add_argument("--srt")
    ap.add_argument("--lang", default="en")
    ap.add_argument("--name", default="")
    ap.add_argument("--token", default=None,
                    help="token filename or path (default: prefs token_file, else my_channel_token.json)")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--current", metavar="DIR",
                    help="folder with the published SRTs (<videoId>.<lang>.srt); saves 200 units per replaced track")
    ap.add_argument("--draft", action="store_true",
                    help="upload as a private draft (not visible to viewers)")
    ap.add_argument("--dry-run", action="store_true",
                    help="list tracks and report what would happen; upload nothing")
    C.setup_utf8_io()
    a = ap.parse_args(argv)

    at = access_token(a.token or C.default_token_name())
    tracks = list_tracks(a.video, at)
    used = QUOTA_LIST

    if a.list or not a.srt:
        if not tracks:
            print("No caption tracks")
        for t in tracks:
            s = t["snippet"]
            print(f"{t['id']}  lang={s['language']}  name={s.get('name','')!r}  "
                  f"status={s.get('status')}  draft={s.get('isDraft')}")
        print(f"quota used this run ~{used} units")
        return 0

    srt = C.expand_path(a.srt)
    if not srt.exists():
        raise SystemExit(f"SRT not found: {srt}")

    try:
        text = C.read_text_file(srt)
    except ValueError as e:
        raise SystemExit(f"error: {e}") from None
    problems = preflight(text, video_seconds(a.video, at))
    used += 1
    if problems:
        raise SystemExit("Nothing uploaded. Fix the SRT first:\n" + "\n".join(f"  - {p}" for p in problems[:20]))

    existing = find_track(tracks, a.lang)
    if a.draft and existing and not existing["snippet"].get("isDraft"):
        raise SystemExit(f"Nothing uploaded: the '{a.lang}' track is already public, and --draft would hide it from viewers.")
    current = saved_copy(a.current, a.video, existing) if existing else None
    q = urllib.parse.urlencode({"part": "snippet", "uploadType": "multipart"})

    if a.dry_run:
        action = "update (replace)" if existing else "create"
        cost = QUOTA_UPDATE + (0 if current else QUOTA_DOWNLOAD) if existing else QUOTA_INSERT
        print(f"DRY RUN: would {action} the '{a.lang}' track from {srt}; nothing uploaded.")
        print(f"quota used this run ~{used} units (a real upload would add ~{cost}, total ~{used + cost})")
        return 0

    if existing:
        if current is None:
            current = download(existing["id"], at)
            used += QUOTA_DOWNLOAD
        keep = config_dir() / "caption_backup" / f"{a.video}.{a.lang}.{time.strftime('%Y%m%d_%H%M%S')}.srt"
        keep.parent.mkdir(parents=True, exist_ok=True)
        keep.write_bytes(current)
        if (same_captions(current.decode("utf-8-sig", "replace"), text)
                and bool(existing["snippet"].get("isDraft")) == a.draft):
            print(f"'{a.lang}' track already has these captions; nothing uploaded")
            print(f"quota used this run ~{used} units")
            return 0
        meta = {"id": existing["id"], "snippet": {"isDraft": a.draft}}
        res = send(f"{UPLOAD}?{q}", "PUT", meta, srt, at)
        used += QUOTA_UPDATE
        print(f"Updated existing '{a.lang}' track -- id={res['id']}")
        print(f"  previous version: {keep}")
    else:
        meta = {"snippet": {
            "videoId": a.video, "language": a.lang,
            "name": a.name or a.lang.upper(), "isDraft": a.draft,
        }}
        res = send(f"{UPLOAD}?{q}", "POST", meta, srt, at)
        used += QUOTA_INSERT
        print(f"Created new '{a.lang}' track -- id={res['id']}")

    print(f"  check: https://studio.youtube.com/video/{a.video}/translations")
    print(f"quota used this run ~{used} units")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
