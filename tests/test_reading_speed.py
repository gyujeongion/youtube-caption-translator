"""Reading speed, fit_timing, the upload safety checks, --public, --label and the regional title sync."""
import contextlib
import io
import json
import os
import pathlib
import tempfile
import unittest
import unittest.mock as mock

import support  # noqa: F401  (puts scripts/ on sys.path)
from support import quiet, temp_home

import _common as C
import align_pairs as A
import check_parallel as P
import download_caption as D
import fit_timing as F
import flag_incomplete as I
import frames_at as FA
import set_localization as L
import upload_caption as U
import verify_srt as V


def entry(start, end, text):
    return {"start": start, "end": end, "text": text}


def srt(*items):
    return F.dump([entry(*i) for i in items])


class SpeedTests(unittest.TestCase):
    def test_limits_differ_per_language(self):
        self.assertEqual([C.reading_limit(x) for x in ("ja", "zh-TW", "ko", "en", "pt-BR")], [7, 11, 14, 20, 20])

    def test_length_ignores_marks_and_cjk_line_breaks(self):
        self.assertEqual(C.reading_length("ab\ncd", "en"), 5)
        self.assertEqual(C.reading_length("\u3042\u3044\n\u3046", "ja"), 3)
        self.assertEqual(C.reading_length("\u0e17\u0e35\u0e48", "th"), 1)       # one consonant, two marks above it
        self.assertEqual(C.reading_length("\uac00\ub098 ab", "ko"), 4)          # Latin and spaces count half

    def test_warning_then_error_and_allow(self):
        for text, errors, warnings in (("a" * 20, 0, 0), ("a" * 24, 0, 1), ("a" * 30, 1, 0)):
            err, warn = C.speed_problems([entry(0, 1000, text)], "en")
            self.assertEqual((len(err), len(warn)), (errors, warnings), len(text))
        err, warn = C.speed_problems([entry(0, 1000, "a" * 30)], "en", {1})
        self.assertEqual((len(err), len(warn)), (0, 1))
        self.assertEqual(C.speed_problems([entry(0, 1000, "\u266a " + "a" * 60)], "en"), ([], []))

    def test_check_parallel_measures_the_target_language(self):
        slot = ("00:00:00,000", "00:00:01,000")
        pivot, target = [(*slot, ["Fine in English"])], [(*slot, ["\u3042" * 15])]
        err, _ = P.check(pivot, target, "ja", "ko")
        self.assertEqual(len(err), 1)
        self.assertIn("limit 7", err[0])

    def test_check_parallel_accepts_only_a_short_stretch(self):
        pivot = [("00:00:00,000", "00:00:02,000", ["Hello there"])]
        for end, bad in (("00:00:03,500", 0), ("00:00:03,501", 1), ("00:00:01,900", 1)):
            err, _ = P.check(pivot, [("00:00:00,000", end, ["Hola a todos"])], "es", "ko")
            self.assertEqual(len(err), bad, end)


