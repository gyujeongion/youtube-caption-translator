"""Build a review table: attach the source text of each interval to every translated block.

    python3 align_pairs.py <source.srt> <translated.srt> [-o review_table.md]
    python3 align_pairs.py <source.srt> <pivot.srt> --budget ja,es,de -o sheet.md   # translator sheet

When the translation was merged into sentences, several source fragments map to
one translated block. This prints that mapping as a table so you can check it by
eye (nuance, omissions, distortions) before uploading.

--budget adds, per block, how many characters a viewer can read in each language in
that time slot. Give this sheet to the translators of the multi-language expansion.
"""
from __future__ import annotations

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _common as C  # noqa: E402
from verify_srt import parse  # noqa: E402


def build(src_path: str, dst_path: str, langs: tuple[str, ...] = ()) -> str:
    src, dst = parse(C.expand_path(src_path)), parse(C.expand_path(dst_path))
    lines = [
        "# Translation review table",
        "",
        f"- Source: `{src_path}` ({len(src)} entries)",
        f"- Translation: `{dst_path}` ({len(dst)} entries)",
        "",
        "For each block check (1) meaning distortion or omission (2) natural spoken style",
        "(3) preservation of proper nouns and terms. Report problems by block number.",
        "",
    ]
    def overlaps(x: dict, y: dict) -> bool:
        return x["start"] < y["end"] and x["end"] > y["start"]

    for i, y in enumerate(dst):
        covered = [x for x in src if overlaps(x, y)]
        source_text = " / ".join(x["text"].replace("\n", " ") for x in covered)
        target_text = y["text"].replace("\n", " ")
        lines += [
            f"## {i + 1}  {y['raw_start']} -> {y['raw_end']}",
            f"- SRC: {source_text}",
            f"- TGT: {target_text}",
            *(["- MAX characters: " + ", ".join(f"{k} {C.char_budget(dst, i, k)}" for k in langs)] if langs else []),
            "",
        ]
    missing = [x for x in src if x["text"] and not C.is_music(x["text"]) and not any(overlaps(x, y) for y in dst)]
    if missing:
        lines += ["# Source text without a translation", "",
                  *(f"- {x['raw_start']} {x['text']}".replace("\n", " ") for x in missing), ""]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    C.setup_utf8_io()
    args = list(sys.argv[1:] if argv is None else argv)
    if any(a in ("-h", "--help") for a in args):
        print(__doc__)
        return 0
    langs: tuple[str, ...] = ()
    if "--budget" in args:
        i = args.index("--budget")
        if i + 1 >= len(args):
            print(__doc__)
            return 2
        langs = tuple(x.strip() for x in args[i + 1].split(",") if x.strip())
        args = args[:i] + args[i + 2:]
    out = None
    if "-o" in args:
        i = args.index("-o")
        if i + 1 >= len(args):
            print(__doc__)
            return 2
        out = args[i + 1]
        args = args[:i] + args[i + 2:]
    if len(args) != 2:
        print(__doc__)
        return 2
    try:
        text = build(args[0], args[1], langs)
    except (OSError, ValueError) as e:  # missing file, or an SRT saved in a legacy encoding
        C.eprint(f"error: {e}")
        return 2
    if out:
        out_path = C.expand_path(out)
        C.write_text_lf(out_path, text + "\n")  # UTF-8, LF on every OS (Path.write_text would write CRLF on Windows)
        print(f"Review table saved: {out_path}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
