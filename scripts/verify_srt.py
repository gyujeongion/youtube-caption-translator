"""Check that a translated SRT stays consistent with the source timecodes.

    python3 verify_srt.py <source.srt> <translated.srt>            # mode auto-detected
    python3 verify_srt.py <source.srt> <translated.srt> --strict   # force 1:1
    python3 verify_srt.py <source.srt> <translated.srt> --allow 12,45   # fast on purpose (a chant, a hook)

Two modes:

- strict -- entries are 1:1. Indexes and timecodes must match the source.
- merged -- the translation was merged into sentences and retimed (the
  recommended approach). Boundaries must sit on source boundaries, entries must
  be monotonic without overlap, and the source speech must be fully covered.

In both, an end may stretch up to 1.5 s into the silence after the speech (fit_timing.py).

Both modes also check reading speed for the translation's language (taken from the file
name, or --lang): over the limit is a warning, over 1.25x the limit is a problem.

If the entry counts differ, merged mode is selected automatically.
Exit code: 0 = passed, 1 = problems found, 2 = bad arguments.
"""
from __future__ import annotations

import os
import pathlib
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _common as C  # noqa: E402

_STAMP = r"(\d{1,2}:\d{2}:\d{2}[,.]\d{3})"
TIME = re.compile(rf"^\s*{_STAMP}\s*-->\s*{_STAMP}")


def to_ms(stamp: str) -> int:
    h, m, s = stamp.replace(".", ",").split(":")
    sec, ms = s.split(",")
    return ((int(h) * 60 + int(m)) * 60 + int(sec)) * 1000 + int(ms)


def parse(path: pathlib.Path) -> list[dict]:
    return parse_text(C.read_text_file(path))[0]  # BOM / CRLF tolerant; ValueError if not UTF-8


def parse_text(raw: str) -> tuple[list[dict], list[str]]:
    """(entries, unreadable parts). Dropping the unreadable parts silently would lose captions."""
    out, lost = [], []
    for block in re.split(r"\n\s*\n", raw.strip()):
        lines = [ln for ln in block.split("\n") if ln.strip()]
        at = next((i for i, ln in enumerate(lines[:2]) if TIME.match(ln)), None)
        if at is None:
            if lines:
                lost.append(f"text without a readable timecode: {' / '.join(lines)[:80]}")
            continue
        if any("-->" in ln for ln in lines[at + 1:]):
            lost.append(f"two entries run together (missing blank line): {lines[at]}")
        m = TIME.match(lines[at])
        out.append({
            "index": lines[0].strip() if at else str(len(out) + 1),
            "start": to_ms(m.group(1)),
            "end": to_ms(m.group(2)),
            "raw_start": m.group(1),
            "raw_end": m.group(2),
            "text": "\n".join(lines[at + 1:]).strip(),
        })
    return out, lost


def check_common(dst: list[dict], problems: list[str]) -> None:
    prev_end = -1
    for i, y in enumerate(dst, start=1):
        if y["end"] <= y["start"]:
            problems.append(f"#{i} end is before or equal to start")
        if y["start"] < prev_end:
            problems.append(f"#{i} overlaps the previous entry ({y['raw_start']})")
        prev_end = y["end"]
        if not y["text"]:
            problems.append(f"#{i} translated text is empty")
        for ln in y["text"].split("\n"):
            if len(ln) > 60:
                problems.append(f"#{i} a line is over 60 characters ({len(ln)}) -- needs a line break")
        if y["text"].count("\n") >= 2:
            problems.append(f"#{i} 3 or more lines -- covers the video on YouTube")
        dur = y["end"] - y["start"]
        if dur > 9000:
            problems.append(f"#{i} {dur/1000:.1f}s is too long -- consider splitting")


def strict(src, dst, problems):
    if len(src) != len(dst):
        problems.append(f"entry count mismatch: source {len(src)} vs translation {len(dst)}")
    for i, (x, y) in enumerate(zip(src, dst), start=1):
        if x["index"] != y["index"]:
            problems.append(f"#{i} index mismatch: {x['index']} vs {y['index']}")
        if x["start"] != y["start"] or not 0 <= y["end"] - x["end"] <= C.LINGER_MS:
            problems.append(f"#{i} timecode mismatch: {x['raw_start']} --> {x['raw_end']} "
                            f"vs {y['raw_start']} --> {y['raw_end']}")


def merged(src, dst, problems):
    starts = {e["start"] for e in src}
    ends = {e["end"] for e in src}
    for i, y in enumerate(dst, start=1):
        if y["start"] not in starts:
            problems.append(f"#{i} start {y['raw_start']} is not on a source boundary")
        if y["end"] not in ends:
            last = max((e for e in ends if e < y["end"]), default=None)
            speaking = any(x["start"] < y["end"] < x["end"] for x in src)
            if last is None or last <= y["start"] or speaking or y["end"] - last > C.LINGER_MS:
                problems.append(f"#{i} end {y['raw_end']} is neither on a source boundary "
                                "nor within 1.5s of silence after the speech")
    for x in src:
        covered = any(y["start"] <= x["start"] and y["end"] >= x["end"] for y in dst)
        if not covered:
            problems.append(f"source entry {x['index']} ({x['raw_start']}) is not covered")


def main(a: str, b: str, force_strict: bool, lang: str = "", allow: set[int] | frozenset = frozenset()) -> int:
    C.setup_utf8_io()
    try:
        src, src_lost = parse_text(C.read_text_file(C.expand_path(a)))
        dst, dst_lost = parse_text(C.read_text_file(C.expand_path(b)))
    except (OSError, ValueError) as e:  # missing file, or an SRT saved in a legacy encoding
        C.eprint(f"error: {e}")
        return 2
    mode = "strict" if (force_strict or len(src) == len(dst)) else "merged"
    problems = [f"source: {x}" for x in src_lost] + dst_lost
    if not dst:
        problems.append("no readable captions in the translation")

    check_common(dst, problems)
    (strict if mode == "strict" else merged)(src, dst, problems)
    fast, warnings = C.speed_problems(dst, lang or C.lang_from_name(C.expand_path(b)) or "en", allow)
    problems += fast

    if problems:
        print(f"✗ verification FAILED ({mode} mode) -- {len(problems)} problem(s)")
        for p in problems[:40]:
            print("  -", p)
        if len(problems) > 40:
            print(f"  ... and {len(problems) - 40} more")

    else:
        print(f"✓ verification passed ({mode} mode) -- source {len(src)} -> translation {len(dst)} entries")
    for w in warnings[:40]:
        print("  . warning:", w)
    if len(warnings) > 40:
        print(f"  . ... and {len(warnings) - 40} more warnings")
    return 1 if problems else 0


if __name__ == "__main__":
    C.setup_utf8_io()
    args = [a for a in sys.argv[1:] if a != "--strict"]
    if any(a in ("-h", "--help") for a in args):
        print(__doc__)
        raise SystemExit(0)
    opts = {"--lang": "", "--allow": ""}
    for name in opts:
        if name in args and args.index(name) + 1 < len(args):
            i = args.index(name)
            opts[name] = args[i + 1]
            args = args[:i] + args[i + 2:]
    try:
        allowed = C.parse_blocks(opts["--allow"])
    except ValueError as e:
        C.eprint(f"error: --allow: {e}")
        raise SystemExit(2) from None
    if len(args) != 2:
        print(__doc__)
        raise SystemExit(2)
    raise SystemExit(main(args[0], args[1], "--strict" in sys.argv, opts["--lang"], allowed))