class FitTimingTests(unittest.TestCase):
    def test_uses_silence_but_not_the_next_caption(self):
        speech = [entry(0, 1000, "x"), entry(1200, 2000, "x"), entry(9000, 10000, "x")]
        out = [entry(0, 1000, "a" * 40), entry(1200, 2000, "a" * 90), entry(9000, 10000, "short")]
        self.assertEqual(F.fit(out, "en", speech), 2)
        self.assertEqual([e["end"] for e in out], [1200, 3500, 10000])   # next caption, speech + 1.5 s, untouched
        self.assertEqual(F.fit(out, "en", speech), 0)                    # running it again changes nothing

    def test_result_passes_both_checkers(self):
        with tempfile.TemporaryDirectory() as d:
            src, same, merged = (pathlib.Path(d) / n for n in ("v.ko.srt", "v.en.srt", "m.en.srt"))
            C.write_text_lf(src, srt((0, 500, "x"), (500, 1000, "x"), (9000, 10000, "x")))
            C.write_text_lf(same, srt((0, 500, "Hey"), (500, 1000, "a" * 30), (9000, 10000, "Bye")))
            C.write_text_lf(merged, srt((0, 1000, "a" * 40), (9000, 10000, "Bye")))
            for path in (same, merged):
                with quiet():
                    self.assertEqual(V.main(str(src), str(path), False), 1)
                    self.assertEqual(F.main([str(path), "--speech", str(src)]), 0)
                    self.assertEqual(V.main(str(src), str(path), False), 0, path.name)

    def test_needs_a_language_in_the_name(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d) / "plain.srt"
            C.write_text_lf(p, srt((0, 1000, "x")))
            with self.assertRaises(SystemExit):
                F.main([str(p), "--speech", str(p)])

    def test_budget_sheet(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d) / "v.en.srt"
            C.write_text_lf(p, srt((0, 1000, "Hello"), (2000, 3000, "Bye")))
            text = A.build(str(p), str(p), ("ja", "es"))
        self.assertIn("MAX characters: ja 14, es 40", text)     # stretches to the next caption at 2.0 s
        self.assertIn("MAX characters: ja 17, es 50", text)     # last one: 1.5 s after the speech


class VerifyInputTests(unittest.TestCase):
    def test_unreadable_parts_are_reported(self):
        entries, lost = V.parse_text("1\n00:00:01,000 --> 00:00:02,000\nhi\n\n2\n00:00:0x,000 --> 00:00:04,000\nlost\n")
        self.assertEqual(len(entries), 1)
        self.assertEqual(len(lost), 1)

    def test_fragment_that_continues_soon_is_not_truncated(self):
        e = [entry(0, 1000, "x"), entry(1500, 2000, "x"), entry(4000, 5000, "x")]
        self.assertEqual([I.continues(e, i) for i in range(3)], [True, False, False])


def track(lang, kind="standard", **kw):
    return {"id": f"T-{lang}-{kind}", "snippet": {"language": lang, "trackKind": kind, **kw}}


class UploadSafetyTests(unittest.TestCase):
    OLD = srt((1000, 2000, "old"))

    def run_main(self, text, tracks=(), extra=(), seconds=60):
        sent, out = [], io.StringIO()
        with tempfile.TemporaryDirectory() as td, temp_home() as home, \
                mock.patch.object(U, "access_token", return_value="AT"), \
                mock.patch.object(U, "list_tracks", return_value=list(tracks)), \
                mock.patch.object(U, "video_seconds", return_value=seconds), \
                mock.patch.object(U, "download", return_value=self.OLD.encode()), \
                mock.patch.object(U, "send", side_effect=lambda u, method, *a: sent.append(method) or {"id": "X"}), \
                contextlib.redirect_stdout(out):
            p = pathlib.Path(td) / "a.srt"
            C.write_text_lf(p, text)
            try:
                U.main(["--video", "VID", "--srt", str(p), "--lang", "en", *extra])
            except SystemExit as e:
                out.write(str(e))
            saved = [f.read_text(encoding="utf-8") for f in (home / "caption_backup").glob("VID.en.*.srt")]
        return sent, out.getvalue(), saved

    def test_auto_generated_track_is_never_replaced(self):
        self.assertIsNone(U.find_track([track("en", "asr")], "en"))
        self.assertEqual(self.run_main(srt((1000, 2000, "hi")), [track("en", "ASR")])[0], ["POST"])

    def test_replacing_keeps_the_published_version(self):
        sent, _, saved = self.run_main(srt((1000, 2000, "new")), [track("en")])
        self.assertEqual((sent, saved), (["PUT"], [self.OLD]))

    def test_identical_captions_are_not_sent(self):
        sent, out, _ = self.run_main(self.OLD, [track("en")])
        self.assertEqual(sent, [])
        self.assertIn("nothing uploaded", out)
        self.assertEqual(self.run_main(self.OLD, [track("en", isDraft=True)])[0], ["PUT"])   # publishes the draft

    def test_broken_or_foreign_srt_is_refused(self):
        for text, why in ((srt((1000, 3000, "a"), (2000, 4000, "b")), "overlaps"),
                          (srt((1000, 2000, "")), "is empty"),
                          (srt((70000, 71000, "a")), "another video"),
                          ("not an srt", "no readable captions")):
            sent, out, _ = self.run_main(text)
            self.assertEqual(sent, [], why)
            self.assertIn(why, out)

    def test_current_folder_replaces_the_paid_backup(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d) / "VID.en.srt"
            C.write_text_lf(p, self.OLD)
            old = track("en", lastUpdated="2020-01-01T00:00:00.000Z")
            _, out, saved = self.run_main(srt((1000, 2000, "new")), [old], ["--current", d])
            self.assertIn("~501 units", out)
            self.assertEqual(saved, [self.OLD])
            os.utime(p, (0, 0))                            # the track changed after this file was fetched
            self.assertIsNone(U.saved_copy(d, "VID", old))

    def test_video_length(self):
        for iso, want in (("PT1H2M3S", 3723), ("PT45S", 45), ("P1DT1S", 86401)):
            with mock.patch.object(U, "api_get", return_value={"items": [{"contentDetails": {"duration": iso}}]}):
                self.assertEqual(U.video_seconds("VID", "AT"), want)


