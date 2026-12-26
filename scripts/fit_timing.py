"""Stretch the end of captions that are too fast to read into the silence after them. Text is never changed.

    python3 fit_timing.py video.en.srt --speech video.ko.srt                  # pivot track: speech = the source SRT
    python3 fit_timing.py video.ja.srt video.es.srt --speech video.en.srt     # other languages: speech = the pivot

An end moves at most 1.5 s past the end of the speech and never into the next caption.
Captions that are still too fast are listed with the number of characters that would fit.
Files are rewritten in place. The language comes from the file name (video.ja.srt).
"""
from __future__ import annotations

import argparse
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _common as C  # noqa: E402
from verify_srt import parse, parse_text  # noqa: E402


def stamp(ms: int) -> str:
    return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"


def fit(entries: list[dict], lang: str, speech: list[dict]) -> int:
    """Stretch ends in place; return how many moved."""
    moved = 0
    for i, y in enumerate(entries):
        if C.is_music(y["text"]) or C.chars_per_second(y, lang) <= C.reading_limit(lang):
            continue
        spoken = max((s["end"] for s in speech if s["start"] < y["end"] and s["end"] > y["start"]), default=None)
        need = y["start"] + math.ceil(C.reading_length(y["text"], lang) / C.reading_limit(lang) * 1000)
        end = min(need, C.latest_end(entries, i, spoken))
        if end > y["end"]:
            y["end"] = end
            moved += 1
    return moved


def dump(entries: list[dict]) -> str:
    return "\n".join(f"{i}\n{stamp(e['start'])} --> {stamp(e['end'])}\n{e['text']}\n" for i, e in enumerate(entries, 1))


def main(argv: list[str] | None = None) -> int:
    C.setup_utf8_io()
    ap = argparse.ArgumentParser(description="Give fast captions more time by using the silence after them.")
    ap.add_argument("srt", nargs="+", help="<video>.<lang>.srt, rewritten in place")
    ap.add_argument("--speech", required=True, help="SRT whose ends mark when the speech ends (source or pivot track)")
    a = ap.parse_args(argv)
    try:
        speech = parse(C.expand_path(a.speech))
        jobs = [(p, C.lang_from_name(p), *parse_text(C.read_text_file(p))) for p in map(C.expand_path, a.srt)]
    except (OSError, ValueError) as e:
        raise SystemExit(f"error: {e}") from None
    for p, lang, entries, lost in jobs:
        if lost:  # rewriting the file would silently delete them
            raise SystemExit(f"error: {p.name}: nothing changed, fix these first:\n  " + "\n  ".join(lost))
        if not lang or not entries:
            raise SystemExit(f"error: {p.name}: need captions and a language code in the file name (video.ja.srt)")
    for p, lang, entries, _ in jobs:
        moved = fit(entries, lang, speech)
        C.write_text_lf(p, dump(entries))
        fast = [e for e in enumerate(entries, 1)
                if C.chars_per_second(e[1], lang) > C.reading_limit(lang) and not C.is_music(e[1]["text"])]
        print(f"{p.name}: {moved} stretched, {len(fast)} still too fast")
        for i, e in fast:
            fits = int((e["end"] - e["start"]) / 1000 * C.reading_limit(lang))
            print(f"  #{i} {C.reading_length(e['text'], lang)} -> {fits} characters: {e['text'].replace(chr(10), ' / ')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
