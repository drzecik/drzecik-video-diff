"""Tests for the Drzecik VideoDiff CLI. All media is synthetic and made by FFmpeg.

The clips and most CLI runs are prepared once, a few at a time, in setUpModule.
"""

import contextlib
import io
import json
import math
import ntpath
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import time as clock
import unittest
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
CLI = REPO / "skills" / "drzecik-video-diff" / "scripts" / "cli.py"
MARKER = "synthetic-marker"
HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))

RATE = 12
SIZE = "320x180"
CAPTION_A = ((60, 40), (110, 30), (150, 60))
CAPTION_B = ((60, 20), (90, 70), (180, 50))

MEDIA = SimpleNamespace(folder=None, runs={})


# --------------------------------------------------------------------------
# Synthetic media
# --------------------------------------------------------------------------


def scene(start, end, caption=CAPTION_A):
    """A moving test picture with a caption-like row of boxes from 8 s to 10 s."""
    boxes = ",".join(
        f"drawbox=x={x}:y=145:w={width}:h=16:color=white:t=fill:enable='between(t,8,9.95)'"
        for x, width in caption
    )
    return (
        f"testsrc2=size={SIZE}:rate={RATE}:duration=12,"
        "drawbox=x=40:y=135:w=240:h=36:color=black:t=fill:enable='between(t,8,9.95)',"
        f"{boxes},trim=start={start}:end={end},setpts=PTS-STARTPTS,format=yuv420p"
    )


def other_scene(duration):
    return f"testsrc=size={SIZE}:rate={RATE}:duration={duration},format=yuv420p"


def tone(start, end, changed=False):
    """A pulsing 500 Hz tone. The changed version is 2500 Hz from 5 s to 6.5 s."""
    pitch = "if(between(t,5,6.5),2500,500)" if changed else "500"
    return (
        f"aevalsrc='0.4*sin(2*PI*{pitch}*t)*(0.55+0.45*sin(2.6*PI*t))':s=44100:d=12,"
        f"atrim=start={start}:end={end},asetpts=PTS-STARTPTS"
    )


def other_tone(duration):
    return f"sine=frequency=1500:sample_rate=44100:duration={duration}"


def ffmpeg(*arguments):
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-n", *arguments],
        check=True,
        stdin=subprocess.DEVNULL,
        timeout=120,
    )


def make_clip(name, pictures, sounds=()):
    """Join generated passages into one clip."""
    inputs = []
    for source in (*pictures, *sounds):
        inputs += ["-f", "lavfi", "-i", source]
    count = len(pictures)
    graph = "".join(f"[{i}:v]" for i in range(count)) + f"concat=n={count}:v=1:a=0[v]"
    outputs = ["-map", "[v]"]
    if sounds:
        labels = "".join(f"[{count + i}:a]" for i in range(len(sounds)))
        graph += f";{labels}concat=n={len(sounds)}:v=0:a=1[a]"
        outputs += ["-map", "[a]", "-c:a", "aac", "-b:a", "96k"]
    ffmpeg(
        *inputs, "-filter_complex", graph, *outputs,
        "-c:v", "mpeg4", "-q:v", "3", str(MEDIA.folder / name),
    )  # fmt: skip


def run_cli(*arguments, **environment):
    return subprocess.run(
        [sys.executable, str(CLI), *map(str, arguments)],
        cwd=str(MEDIA.folder),
        env={**os.environ, **environment},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        timeout=300,
    )