class PublicDownloadTests(unittest.TestCase):
    def test_language_from_the_yt_dlp_file_name(self):
        def fake(cmd, **kw):
            folder = pathlib.Path(cmd[cmd.index("-o") + 1]).parent
            for name in ("ja-AbCdEfGh", "zh-TW-AbCd-EfGh123", "en"):
                (folder / f"x.{name}.srt").write_bytes(name.encode())
            return mock.Mock(returncode=0)
        with mock.patch.object(C, "find_ytdlp", return_value=["yt-dlp"]), mock.patch.object(D.subprocess, "run", fake):
            self.assertEqual(set(D.public_tracks("VID")), {"ja", "zh-TW", "en"})


class AsrDownloadTests(unittest.TestCase):
    def saved(self, *argv):
        tracks = [track("en"), track("en", "ASR"), track("ko", "asr")]
        with tempfile.TemporaryDirectory() as d, mock.patch.object(D, "access_token", return_value="AT"), \
                mock.patch.object(D, "list_tracks", return_value=tracks), \
                mock.patch.object(D, "download", side_effect=lambda i, at: i.encode()), quiet():
            out = ["--out-dir", d] if "--all" in argv else ["--out", os.path.join(d, "one.srt")]
            D.main(["--video", "VID", *argv, *out])
            return {p.name: p.read_text() for p in pathlib.Path(d).iterdir()}

    def test_auto_generated_never_overwrites_the_uploaded_one(self):
        self.assertEqual(self.saved("--all"), {"VID.en.srt": "T-en-standard"})
        self.assertEqual(self.saved("--all", "--include-asr"),
                         {"VID.en.srt": "T-en-standard", "VID.en.asr.srt": "T-en-ASR", "VID.ko.asr.srt": "T-ko-asr"})
        self.assertEqual(self.saved("--lang", "en"), {"one.srt": "T-en-standard"})
        self.assertEqual(self.saved("--lang", "ko"), {"one.srt": "T-ko-asr"})