def setUpModule():
    temporary = tempfile.TemporaryDirectory(prefix="video zażółć ")
    unittest.addModuleCleanup(temporary.cleanup)
    MEDIA.folder = Path(temporary.name)
    if not HAS_FFMPEG:
        return
    clips = {
        "base.mp4": ([scene(0, 12)],),
        "edited.mp4": ([scene(0, 5), other_scene(2), scene(5, 12, CAPTION_B)],),
        "removed.mp4": ([scene(0, 4), scene(7, 12)],),
        "replaced.mp4": ([scene(0, 4), other_scene(3), scene(6, 12)],),
        "sound.mp4": ([scene(0, 8)], [tone(0, 8)]),
        "sound-edited.mp4": (
            [scene(0, 3), other_scene(1.5), scene(3, 8)],
            [tone(0, 3), other_tone(1.5), tone(3, 8, changed=True)],
        ),
    }
    runs = {
        "edited": ("base.mp4", "edited.mp4", "--json"),
        "edited-text": ("base.mp4", "edited.mp4"),
        "edited-slow": ("base.mp4", "edited.mp4", "--json", "--fps", "4"),
        "reencoded": ("base.mp4", "reencoded.mkv", "--json"),
        "removed": ("base.mp4", "removed.mp4", "--json"),
        "replaced": ("base.mp4", "replaced.mp4", "--json"),
        "sound": ("sound.mp4", "sound-edited.mp4", "--json"),
        "muted": ("sound.mp4", "muted.mp4", "--json"),
        "same-text": ("sound.mp4", "sound.mp4"),
        "damaged-same": ("damaged.mp4", "damaged.mp4", "--json", "--fps", "4"),
        "damaged-after": ("sound.mp4", "damaged.mp4", "--json", "--fps", "4"),
    }
    with ThreadPoolExecutor(4) as pool:
        for job in [pool.submit(make_clip, name, *parts) for name, parts in clips.items()]:
            job.result()
        folder = MEDIA.folder
        derived = [
            pool.submit(
                ffmpeg, "-i", str(folder / "base.mp4"), "-vf", "scale=256:144",
                "-c:v", "mpeg4", "-q:v", "9", str(folder / "reencoded.mkv"),
            ),
            pool.submit(
                ffmpeg, "-i", str(folder / "sound.mp4"), "-c", "copy", "-an",
                str(folder / "muted.mp4"),
            ),
            pool.submit(
                ffmpeg, "-i", str(folder / "sound.mp4"), "-c", "copy",
                "-movflags", "+faststart", str(folder / "complete.mp4"),
            ),
        ]  # fmt: skip
        for job in derived:
            job.result()
        # The index stays complete, but the last part of the media is missing.
        content = (folder / "complete.mp4").read_bytes()
        (folder / "damaged.mp4").write_bytes(content[: len(content) * 6 // 10])
        jobs = {
            name: pool.submit(run_cli, folder / before, folder / after, *options)
            for name, (before, after, *options) in runs.items()
        }
        MEDIA.runs = {name: job.result() for name, job in jobs.items()}


@contextlib.contextmanager
def simulated_windows(module, types, folder="C:\\current"):
    """Imitate Windows path rules and drive type codes. No share is ever opened."""
    query = mock.Mock(side_effect=lambda root: types[root])

    def absolute(path):
        return ntpath.normpath(ntpath.join(folder, path))

    with mock.patch.dict(module["main"].__globals__, {"windows_drive_type": query}):
        with mock.patch("os.name", "nt"), mock.patch("os.path.abspath", absolute):
            yield query


class VideoDiffTestCase(unittest.TestCase):
    def assert_private(self, result):
        output = result.stdout + result.stderr
        self.assertNotIn("Traceback", output)
        self.assertNotIn(MARKER, output)
        self.assertNotIn(MEDIA.folder.name, output)

    def assert_rejected(self, code, *arguments, **environment):
        result = run_cli(*arguments, "--json", **environment)
        self.assert_private(result)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        report = json.loads(result.stdout)
        self.assertEqual((report["status"], report["exit_code"]), ("error", 2))
        self.assertEqual(report["error"]["code"], code)
        return report["error"]["message"]


# --------------------------------------------------------------------------
# Complete runs on generated clips
# --------------------------------------------------------------------------


@unittest.skipUnless(HAS_FFMPEG, "FFmpeg and ffprobe are required")
class MediaTests(VideoDiffTestCase):
    def report(self, name, expected):
        result = MEDIA.runs[name]
        self.assert_private(result)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        report = json.loads(result.stdout)
        self.assertEqual(report["exit_code"], expected)
        self.assertEqual(report["status"], "problems" if expected else "ok")
        return report

    def assert_range(self, item, start, end, delta=0.1):
        self.assertAlmostEqual(item["start_seconds"], start, delta=delta)
        self.assertAlmostEqual(item["end_seconds"], end, delta=delta)

    def codes(self, report):
        return {warning["code"] for warning in report["warnings"]}

    def test_locates_insertion_and_later_caption_change(self):
        report = self.report("edited", 1)
        types = [change["type"] for change in report["changes"]]
        self.assertEqual(types, ["inserted", "modified"], report["changes"])
        inserted, caption = report["changes"]
        self.assert_range(inserted["before"], 5, 5)
        self.assert_range(inserted["after"], 5, 7)
        self.assertAlmostEqual(inserted["duration_change_seconds"], 2, delta=0.1)
        self.assertEqual(caption["scope"], "local")
        self.assert_range(caption["before"], 8, 10)
        self.assert_range(caption["after"], 10, 12)
        region = caption["region_percent"]
        self.assertGreaterEqual(region["left"], 12)
        self.assertLessEqual(region["right"], 80)
        self.assertGreaterEqual(region["top"], 70)
        self.assertEqual(report["summary"]["inserted"], 1)
        self.assertEqual(report["audio"]["status"], "not-present")
        self.assertIn("no-audio", self.codes(report))

    def test_lower_sampling_rate_finds_the_same_changes(self):
        report = self.report("edited-slow", 1)
        self.assertEqual(report["analysis"]["frames_per_second"], 4)
        inserted, caption = report["changes"]
        self.assertEqual((inserted["type"], caption["type"]), ("inserted", "modified"))
        self.assert_range(inserted["after"], 5, 7, 0.26)
        self.assert_range(caption["after"], 10, 12, 0.26)

    def test_reencoding_and_scaling_are_not_changes(self):
        report = self.report("reencoded", 0)
        self.assertEqual(report["changes"], [])
        self.assertEqual(report["analysis"]["matched_percent"], 100)
        self.assertEqual(report["inputs"]["after"]["width"], 256)

    def test_locates_removal(self):
        report = self.report("removed", 1)
        self.assertEqual([change["type"] for change in report["changes"]], ["removed"])
        self.assert_range(report["changes"][0]["before"], 4, 7)
        self.assert_range(report["changes"][0]["after"], 4, 4)

    def test_locates_replacement_of_different_length(self):
        report = self.report("replaced", 1)
        self.assertEqual([change["type"] for change in report["changes"]], ["replaced"])
        self.assert_range(report["changes"][0]["before"], 4, 6)
        self.assert_range(report["changes"][0]["after"], 4, 7)

    def test_locates_audio_change_after_insertion(self):
        report = self.report("sound", 1)
        self.assertEqual([change["type"] for change in report["changes"]], ["inserted"])
        self.assert_range(report["changes"][0]["after"], 3, 4.5)
        self.assertEqual(report["audio"]["status"], "compared")
        self.assertEqual(len(report["audio"]["changes"]), 1, report["audio"])
        change = report["audio"]["changes"][0]
        self.assert_range(change["before"], 5, 6.5, 0.25)
        self.assert_range(change["after"], 6.5, 8, 0.25)

    def test_missing_audio_track_is_a_change(self):
        report = self.report("muted", 1)
        self.assertEqual(report["changes"], [])
        self.assertEqual(report["audio"]["status"], "missing-in-after")
        change = report["audio"]["changes"][0]
        self.assertEqual(change["type"], "audio-track-removed")
        self.assertIsNone(change["after"])

    def test_text_reports(self):
        result = MEDIA.runs["edited-text"]
        self.assert_private(result)
        self.assertEqual((result.returncode, result.stderr), (1, ""))
        self.assertIn("1. Inserted\n", result.stdout)
        self.assertIn("2. Modified (local)\n", result.stdout)
        self.assertIn("Result: 2 changes found.", result.stdout)
        result = MEDIA.runs["same-text"]
        self.assert_private(result)
        self.assertEqual((result.returncode, result.stderr), (0, ""), result.stdout)
        self.assertIn("Result: no changes found above the threshold.", result.stdout)

    def test_ffmpeg_report_file_is_never_written(self):
        log = MEDIA.folder / "leak.log"
        clip = MEDIA.folder / "muted.mp4"
        target = str(log).replace("\\", "/").replace(":", "\\:")
        result = run_cli(clip, clip, "--fps", "2", FFREPORT=f"file={target}")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(log.exists())

    def test_damaged_video_is_never_confirmed_as_equal(self):
        result = MEDIA.runs["damaged-same"]
        self.assert_private(result)
        self.assertEqual((result.returncode, result.stderr), (2, ""), result.stdout)
        # Some FFmpeg versions stop with an error, others return a shorter video.
        code = json.loads(result.stdout)["error"]["code"]
        self.assertIn(code, {"match-not-confirmed", "decode-failed"})

        result = MEDIA.runs["damaged-after"]
        self.assert_private(result)
        report = json.loads(result.stdout)
        if result.returncode == 1:
            self.assertTrue(self.codes(report) & {"decoder-errors", "incomplete-decoding"})
        else:
            self.assertEqual((result.returncode, report["error"]["code"]), (2, "decode-failed"))

    def test_generated_containers_are_recognized(self):
        is_movie = runpy.run_path(str(CLI))["is_movie"]
        for name, expected in (("base.mp4", True), ("sound.mp4", True), ("reencoded.mkv", False)):
            with self.subTest(name=name):
                self.assertIs(is_movie("BEFORE", str(MEDIA.folder / name)), expected)

    def test_rejects_playlists_and_damaged_files(self):
        clip = MEDIA.folder / "base.mp4"
        contents = {
            "list.m3u8": "#EXTM3U\n#EXT-X-TARGETDURATION:12\n#EXTINF:12,\nbase.mp4\n#EXT-X-ENDLIST\n",
            "list.ffconcat": "ffconcat version 1.0\nfile base.mp4\n",
            f"{MARKER}.mp4": "#EXTM3U\n#EXTINF:12,\nbase.mp4\n#EXT-X-ENDLIST\n",
            "text.mp4": MARKER,
        }
        for name, content in contents.items():
            with self.subTest(name=name.replace(MARKER, "disguised")):
                path = MEDIA.folder / name
                path.write_text(content, encoding="utf-8")
                message = self.assert_rejected("unsupported-media", clip, path)
                self.assertTrue(message.startswith("AFTER"))

    def test_missing_ffmpeg_is_reported(self):
        clip = MEDIA.folder / "base.mp4"
        message = self.assert_rejected("tool-not-found", clip, clip, PATH="")
        self.assertIn("Install FFmpeg", message)


# --------------------------------------------------------------------------
# Alignment on computed thumbnails, without FFmpeg
# --------------------------------------------------------------------------


def picture(time, scene_number=0):
    """Compute a moving thumbnail in the internal YUV 4:2:0 format."""
    phase = scene_number * 2.1
    columns = [60 * math.sin(x * (0.3 + 0.1 * scene_number) + phase + time * 0.2) for x in range(64)]
    rows = [45 * math.sin(y * 0.5 - time * 0.13 + phase) for y in range(36)]
    luma = bytes(int(128 + column + row) for row in rows for column in columns)
    return luma + bytes([128 + 20 * scene_number]) * 576 + bytes([128]) * 576


def with_mark(frame, value=235):
    """Paint a small bright rectangle: columns 40-51 and rows 28-31."""
    data = bytearray(frame)
    for row in range(28, 32):
        data[row * 64 + 40 : row * 64 + 52] = bytes([value]) * 12
    return bytes(data)


class AlignmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = runpy.run_path(str(CLI))
        cls.moving = [picture(time) for time in range(120)]
        cls.other = [picture(time, 1) for time in range(40)]

    def compare(self, before, after):
        make_samples = self.module["make_samples"]
        result = self.module["compare_images"](
            make_samples(before), make_samples(after), Fraction(RATE), 10.2
        )
        changes = [(change.kind, change.before, change.after) for change in result.changes]
        return changes, {code for code, _ in result.warnings}, result

    def test_identical(self):
        self.assertEqual(self.compare(self.moving, self.moving)[:2], ([], set()))

    def test_exact_insertion_and_removal(self):
        longer = self.moving[:50] + self.other[:20] + self.moving[50:]
        changes, warnings, _ = self.compare(self.moving, longer)
        self.assertEqual(changes, [("inserted", (50, 50), (50, 70))])
        self.assertNotIn("ambiguous-position", warnings)
        changes, _, _ = self.compare(longer, self.moving)
        self.assertEqual(changes, [("removed", (50, 70), (50, 50))])

    def test_changes_at_the_start_and_end(self):
        shorter = self.moving[24:100]
        changes, _, _ = self.compare(self.moving, shorter)
        self.assertEqual(
            changes, [("removed", (0, 24), (0, 0)), ("removed", (100, 120), (76, 76))]
        )
        changes, _, _ = self.compare(shorter, self.moving)
        self.assertEqual(
            changes, [("inserted", (0, 0), (0, 24)), ("inserted", (76, 76), (100, 120))]
        )

    def test_several_edits(self):
        after = (
            self.moving[:30]
            + self.other[:15]
            + self.moving[30:60]
            + self.moving[78:90]
            + [with_mark(frame) for frame in self.moving[90:100]]
            + self.moving[100:]
        )
        changes, _, result = self.compare(self.moving, after)
        self.assertEqual(
            changes,
            [
                ("inserted", (30, 30), (30, 45)),
                ("removed", (60, 78), (75, 75)),
                ("modified", (90, 100), (87, 97)),
            ],
        )
        self.assertEqual(result.changes[2].scope, "local")
        self.assertEqual(result.changes[2].box, (10, 14, 13, 16))

    def test_replacement_of_equal_length(self):
        after = self.moving[:40] + self.other[:20] + self.moving[60:]
        changes, _, _ = self.compare(self.moving, after)
        self.assertEqual(changes, [("replaced", (40, 60), (40, 60))])

    def test_permanent_local_change_keeps_the_alignment(self):
        after = [with_mark(frame) for frame in self.moving]
        changes, _, result = self.compare(self.moving, after)
        self.assertEqual(changes, [("modified", (0, 120), (0, 120))])
        self.assertEqual(result.changes[0].scope, "local")

    def test_full_frame_grading_is_a_modification(self):
        after = self.moving[:60] + [
            bytes(value * 7 // 10 for value in frame[:2304]) + frame[2304:]
            for frame in self.moving[60:90]
        ] + self.moving[90:]  # fmt: skip
        changes, _, result = self.compare(self.moving, after)
        self.assertEqual(changes, [("modified", (60, 90), (60, 90))])
        self.assertEqual(result.changes[0].scope, "full-frame")

    def test_colour_change_with_equal_brightness(self):
        after = list(self.moving)
        for i in range(30, 60):
            after[i] = after[i][:2304] + bytes([160]) * 576 + after[i][2880:]
        changes, _, _ = self.compare(self.moving, after)
        self.assertEqual(changes, [("modified", (30, 60), (30, 60))])

    def with_colour_edge(self, *edge):
        """Add a vertical colour edge. The arguments are its pixels in columns 25 to 27."""
        row = bytes([222] * 25 + list(edge) + [16] * 4)
        return [frame[:2880] + row * 18 for frame in self.moving]

    def test_slight_shift_of_a_colour_edge_is_not_a_change(self):
        before = self.with_colour_edge(222, 182, 16)
        # The edge moves by 0.15 of a pixel to the left or to the right.
        for edge in ((216, 157, 16), (222, 188, 41)):
            with self.subTest(edge=edge):
                after = self.with_colour_edge(*edge)
                pairs = list(zip(before[0][2880:2912], after[0][2880:2912]))
                means = [
                    sum(abs(a - b) for a, b in pairs[x : x + 2]) / 2 for x in range(0, 32, 2)
                ]
                self.assertGreater(max(means), 10.2)
                self.assertEqual(self.compare(before, after)[:2], ([], set()))
                self.assertEqual(self.compare(after, before)[:2], ([], set()))

    def test_real_colour_changes_at_an_edge_are_found(self):
        before = self.with_colour_edge(222, 182, 16)
        flat = self.with_colour_edge(222, 222, 222)
        for edge in ((222, 110, 16), (222, 182, 80), (150, 182, 16)):
            with self.subTest(edge=edge):
                changed = self.with_colour_edge(*edge)
                after = before[:30] + changed[30:60] + before[60:]
                changes, _, result = self.compare(before, after)
                self.assertEqual(changes, [("modified", (30, 60), (30, 60))])
                self.assertEqual(result.changes[0].scope, "local")
        # A weak mark that is only in one version gets no tolerance at all.
        mark = self.with_colour_edge(222, 200, 222)
        for frames, others in ((flat, mark), (mark, flat)):
            changes, _, _ = self.compare(frames, frames[:30] + others[30:60] + frames[60:])
            self.assertEqual(changes, [("modified", (30, 60), (30, 60))])

    def test_static_picture_reports_ambiguous_position(self):
        still = [picture(0)] * 60
        changes, warnings, result = self.compare(still, still + still[:24])
        self.assertEqual([kind for kind, _, _ in changes], ["inserted"])
        self.assertEqual(result.changes[0].after[1] - result.changes[0].after[0], 24)
        moving_ends = self.moving[:20] + [self.moving[20]] * 30 + self.moving[21:60]
        longer = self.moving[:20] + [self.moving[20]] * 50 + self.moving[21:60]
        changes, warnings, _ = self.compare(moving_ends, longer)
        self.assertEqual([kind for kind, _, _ in changes], ["inserted"])
        self.assertIn("ambiguous-position", warnings)

    def test_unrelated_videos_are_flagged(self):
        changes, warnings, _ = self.compare(self.moving[:40], self.other)
        self.assertEqual(changes, [("replaced", (0, 40), (0, 40))])
        self.assertIn("weak-alignment", warnings)

    def test_sampling_limits(self):
        choose_fps, media = self.module["choose_fps"], self.module["Media"]

        def clip(rate, duration):
            return media("BEFORE", "", 0, None, 16, 9, 1.8, Fraction(rate), duration, 1, 0)

        cases = (
            (clip(24, 60), None, 24, 0),
            (clip(50, 60), None, 25, 0),
            (clip(30, 60), Fraction(5), 5, 0),
            (clip(30, 3600), None, 10, 1),
        )
        for item, requested, expected, count in cases:
            warnings = []
            with self.subTest(rate=item.rate, duration=item.duration, requested=requested):
                self.assertEqual(choose_fps((item, item), requested, warnings), expected)
                self.assertEqual(len(warnings), count)
        long_clip = clip(30, 13 * 3600)
        with self.assertRaises(self.module["ToolError"]):
            choose_fps((long_clip, long_clip), None, [])

    def test_link_types(self):
        for tag, expected in ((0xA0000003, True), (0xA000000C, True), (0x9000001A, False)):
            info = SimpleNamespace(st_mode=0o040755, st_reparse_tag=tag)
            self.assertEqual(self.module["is_link"](info), expected)
        for platform, path, owner, expected in (
            ("darwin", "/var", 0, True),
            ("darwin", "/tmp", 0, True),
            ("darwin", "/var", 501, False),
            ("darwin", "/other", 0, False),
            ("darwin", "/srv/var", 0, False),
            ("linux", "/var", 0, False),
            ("win32", "/var", 0, False),
        ):
            with self.subTest(platform=platform, path=path, owner=owner):
                with mock.patch("sys.platform", platform):
                    info = SimpleNamespace(st_uid=owner)
                    self.assertEqual(self.module["is_system_alias"](path, info), expected)

    def compare_decoded(self, second=None, video_errors=False, declared=10.0, audio="not-present"):
        """Run the complete comparison on prepared frames instead of files."""
        media, make_samples = self.module["Media"], self.module["make_samples"]
        clip = media("BEFORE", "", 0, None, 16, 9, 1.8, Fraction(RATE), 10.0, 1, 0, declared)
        decoded = [make_samples(self.moving), make_samples(second or self.moving)]
        decoded[1].had_errors = video_errors

        def load_audio(ffmpeg, items, counts, fps, warnings):
            if audio == "not-decoded":
                warnings.append(("audio-not-decoded", "Synthetic reason."))
            return audio, None

        replaced = {
            "file_identity": lambda label, path: (1,),
            "is_movie": lambda label, path: True,
            "find_tool": lambda name: name,
            "probe": lambda *arguments: clip,
            "run_both": lambda work, items: decoded,
            "load_audio": load_audio,
        }
        compare = self.module["compare"]
        with mock.patch.dict(compare.__globals__, replaced):
            return compare("a.mp4", "b.mp4", None, 4.0)

    def test_match_needs_complete_decoding(self):
        self.assertEqual(self.compare_decoded()["exit_code"], 0)
        self.assertEqual(self.compare_decoded(declared=10.4)["exit_code"], 0)
        for problem, text in (
            ({"video_errors": True}, "AFTER is damaged"),
            ({"declared": 11.0}, "ended earlier than it declares"),
            ({"audio": "not-decoded"}, "Synthetic reason."),
        ):
            with self.subTest(problem=problem):
                with self.assertRaises(self.module["ToolError"]) as caught:
                    self.compare_decoded(**problem)
                self.assertEqual(caught.exception.code, "match-not-confirmed")
                self.assertIn(text, caught.exception.message)

    def test_changes_are_reported_with_decoding_warnings(self):
        marked = [with_mark(frame) for frame in self.moving]
        report = self.compare_decoded(marked, video_errors=True, declared=11.0)
        self.assertEqual((report["exit_code"], report["schema_version"]), (1, 1))
        self.assertEqual([change["type"] for change in report["changes"]], ["modified"])
        codes = {warning["code"] for warning in report["warnings"]}
        self.assertLessEqual({"decoder-errors", "incomplete-decoding"}, codes)

    def test_declared_stream_length(self):
        stream_seconds = self.module["stream_seconds"]
        tag = {"tags": {"DURATION-eng": "00:01:02.500000000"}}
        for stream, container, expected in (
            ({"duration": "12.0"}, 13.0, 12.0),
            (tag, 63.0, 62.5),
            (tag, 40.0, 40.0),
            ({"tags": {"DURATION": MARKER}}, 40.0, None),
            ({}, 40.0, None),
        ):
            with self.subTest(stream=stream, container=container):
                self.assertEqual(stream_seconds(stream, container), expected)

    def test_incomplete_audio_is_noticed(self):
        media, read_audio = self.module["Media"], self.module["read_audio"]
        second = bytes(8000 * 8)  # One second of four silent 16-bit bands.

        for seconds, declared, expected in (
            (10, 10.0, False),
            (6, 6.0, False),
            (6, 10.0, True),
            (0, None, True),
            (6, None, False),
        ):
            clip = media("AFTER", "", 0, 1, 16, 9, 1.8, None, 10.0, 1, 1, 10.0, declared)

            def output(command, size, consume, timeout, failure, seconds=seconds):
                for _ in range(seconds):
                    consume(second)
                return False

            with self.subTest(seconds=seconds, declared=declared):
                with mock.patch.dict(read_audio.__globals__, {"stream_output": output}):
                    audio = read_audio("", clip, Fraction(RATE), 120)
                self.assertIs(audio.ended_early, expected)


# --------------------------------------------------------------------------
# External programs
# --------------------------------------------------------------------------


def can_stop(new_session):
    """Check whether this environment allows stopping another program."""
    process = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        start_new_session=new_session,
    )
    try:
        process.kill()
        return True
    except PermissionError:
        return False
    finally:
        process.communicate()  # Closing the input also ends the program.


class ProcessTests(unittest.TestCase):
    def setUp(self):
        self.module = runpy.run_path(str(CLI))
        self.error = self.module["ToolError"]

    def need_stopping(self):
        """Use the group of this process if a sandbox protects all other groups."""
        if can_stop(os.name != "nt"):
            return
        if not can_stop(False):
            self.skipTest("this sandbox does not allow stopping other programs")
        start = subprocess.Popen

        def start_in_this_group(*arguments, **options):
            return start(*arguments, **{**options, "start_new_session": False})

        patcher = mock.patch("subprocess.Popen", start_in_this_group)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_python(self, code, timeout=30):
        """Run a small program the way FFmpeg is run and collect its output."""
        chunks = []

        def consume(chunk):
            chunks.append(chunk)
            return True

        self.module["stream_output"](
            [sys.executable, "-c", code], 4096, consume, timeout, self.error("failed", "")
        )
        return b"".join(chunks).decode().split()

    def test_program_is_isolated_from_the_current_folder_and_ffreport(self):
        code = "import os; print('FFREPORT' in os.environ); print(len(os.listdir('.')) >= 0)"
        with mock.patch.dict(os.environ, {"FFREPORT": "file=leak.log"}):
            with mock.patch("subprocess.Popen", wraps=subprocess.Popen) as started:
                self.assertEqual(self.run_python(code), ["False", "True"])
        self.assertEqual(started.call_args.kwargs["cwd"], os.path.dirname(sys.executable))
        self.assertIs(started.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def assert_time_limit(self, code):
        started = clock.monotonic()
        with self.assertRaises(self.error) as caught:
            self.run_python(code, timeout=1)
        self.assertEqual(caught.exception.code, "timeout")
        self.assertLess(clock.monotonic() - started, 10)
        self.assertEqual(self.module["RUNNING"], set())

    def test_time_limit_stops_the_program(self):
        self.need_stopping()
        self.assert_time_limit("import time; time.sleep(15)")

    def test_time_limit_also_stops_child_processes(self):
        if not can_stop(os.name != "nt"):
            self.skipTest("this sandbox does not allow stopping other process groups")
        sleep = "import time; time.sleep(15)"
        self.assert_time_limit(
            f"import subprocess, sys; subprocess.run([sys.executable, '-c', {sleep!r}])"
        )

    def test_forbidden_stopping_is_not_an_error(self):
        if os.name == "nt":
            self.skipTest("process groups exist only on macOS and Linux")
        process = SimpleNamespace(pid=123, kill=mock.Mock(side_effect=PermissionError))
        with mock.patch("os.killpg", side_effect=PermissionError) as killpg:
            self.module["stop_process"](process)
        self.assertEqual(killpg.call_args.args[0], 123)
        process.kill.assert_called_once_with()

    def test_error_in_one_video_stops_the_other(self):
        self.need_stopping()

        def work(slow):
            if slow:
                return self.run_python("import time; time.sleep(15)")
            clock.sleep(1)
            raise self.error("decode-failed", "synthetic")

        started = clock.monotonic()
        with self.assertRaises(self.error) as caught:
            self.module["run_both"](work, [True, False])
        self.assertEqual(caught.exception.message, "synthetic")
        self.assertLess(clock.monotonic() - started, 10)
        self.assertFalse(self.module["CANCELLED"].is_set())
        self.assertEqual(self.module["run_both"](str, [1, 2]), ["1", "2"])

    def test_windows_stops_the_process_tree(self):
        process = SimpleNamespace(pid=123, kill=mock.Mock())
        with mock.patch("os.name", "nt"), mock.patch("subprocess.run") as run:
            self.module["stop_process"](process)
        command = run.call_args.args[0]
        self.assertTrue(command[0].endswith("taskkill.exe"))
        self.assertEqual(command[1:], ["/F", "/T", "/PID", "123"])
        process.kill.assert_called_once_with()

    def test_programs_are_not_searched_in_unsafe_folders(self):
        safe = os.path.abspath(os.path.join(os.sep, "tools"))
        folders = ["", ".", "bin", "//127.0.0.1/share", "\\\\127.0.0.1\\share", "//./pipe", safe]
        if os.name == "nt":
            folders[:0] = ["C:tools", "\\tools"]
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join(folders)}):
            with mock.patch("os.path.isfile", return_value=True) as isfile:
                with mock.patch("os.access", return_value=True):
                    found = self.module["find_tool"]("ffmpeg")
        self.assertEqual(os.path.dirname(found), safe)
        isfile.assert_called_once_with(found)

    @contextlib.contextmanager
    def windows_search(self, folders, types):
        """Search a simulated Windows PATH where every checked file seems to exist."""
        with simulated_windows(self.module, types) as query, mock.patch.dict(
            os.environ, {"PATH": ";".join(folders)}
        ), mock.patch("os.pathsep", ";"), mock.patch(
            "os.path.isabs", ntpath.isabs
        ), mock.patch(
            "os.path.join", ntpath.join
        ), mock.patch(
            "os.path.isfile", return_value=True
        ) as isfile, mock.patch(
            "os.access", return_value=True
        ) as access:
            yield query, isfile, access

    def test_programs_are_searched_only_on_local_drives(self):
        find_tool = self.module["find_tool"]
        for code in (0, 1, 2, 3, 4, 5, 6, 7, 99):
            for folder in ("Q:\\tools", '"Q:\\tools"', "Q:/tools"):
                types = {"C:\\": 3, "Q:\\": code}
                with self.subTest(code=code, folder=folder):
                    with self.windows_search([folder, "C:\\tools"], types) as search:
                        found = find_tool("ffprobe")
                    query, isfile, access = search
                    accepted = folder.strip('"') if code in {2, 3, 5, 6} else "C:\\tools"
                    self.assertEqual(found, accepted + "\\ffprobe.exe")
                    self.assertEqual(query.call_args_list[0], mock.call("Q:\\"))
                    # A refused folder is skipped without looking for its files.
                    isfile.assert_called_once_with(found)
                    access.assert_called_once_with(found, os.X_OK)

    def test_programs_on_remote_drives_are_never_checked(self):
        folders = [
            "", ".", "bin", "C:tools", "\\tools", "\\\\127.0.0.1\\share", "//127.0.0.1/share",
            "Q:\\tools", "Q:\\", "R:\\tools",
        ]  # fmt: skip
        for failure in (None, OSError(MARKER)):
            with self.subTest(failure=failure is not None):
                types = {"Q:\\": 4, "R:\\": 0}
                with self.windows_search(folders, types) as (query, isfile, access):
                    if failure:
                        query.side_effect = failure
                    with self.assertRaises(self.error) as caught:
                        self.module["find_tool"]("ffmpeg")
                self.assertEqual(caught.exception.code, "tool-not-found")
                self.assertNotIn(MARKER, caught.exception.message)
                self.assertEqual(
                    query.call_args_list,
                    [mock.call("Q:\\"), mock.call("Q:\\"), mock.call("R:\\")],
                )
                isfile.assert_not_called()
                access.assert_not_called()

    def test_input_options(self):
        input_options = self.module["input_options"]
        movie, other = input_options("/a.mp4", True), input_options("/a.mkv", False)
        for options in (movie, other):
            self.assertEqual(options[options.index("-protocol_whitelist") + 1], "file")
            formats = options[options.index("-format_whitelist") + 1].split(",")
            self.assertFalse({"concat", "hls", "dash", "image2"} & set(formats))
            self.assertTrue(options[-1].startswith("file:/a."))
        self.assertEqual(movie[movie.index("-enable_drefs") + 1], "0")
        self.assertEqual(movie[movie.index("-use_absolute_path") + 1], "0")
        self.assertNotIn("-enable_drefs", other)


# --------------------------------------------------------------------------
# Interface and input checks
# --------------------------------------------------------------------------


class InterfaceTests(VideoDiffTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="inputs ", dir=str(MEDIA.folder))
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.real = self.folder / "real"
        self.real.mkdir()
        self.file = self.real / "clip.mp4"
        self.file.write_bytes(b"synthetic")

    def link(self, target):
        """Create a link whose name would reveal a leaked path."""
        alias = self.folder / MARKER
        try:
            os.symlink(str(target), str(alias), target_is_directory=target.is_dir())
        except (OSError, NotImplementedError):
            self.skipTest("symbolic links are not available")
        return alias

    def test_help_and_version(self):
        result = run_cli("--help")
        self.assertEqual(result.returncode, 0)
        self.assertIn("Drzecik · drzecik.pl", result.stdout)
        self.assertIn("other mounted filesystems are not detected", result.stdout)
        result = run_cli("--version")
        self.assertEqual(result.returncode, 0)
        self.assertRegex(result.stdout, r"^drzecik-video-diff 1\.0\.0\s*$")

    def test_usage_errors_do_not_echo_arguments(self):
        for arguments, text in (
            ((), "BEFORE and AFTER are required."),
            (("a", "b", MARKER), "Unrecognized argument."),
            (("a", "b", "--fps", MARKER), "--fps must be a number from 1 to 60."),
            (("a", "b", "--threshold", "nan"), "--threshold must be a number from 1 to 50."),
        ):
            with self.subTest(text=text):
                self.assertIn(text, self.assert_rejected("usage", *arguments))

    def test_rejects_missing_files_folders_and_addresses(self):
        missing = self.folder / f"{MARKER}.mp4"
        self.assertIn("BEFORE", self.assert_rejected("read-error", missing, self.file))
        self.assertIn("AFTER", self.assert_rejected("not-a-file", self.file, self.folder))
        address = f"http://127.0.0.1:9/{MARKER}.mp4"
        self.assert_rejected("path-not-allowed", address, self.file)

    def test_command_line_rejects_network_paths(self):
        for path in (f"//127.0.0.1/{MARKER}/clip.mp4", f"\\\\127.0.0.1\\{MARKER}\\clip.mp4"):
            for label, arguments in (("BEFORE", (path, self.file)), ("AFTER", (self.file, path))):
                with self.subTest(label=label, path=path):
                    message = self.assert_rejected("path-not-allowed", *arguments)
                    self.assertTrue(message.startswith(label))

    def assert_file_error(self, module, code, *arguments):
        """Run the tool inside this process, where file access can be simulated."""
        for options in ((), ("--json",)):
            stdout, stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                status = module["main"]([*map(str, arguments), *options])
            self.assertEqual(status, 2)
            shown = stdout.getvalue() + stderr.getvalue()
            self.assertNotIn(MARKER, shown)
            self.assertNotIn(self.folder.name, shown)
            if options:
                self.assertEqual(json.loads(stdout.getvalue())["error"]["code"], code)
                self.assertEqual(stderr.getvalue(), "")
            else:
                self.assertEqual(stdout.getvalue(), "")
                self.assertRegex(stderr.getvalue(), r"^drzecik-video-diff: (BEFORE|AFTER) ")

    def test_unsafe_paths_are_rejected_before_any_access(self):
        module = runpy.run_path(str(CLI))
        paths = [
            f"//127.0.0.1/{MARKER}/clip.mp4",
            f"\\\\127.0.0.1\\{MARKER}\\clip.mp4",
            f"//?/UNC/127.0.0.1/{MARKER}",
            f"\\\\?\\C:\\{MARKER}.mp4",
            f"//./pipe/{MARKER}",
            f"{MARKER}/NUL",
            "NUL.mp4",
            f"{MARKER}\\com1.mp4",
            f"{MARKER}.mp4:stream",
            f"{MARKER}.mp4::$DATA",
            f"C:{MARKER}.mp4",
        ]
        if os.name == "nt":
            paths += [f"C:\\{MARKER}\\NUL", f"C:\\{MARKER}\\clip.mp4:stream"]
        else:
            paths += ["/dev/fd/0", "/DEV/null", "/tmp/../dev/null"]
        for path in paths:
            for arguments in ((path, self.file), (self.file, path)):
                with self.subTest(path=path, first=arguments[0] is path):
                    with mock.patch("os.lstat") as lstat, mock.patch("os.open") as opened:
                        with mock.patch("subprocess.Popen") as started:
                            self.assert_file_error(module, "path-not-allowed", *arguments)
                    for access in (lstat, opened, started):
                        access.assert_not_called()

    def test_ordinary_paths_are_accepted(self):
        module = runpy.run_path(str(CLI))
        local_path = module["local_path"]
        for path in ("clip.mp4", "null/console.mp4", str(self.file)):
            self.assertEqual(local_path("BEFORE", path), os.path.abspath(path))
        with mock.patch("os.name", "nt"):
            check = module["names_device_or_stream"]
            paths = ("C:\\work\\a.mp4", "C:/work/a.mp4", "C:\\work\\a.mp4:b", "C:a.mp4", "C:NUL")
            results = [check(path) for path in paths]
        self.assertEqual(results, [False, False, True, True, True])
        if os.name != "nt":
            for path in ("/tmp/a.mp4", "/var/a.mp4"):
                self.assertEqual(local_path("BEFORE", path), path)
            with mock.patch("os.getcwd", return_value="/work/aux/10:30"):
                self.assertEqual(local_path("BEFORE", "a.mp4"), "/work/aux/10:30/a.mp4")
            with mock.patch("os.getcwd", return_value="//127.0.0.1/share"):
                self.assert_file_error(module, "path-not-allowed", "a.mp4", "b.mp4")

    LOCAL = "C:\\current\\local.mp4"

    def assert_drive_result(self, module, code, arguments, types, folder="C:\\current", failure=None):
        """Run the tool with simulated drives, where every accepted file is missing."""
        with simulated_windows(module, types, folder) as query:
            if failure:
                query.side_effect = failure
            with mock.patch("os.lstat", side_effect=FileNotFoundError) as lstat:
                with mock.patch("os.open") as opened, mock.patch("subprocess.Popen") as started:
                    self.assert_file_error(module, code, *arguments)
        self.assertEqual(lstat.called, code == "read-error")
        opened.assert_not_called()
        started.assert_not_called()
        return query

    def test_only_local_drive_types_are_accepted(self):
        module = runpy.run_path(str(CLI))
        path = f"Q:\\{MARKER}\\clip.mp4"
        for code in (0, 1, 2, 3, 4, 5, 6, 7, 99):
            expected = "read-error" if code in {2, 3, 5, 6} else "path-not-allowed"
            for arguments in ((path, self.LOCAL), (self.LOCAL, path)):
                with self.subTest(code=code, first=arguments[0] is path):
                    types = {"C:\\": 3, "Q:\\": code}
                    query = self.assert_drive_result(module, expected, arguments, types)
                    self.assertIn(mock.call("Q:\\"), query.call_args_list)

    def test_drive_of_the_working_directory_is_checked(self):
        module = runpy.run_path(str(CLI))
        for path, types, root in (
            ("clip.mp4", {"C:\\": 3, "Z:\\": 4}, "Z:\\"),
            ("\\clip.mp4", {"C:\\": 3, "Z:\\": 4}, "Z:\\"),
            ("q:/clip.mp4", {"C:\\": 3, "Z:\\": 3, "q:\\": 4}, "q:\\"),
        ):
            for arguments in ((path, self.LOCAL), (self.LOCAL, path)):
                with self.subTest(path=path, first=arguments[0] is path):
                    query = self.assert_drive_result(
                        module, "path-not-allowed", arguments, types, "Z:\\current"
                    )
                    self.assertEqual(query.call_args_list[-1], mock.call(root))

    def test_network_paths_and_failed_queries_are_refused(self):
        module = runpy.run_path(str(CLI))
        share = f"\\\\127.0.0.1\\{MARKER}"
        for path, folder, failure in (
            # A query for anything but C: would be reported as an internal error.
            (f"{share}\\clip.mp4", "C:\\current", None),
            ("clip.mp4", share, None),
            ("clip.mp4", "C:\\current", OSError(MARKER)),
        ):
            for arguments in ((path, self.LOCAL), (self.LOCAL, path)):
                with self.subTest(folder=folder, failure=failure is not None):
                    self.assert_drive_result(
                        module, "path-not-allowed", arguments, {"C:\\": 3}, folder, failure
                    )

    def test_windows_function_is_declared_as_documented(self):
        import ctypes

        library = mock.Mock()
        library.return_value.GetDriveTypeW.return_value = 4
        with mock.patch("ctypes.WinDLL", library, create=True):
            self.assertEqual(runpy.run_path(str(CLI))["windows_drive_type"]("Q:\\"), 4)
        library.assert_called_once_with("kernel32")
        function = library.return_value.GetDriveTypeW
        function.assert_called_once_with("Q:\\")
        self.assertEqual(function.argtypes, [ctypes.c_wchar_p])
        self.assertIs(function.restype, ctypes.c_uint)

    @unittest.skipIf(os.name == "nt", "checks systems without drive types")
    def test_other_systems_do_not_query_drives(self):
        module = runpy.run_path(str(CLI))
        query = mock.Mock(side_effect=AssertionError)
        with mock.patch.dict(module["main"].__globals__, {"windows_drive_type": query}):
            # The file is in the private temporary directory of the system.
            path = module["local_path"]("BEFORE", str(self.file))
            self.assertTrue(module["file_identity"]("BEFORE", path))
            self.assertTrue(module["is_search_folder"]("/usr/bin"))
        query.assert_not_called()

    def test_system_temporary_alias_is_accepted(self):
        real = self.file.resolve()
        if sys.platform != "darwin" or real.parts[1] != "private":
            self.skipTest("the temporary directory has no system alias")
        aliased = Path("/", *real.parts[2:])
        self.assertTrue(os.path.islink(str(Path(*aliased.parts[:2]))))
        identity = runpy.run_path(str(CLI))["file_identity"]
        self.assertEqual(identity("BEFORE", str(aliased)), identity("BEFORE", str(real)))

    @contextlib.contextmanager
    def simulated(self, target, **attributes):
        """Report special attributes for one path and count opened files."""
        lstat = os.lstat

        def changed(path, **options):
            info = lstat(path, **options)
            if str(path) != str(target):
                return info
            names = ("st_mode", "st_uid", "st_nlink", "st_dev", "st_ino", "st_size", "st_mtime_ns")
            values = {name: getattr(info, name) for name in names}
            return SimpleNamespace(**{**values, **attributes})

        with mock.patch("os.lstat", changed):
            with mock.patch("os.open", wraps=os.open) as opened:
                yield opened

    def test_unavailable_and_hard_linked_items_are_not_opened(self):
        module = runpy.run_path(str(CLI))
        other = self.folder / "other.mp4"
        other.write_bytes(b"synthetic")
        kinds = [
            ("item-unavailable", {"st_file_attributes": 0x400}),
            ("item-unavailable", {"st_file_attributes": 0x1000}),
            ("item-unavailable", {"st_file_attributes": 0x40000}),
            ("item-unavailable", {"st_file_attributes": 0x400000}),
            ("item-unavailable", {"st_reparse_tag": 0x9000001A}),
            ("item-unavailable", {"st_flags": 0x40000000}),
            ("link-not-allowed", {"st_file_attributes": 0x400, "st_reparse_tag": 0xA0000003}),
        ]
        # The number counts how often the other file is opened in two runs.
        for arguments, count in (((self.file, other), 0), ((other, self.file), 2)):
            for target in (self.file, self.real):
                for code, attributes in kinds:
                    with self.subTest(code=code, attributes=attributes, first=count == 0):
                        with self.simulated(target, **attributes) as opened:
                            self.assert_file_error(module, code, *arguments)
                        self.assertEqual(opened.call_count, count)
            with self.simulated(self.file, st_nlink=2) as opened:
                self.assert_file_error(module, "hard-link-not-allowed", *arguments)
            self.assertEqual(opened.call_count, count)

    def test_rejects_hard_linked_file(self):
        alias = self.folder / f"{MARKER}.mp4"
        other = self.folder / "other.mp4"
        other.write_bytes(b"synthetic")
        try:
            os.link(str(self.file), str(alias))
        except (OSError, NotImplementedError):
            self.skipTest("hard links are not available")
        for label, arguments in (("BEFORE", (alias, other)), ("AFTER", (other, self.file))):
            with self.subTest(label=label):
                message = self.assert_rejected("hard-link-not-allowed", *arguments)
                self.assertTrue(message.startswith(label))
        self.assertEqual(self.file.read_bytes(), b"synthetic")

    def test_rejects_movies_with_external_media(self):
        def box(kind, content):
            return (len(content) + 8).to_bytes(4, "big") + kind + content

        def movie(kind, flags, data):
            entry = box(kind, bytes([0, 0, 0, flags]) + data)
            content = box(b"dref", bytes(4) + (1).to_bytes(4, "big") + entry)
            for name in (b"dinf", b"minf", b"mdia", b"trak"):
                content = box(name, content)
            return box(b"ftyp", b"qt  " + bytes(4)) + box(b"moov", content)

        module = runpy.run_path(str(CLI))
        for number, (kind, flags, data, external) in enumerate(
            (
                (b"url ", 0, f"http://127.0.0.1:9/{MARKER}".encode(), True),
                (b"alis", 0, MARKER.encode() * 12, True),
                (b"url ", 1, b"", False),
                (b"alis", 1, b"", False),
                (b"url ", 0, bytes(1), False),
            )
        ):
            path = self.folder / f"{number}.mov"
            path.write_bytes(movie(kind, flags, data))
            with self.subTest(kind=kind, flags=flags, external=external):
                if external:
                    for arguments in ((path, self.file), (self.file, path)):
                        with mock.patch("subprocess.Popen") as started:
                            self.assert_file_error(module, "external-media", *arguments)
                        started.assert_not_called()
                    self.assert_rejected("external-media", self.file, path)
                else:
                    self.assertIs(module["is_movie"]("BEFORE", str(path)), True)
        for content in (b"", b"short", bytes(64), b"RIFF" + bytes(40), b"\xff" * 64):
            self.file.write_bytes(content)
            self.assertIs(module["is_movie"]("BEFORE", str(self.file)), False)

    def test_text_error_uses_stderr(self):
        result = run_cli("missing.mp4", "missing.mp4")
        self.assertEqual((result.returncode, result.stdout), (2, ""))
        self.assertIn("BEFORE does not exist or cannot be read.", result.stderr)

    def test_rejects_linked_file(self):
        alias = self.link(self.file)
        for label, arguments in (("BEFORE", (alias, self.file)), ("AFTER", (self.file, alias))):
            with self.subTest(label=label):
                message = self.assert_rejected("link-not-allowed", *arguments)
                self.assertTrue(message.startswith(label))

    def test_rejects_linked_parent(self):
        alias = self.link(self.real)
        self.assert_rejected("link-not-allowed", self.file, alias / "clip.mp4")

    def test_rejects_windows_junction(self):
        if os.name != "nt":
            self.skipTest("junctions exist only on Windows")
        alias = self.folder / MARKER
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(alias), str(self.real)],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        self.addCleanup(os.rmdir, str(alias))
        self.assert_rejected("link-not-allowed", alias / "clip.mp4", self.file)


if __name__ == "__main__":
    unittest.main()