class TitleTests(unittest.TestCase):
    def test_regional_entry_follows_the_changed_fields(self):
        loc = {"en": {"title": "new", "description": "d"}, "en-US": {"title": "old", "description": "own"},
               "zh": {"title": "z", "description": ""}, "zh-TW": {"title": "tw", "description": ""}}
        L.sync_regional(loc, {"en": {"title"}, "zh": {"title"}})
        self.assertEqual(loc["en-US"], {"title": "new", "description": "own"})
        self.assertEqual(loc["zh-TW"]["title"], "tw")

    def test_labels_need_a_real_caption_track(self):
        loc = {k: {"title": k, "description": ""} for k in ("en", "en-US", "fr", "de")}
        loc["fr"]["title"] = "Titre (vostfr)"
        skipped = L.add_labels(loc, list(loc), [track("en"), track("fr"), track("de", "asr")])
        self.assertEqual([loc[k]["title"] for k in loc], ["en (ENG SUB)", "en-US (ENG SUB)", "Titre (vostfr)", "de"])
        self.assertEqual(skipped, ["de"])

    def run_main(self, *argv):
        video = {"id": "VID", "snippet": {"title": "t", "description": "d", "categoryId": "10", "defaultLanguage": "ko"},
                 "localizations": {}}
        sent, out = [], io.StringIO()
        with temp_home() as home, mock.patch.object(L, "access_token", return_value="AT"), \
                mock.patch.object(L, "get_video", return_value=video), \
                mock.patch.object(L, "list_tracks", return_value=[track("en")]), \
                mock.patch.object(L, "put_video", side_effect=lambda at, body: sent.append(body) or body), \
                contextlib.redirect_stdout(out):
            code = L.main(["--video", "VID", *argv])
            saved = [json.loads(p.read_text(encoding="utf-8")) for p in (home / "caption_backup").glob("*.json")]
        return code, sent, saved

    def test_dry_run_sends_nothing(self):
        self.assertEqual(self.run_main("--title", "en=Hi", "--dry-run"), (0, [], []))

    def test_label_and_backup(self):
        _, sent, saved = self.run_main("--title", "en=Hi", "--label")
        self.assertEqual(sent[0]["localizations"]["en"]["title"], "Hi (ENG SUB)")
        self.assertEqual(saved[0]["snippet"]["title"], "t")

    def test_title_with_label_over_100_characters_is_refused(self):
        with self.assertRaises(SystemExit):
            self.run_main("--title", "en=" + "a" * 95, "--label")


class SafetyTests(unittest.TestCase):
    def test_fit_timing_never_drops_unreadable_captions(self):
        text = srt((0, 1000, "Hi."), (1000, 2000, "Yo.")).replace("00:00:01,000 -->", "00:00:01 -->")
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d, "v.en.srt")
            p.write_text(text, encoding="utf-8")
            with self.assertRaises(SystemExit), quiet():
                F.main([str(p), "--speech", str(p)])
            self.assertEqual(p.read_text(encoding="utf-8"), text)

    def test_draft_never_hides_a_public_track(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d, "v.en.srt")
            p.write_text(srt((0, 9000, "Hi.")), encoding="utf-8")
            with mock.patch.object(U, "access_token", return_value="AT"), mock.patch.object(U, "send") as send, \
                    mock.patch.object(U, "list_tracks", return_value=[track("en")]), \
                    mock.patch.object(U, "video_seconds", return_value=10), quiet():
                with self.assertRaisesRegex(SystemExit, "already public"):
                    U.main(["--video", "VID", "--srt", str(p), "--draft", "--token", "t.json"])
            send.assert_not_called()

    def test_srt_timecode_comma_is_a_decimal_point(self):
        self.assertEqual(FA.split_times("00:04:26,500,1:00"), [266.5, 60.0])
        self.assertEqual(FA.split_times("4:25.4,9:12,552"), [265.4, 552.0, 552.0])

    def test_correct_korean_is_not_flagged(self):
        for text in ("원본 노래밖에 / 없잖아요.", "요런 것처럼 / 좋다"):
            self.assertIsNone(I.check_seams(text))
        self.assertIsNotNone(I.check_seams("형이 자주 플레이하는 거 중에 / 터진다 그냥"))

    def test_review_table_lists_untranslated_source(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = pathlib.Path(d, "v.ko.srt"), pathlib.Path(d, "v.en.srt")
            a.write_text(srt((0, 1000, "가"), (5000, 6000, "나")), encoding="utf-8")
            b.write_text(srt((0, 1000, "A")), encoding="utf-8")
            self.assertIn("without a translation", A.build(str(a), str(b)))


if __name__ == "__main__":
    unittest.main()
