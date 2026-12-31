#!/usr/bin/env python3
"""Drzecik VideoDiff: offline comparison of two versions of the same video.

BEFORE and AFTER are decoded with FFmpeg into small thumbnails that are read as a
stream. The tool aligns the two versions first, so an inserted or removed passage does
not mark the rest of the video as changed. Then it compares the aligned frames block by
block and reports where they differ. A slight shift of a colour edge, which scaling and
encoders cause, is not reported. Sound is compared more coarsely, along the alignment
found in the image.

How the alignment works:
1. Anchors: short changes in the coarse image structure vote for time offsets.
2. A shortest-path search picks a sequence of offsets, with a cost for every switch.
3. Each switch is moved to the exact frame that explains both sides best.

The tool reads only the two given files and writes nothing. FFmpeg is told to refuse
playlists, network addresses and files referenced by the inputs. Paths and FFmpeg
messages are never printed. Inputs that are or pass through symbolic links or Windows
junctions are refused. The macOS system aliases /var, /tmp and /etc are the only
exception.

Network paths, devices, NTFS streams, drive-relative paths and names reserved by Windows
are refused by their text, before any file access. Items marked as offline or as cloud
placeholders, files with several hard links and movies that keep their media in other
files are refused before FFmpeg starts.

On every platform both videos must be local copies that you trust. On Windows the drive
type is checked before any file access, so inputs on mapped network drives are refused
and PATH folders on such drives are skipped. Other mounted filesystems, such as network
volumes on macOS, are not detected.

A match is confirmed only if both versions were decoded completely. If no change was
found, but a file was damaged, ended early or had unreadable audio, the tool reports an
error instead. If changes were found, the same problems are listed as warnings:
decoder-errors, incomplete-decoding and audio-not-decoded.

Drzecik · drzecik.pl
"""

from __future__ import annotations

import argparse
import json
import math
import ntpath
import os
import re
import signal
import stat
import subprocess
import sys
import threading
from array import array
from collections import Counter, defaultdict
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from fractions import Fraction
from operator import add, mul, sub
from typing import BinaryIO, Callable, Dict, Iterator, List, Optional, Sequence, Set, Tuple

TOOL = "drzecik-video-diff"
VERSION = "1.0.0"
SCHEMA_VERSION = 1
SIGNATURE = "Drzecik · drzecik.pl"

EXIT_OK = 0
EXIT_PROBLEMS = 1
EXIT_FAILURE = 2

# Resource limits.
MAX_SAMPLES = 36_000
MAX_DURATION_SECONDS = 12 * 3600
MAX_PIXELS = 8192 * 8192
MAX_PROBE_BYTES = 4 * 1024 * 1024
PROBE_TIMEOUT_SECONDS = 60
DECODE_TIMEOUT_SECONDS = 3600
MAX_LISTED_CHANGES = 1000
MAX_BOXES = 20_000
MAX_TRACKS = 1000
CHUNK_BYTES = 65_536

# A stream may end this much earlier than declared before it counts as incomplete.
END_TOLERANCE_SECONDS = 0.5
# With these warnings the absence of changes does not prove a match.
UNCONFIRMED = {"decoder-errors", "incomplete-decoding", "audio-not-decoded"}

# Only self-contained containers. Playlists and concat scripts are not on the list.
FORMATS = "mov,matroska,avi,mpegts"
FORMAT_NAMES = "MP4, MOV, MKV, WebM, AVI or MPEG-TS"

# Thumbnails are planar YUV 4:2:0.
WIDTH, HEIGHT = 64, 36
LUMA_BYTES = WIDTH * HEIGHT
CHROMA_BYTES = LUMA_BYTES // 4
FRAME_BYTES = LUMA_BYTES + 2 * CHROMA_BYTES
# Blocks of 4 x 2 thumbnail pixels are the smallest reported area.
BLOCK_COLUMNS, BLOCK_ROWS = WIDTH // 4, HEIGHT // 2
BLOCKS = BLOCK_COLUMNS * BLOCK_ROWS
# The signature of a frame holds the mean of every 4 x 4 luma cell.
SIGNATURE_COLUMNS, SIGNATURE_ROWS = WIDTH // 4, HEIGHT // 4
SIGNATURE_BYTES = SIGNATURE_COLUMNS * SIGNATURE_ROWS

DEFAULT_RATE = Fraction(25)
MAX_AUTO_FPS = 30
DEFAULT_THRESHOLD = 4.0
# Scaling can move a colour edge by about this part of a thumbnail pixel. Colour has a
# quarter of the pixels, so it suffers more than brightness, which gets no tolerance.
COLOUR_EDGE_SHIFT = 1 / 8

# Alignment.
STEPS_PER_SECOND = 6
MAX_OFFSETS = 24
MAX_ANCHOR_REPEATS = 24
ANCHOR_WINDOW_SECONDS = 4
SWITCH_COST = 1.5
CUT_SEARCH_SECONDS = 3
# Small differences are recompression noise, large ones all count the same.
ALIGNMENT_COST = tuple(0.0 if x < 2 else min(x - 1, 10) / 10 for x in range(256))
CUT_COST = tuple(min(x, 40) for x in range(256))

# Reporting.
MERGE_SECONDS = 0.25
FULL_FRAME_SHARE = 0.5
SAME_SCENE_SIMILARITY = 0.9

# Audio.
AUDIO_RATE = 8000
AUDIO_BANDS = 4
AUDIO_LIMIT_DB = 8.0
AUDIO_MIN_SECONDS = 0.3
AUDIO_GRAPH = (
    "[0:{stream}]aresample={rate}:async=1:first_pts=0,"
    "aformat=channel_layouts=mono,asplit=4[a][b][c][d];"
    "[a]lowpass=f=250[a1];"
    "[b]highpass=f=250,lowpass=f=800[b1];"
    "[c]highpass=f=800,lowpass=f=2000[c1];"
    "[d]highpass=f=2000[d1];"
    "[a1][b1][c1][d1]amerge=inputs=4[out]"
)

READ_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_BINARY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
)
# Windows symbolic links, directory junctions and links created by WSL.
LINK_REPARSE_TAGS = {0xA000000C, 0xA0000003, 0xA000001D}
# Reparse point, offline, recall on open and recall on data access.
WINDOWS_UNAVAILABLE = 0x400 | 0x1000 | 0x40000 | 0x400000
MACOS_DATALESS = 0x40000000
MACOS_ALIASES = {"/etc", "/tmp", "/var"}
# GetDriveTypeW results: removable, fixed, CD-ROM and RAM disk. Nothing is written.
# The others mean an unknown type (0), a missing root (1) and a network drive (4).
LOCAL_DRIVE_TYPES = {2, 3, 5, 6}

# Windows reserves these names in every directory and with every extension.
WINDOWS_DEVICE = re.compile(
    r"(?i)(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9\u00b9\u00b2\u00b3])"
    r"(?:[ .:].*)?"
)

Warnings = List[Tuple[str, str]]


class ToolError(Exception):
    """A usage, input or tool failure with a message that is safe to print."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# --------------------------------------------------------------------------
# Input files
# --------------------------------------------------------------------------


def is_local_path(path: str) -> bool:
    """Recognize network and device paths by their text."""
    text = path.replace("\\", "/")
    if text.startswith("//"):
        return False
    return os.name == "nt" or not f"{text}/".casefold().startswith("/dev/")


def names_device_or_stream(path: str) -> bool:
    """Find any colon except in a full drive prefix, and names reserved by Windows."""
    text = re.sub(r"^[A-Za-z]:(?=[/\\])", "", path) if os.name == "nt" else path
    return ":" in text or any(
        WINDOWS_DEVICE.fullmatch(part) for part in re.split(r"[/\\]", text)
    )


def windows_drive_type(volume_root: str) -> int:
    r"""Ask Windows for the type of a volume root such as C:\ without opening it."""
    import ctypes

    query = ctypes.WinDLL("kernel32").GetDriveTypeW  # type: ignore[attr-defined]
    query.argtypes = [ctypes.c_wchar_p]
    query.restype = ctypes.c_uint
    return query(volume_root)


def is_on_local_drive(path: str) -> bool:
    """Check the drive of an absolute path. Only Windows has drive types."""
    if os.name != "nt":
        return True
    drive = ntpath.splitdrive(path)[0]
    if re.fullmatch(r"[A-Za-z]:", drive) is None:
        return False
    return windows_drive_type(drive + "\\") in LOCAL_DRIVE_TYPES


def local_path(label: str, path: str) -> str:
    """Return an absolute path without opening it or any of its parents.

    Reserved names are refused on every system, but only in the argument itself.
    The current directory may have any name that its own system allows, but on
    Windows its drive counts for a relative path.
    """
    try:
        allowed = is_local_path(path) and not names_device_or_stream(path)
        absolute = os.path.abspath(path) if allowed else ""
        allowed = allowed and is_local_path(absolute)
        on_local_drive = allowed and is_on_local_drive(absolute)
    except (OSError, ValueError):
        raise ToolError("path-not-allowed", f"{label} is not a usable path.") from None
    if not allowed:
        raise ToolError(
            "path-not-allowed",
            f"{label} must be a plain local path. Addresses, network paths, devices, "
            "NTFS streams, drive-relative paths and names reserved by Windows are not "
            "allowed.",
        )
    if not on_local_drive:
        raise ToolError(
            "path-not-allowed",
            f"{label} must be on a local drive. Mapped network drives and unknown "
            "drive types are not allowed.",
        )
    return absolute


def is_link(info: os.stat_result) -> bool:
    return (
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_reparse_tag", 0) in LINK_REPARSE_TAGS
    )


def is_unavailable(info: os.stat_result) -> bool:
    """Recognize offline items, cloud placeholders and other reparse points."""
    return bool(
        getattr(info, "st_reparse_tag", 0)
        or getattr(info, "st_file_attributes", 0) & WINDOWS_UNAVAILABLE
        or getattr(info, "st_flags", 0) & MACOS_DATALESS
    )


def is_system_alias(path: str, info: os.stat_result) -> bool:
    """Accept only the known root-owned links that macOS keeps directly below /."""
    return sys.platform == "darwin" and path in MACOS_ALIASES and info.st_uid == 0


def check_chain(label: str, path: str) -> None:
    """Check an absolute path and all its parents, starting from the top."""
    chain = [path]
    while os.path.dirname(chain[-1]) != chain[-1]:
        chain.append(os.path.dirname(chain[-1]))
    for current in reversed(chain):
        info = os.lstat(current)
        # Windows links are reparse points too, so they are recognized first.
        if is_link(info):
            if is_system_alias(current, info):
                continue
            raise ToolError(
                "link-not-allowed",
                f"{label} is or passes through a symbolic link or junction. "
                "Pass the real path instead.",
            )
        if is_unavailable(info):
            raise ToolError(
                "item-unavailable",
                f"{label} is or passes through an offline, cloud or special item. "
                "Use a directory stored on this computer.",
            )


def file_identity(label: str, path: str) -> Tuple[int, ...]:
    """Check a local regular file and describe its current version.

    The path comes from local_path.
    """
    try:
        check_chain(label, path)
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode):
            raise ToolError("not-a-file", f"{label} must be a regular file.")
        if info.st_nlink > 1:
            raise ToolError(
                "hard-link-not-allowed",
                f"{label} has more than one hard link. Use a separate copy.",
            )
        os.close(os.open(path, READ_FLAGS))
    except (OSError, ValueError):
        raise ToolError(
            "read-error", f"{label} does not exist or cannot be read."
        ) from None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def read_boxes(stream: BinaryIO, start: int, end: int) -> Iterator[Tuple[bytes, int, int]]:
    """Yield the type and content range of MP4 boxes. Stop at the first invalid one."""
    for _ in range(MAX_BOXES):
        stream.seek(start)
        header = stream.read(16)
        size, body = int.from_bytes(header[:4], "big"), start + 8
        if size == 1:
            size, body = int.from_bytes(header[8:16], "big"), start + 16
        elif size == 0:
            size = end - start
        if body > end or not body - start <= size <= end - start:
            return
        yield header[4:8], body, start + size
        start += size


def is_movie(label: str, path: str) -> bool:
    """Recognize MP4 and MOV files, and refuse those with media in other files.

    FFmpeg does not open such media by default, but it would silently leave the track
    empty. Two exports without their sound would then look the same.
    """
    try:
        with os.fdopen(os.open(path, READ_FLAGS), "rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            boxes = [(a, b) for kind, a, b in read_boxes(stream, 0, size) if kind == b"moov"][:1]
            found = bool(boxes)
            for name in (b"trak", b"mdia", b"minf", b"dinf", b"dref"):
                boxes = [
                    (a, b)
                    for start, end in boxes
                    for kind, a, b in read_boxes(stream, start, end)
                    if kind == name
                ][:MAX_TRACKS]
            for start, end in boxes:
                # Entries follow the version, flags and count. Flag 1 means "this file".
                for _, a, b in read_boxes(stream, start + 8, end):
                    stream.seek(a)
                    entry = stream.read(min(b - a, CHUNK_BYTES))
                    if len(entry) > 4 and not entry[3] & 1 and any(entry[4:]):
                        raise ToolError(
                            "external-media",
                            f"{label} keeps its media in other files. "
                            "Export a self-contained video first.",
                        )
    except (OSError, ValueError):
        raise ToolError(
            "read-error", f"{label} does not exist or cannot be read."
        ) from None
    return found


# --------------------------------------------------------------------------
# FFmpeg
# --------------------------------------------------------------------------

RUNNING: Set["subprocess.Popen[bytes]"] = set()
CANCELLED = threading.Event()


@dataclass(frozen=True)
class Media:
    label: str
    path: str
    video_index: int
    audio_index: Optional[int]
    width: int
    height: int
    aspect: float
    rate: Optional[Fraction]
    duration: Optional[float]
    video_streams: int
    audio_streams: int
    video_duration: Optional[float] = None
    audio_duration: Optional[float] = None
    is_movie: bool = False


def is_search_folder(folder: str) -> bool:
    """Accept full local PATH entries only. This check does not access the folder."""
    if not os.path.isabs(folder) or not is_local_path(folder):
        return False
    if os.name != "nt":
        return True
    if names_device_or_stream(folder):
        return False
    try:
        return is_on_local_drive(folder)
    except (OSError, ValueError):
        return False


def find_tool(name: str) -> str:
    """Find a program in the accepted PATH folders. Other folders are not accessed.

    The accepted folders must be trusted, because links inside them are followed.
    """
    filename = name + (".exe" if os.name == "nt" else "")
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        folder = folder.strip('"')
        if not is_search_folder(folder):
            continue
        candidate = os.path.join(folder, filename)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise ToolError("tool-not-found", f"{name} was not found. Install FFmpeg and add it to PATH.")


def stop_process(process: "subprocess.Popen[bytes]") -> None:
    """Kill a program and its children, because ffmpeg can be a small launcher."""
    if os.name == "nt":
        system = os.path.join(os.environ.get("SYSTEMROOT", "C:\\Windows"), "System32")
        try:
            subprocess.run(
                [os.path.join(system, "taskkill.exe"), "/F", "/T", "/PID", str(process.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        process.kill()
    except OSError:
        # A sandbox can forbid this. The caller then waits until the program ends.
        pass


def run_both(work: Callable, items: Sequence) -> List:
    """Process both videos at once. An error or Ctrl+C in one also stops the other."""
    pool = ThreadPoolExecutor(2)
    try:
        jobs = [pool.submit(work, item) for item in items]
        done, _ = wait(jobs, return_when=FIRST_EXCEPTION)
        for job in jobs:
            if job in done:
                job.result()
        return [job.result() for job in jobs]
    except BaseException:
        CANCELLED.set()
        for process in list(RUNNING):
            stop_process(process)
        raise
    finally:
        pool.shutdown()
        CANCELLED.clear()


def stream_output(
    command: Sequence[str],
    size: int,
    consume: Callable[[bytes], bool],
    timeout: float,
    failure: ToolError,
) -> bool:
    """Pass the output of a program to consume() in chunks of the given size.

    The last chunk can be shorter. Reading stops early when consume() returns False.
    Error text is counted and dropped, because it can contain paths. Returns True if
    the program reported any errors.
    """
    # FFREPORT would make FFmpeg write a log file with local paths.
    environment = {k: v for k, v in os.environ.items() if k.upper() != "FFREPORT"}
    try:
        process = subprocess.Popen(
            list(command),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            # Windows can load libraries from the current folder, so leave it.
            cwd=os.path.dirname(command[0]),
            env=environment,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            start_new_session=os.name != "nt",
        )
    except (OSError, ValueError):
        raise ToolError("tool-failed", "FFmpeg could not be started.") from None
    RUNNING.add(process)
    if CANCELLED.is_set():
        stop_process(process)

    expired = threading.Event()
    error_bytes = [0]

    def expire() -> None:
        expired.set()
        stop_process(process)

    def drain_errors() -> None:
        while True:
            text = process.stderr.read(CHUNK_BYTES)
            if not text:
                return
            error_bytes[0] += len(text)

    timer = threading.Timer(timeout, expire)
    timer.daemon = True
    drainer = threading.Thread(target=drain_errors, daemon=True)
    timer.start()
    drainer.start()
    finished = stopped = False
    try:
        while True:
            chunk = process.stdout.read(size)
            if chunk and not consume(chunk):
                stopped = True
                break
            if len(chunk) < size:
                finished = True
                break
    finally:
        if not finished:
            stop_process(process)
        process.stdout.close()
        process.wait()
        drainer.join()
        timer.cancel()
        process.stderr.close()
        RUNNING.discard(process)
    if expired.is_set():
        raise ToolError("timeout", "FFmpeg did not finish within the time limit.")
    if process.returncode != 0 and not stopped:
        raise failure
    return error_bytes[0] > 0


def input_options(path: str, movie: bool) -> List[str]:
    """Limit FFmpeg to one local file in a self-contained container."""
    # Only the MP4 and MOV reader knows these options. Others would fail on them.
    references = ["-enable_drefs", "0", "-use_absolute_path", "0"] if movie else []
    return [
        "-protocol_whitelist", "file",
        "-format_whitelist", FORMATS,
        *references,
        "-i", "file:" + path,
    ]  # fmt: skip


def parse_fraction(value: object) -> Optional[Fraction]:
    try:
        return Fraction(str(value).replace(":", "/"))
    except (ValueError, ZeroDivisionError):
        return None


def parse_rate(stream: Dict[str, object]) -> Optional[Fraction]:
    """Prefer the nominal rate, unless the average shows a variable frame rate."""
    average = parse_fraction(stream.get("avg_frame_rate"))
    nominal = parse_fraction(stream.get("r_frame_rate"))
    if average and nominal and abs(nominal - average) <= average / 50:
        average = nominal
    return average if average and Fraction(1, 10) <= average <= 1000 else None


def parse_seconds(*values: object) -> Optional[float]:
    for value in values:
        try:
            seconds = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if math.isfinite(seconds) and seconds > 0:
            return seconds
    return None


def stream_seconds(stream: Dict[str, object], container: Optional[float]) -> Optional[float]:
    """Read the declared length of one stream. Matroska keeps it in a tag."""
    seconds = parse_seconds(stream.get("duration"))
    if seconds is None:
        for name, value in (stream.get("tags") or {}).items():
            match = re.fullmatch(r"(\d{1,4}):(\d\d):(\d\d(?:\.\d+)?)", str(value))
            if match and name.upper().startswith("DURATION"):
                hours, minutes, rest = match.groups()
                seconds = int(hours) * 3600 + int(minutes) * 60 + float(rest)
                break
    # A stream cannot be longer than its container, but an old tag can say so.
    return min(seconds, container) if seconds and container else seconds


def ended_early(decoded: float, declared: Optional[float], fps: Fraction) -> bool:
    tolerance = max(END_TOLERANCE_SECONDS, float(2 / fps))
    return declared is not None and decoded < declared - tolerance


def display_aspect(stream: Dict[str, object], width: int, height: int) -> float:
    ratio = parse_fraction(stream.get("sample_aspect_ratio"))
    aspect = width / height * float(ratio if ratio and ratio > 0 else 1)
    for item in stream.get("side_data_list") or []:
        rotation = item.get("rotation") if isinstance(item, dict) else None
        if isinstance(rotation, (int, float)) and round(rotation) % 180 == 90:
            aspect = 1 / aspect
    return aspect


def probe(ffprobe: str, label: str, path: str, movie: bool) -> Media:
    unsupported = ToolError(
        "unsupported-media", f"{label} is not a readable {FORMAT_NAMES} video."
    )
    chunks: List[bytes] = []

    def collect(chunk: bytes) -> bool:
        chunks.append(chunk)
        return len(chunks) * CHUNK_BYTES <= MAX_PROBE_BYTES

    command = [
        ffprobe, "-v", "error", "-show_format", "-show_streams", "-of", "json",
        *input_options(path, movie),
    ]  # fmt: skip
    stream_output(command, CHUNK_BYTES, collect, PROBE_TIMEOUT_SECONDS, unsupported)
    try:
        report = json.loads(b"".join(chunks).decode("utf-8", errors="replace"))
        streams = report["streams"]
        videos = [
            item
            for item in streams
            if item.get("codec_type") == "video"
            and not (item.get("disposition") or {}).get("attached_pic")
        ]
        audios = [item for item in streams if item.get("codec_type") == "audio"]
        if not videos:
            raise ToolError("no-video", f"{label} has no video stream.")
        video = videos[0]
        width, height = int(video["width"]), int(video["height"])
        if width <= 0 or height <= 0:
            raise unsupported
        if width * height > MAX_PIXELS:
            raise ToolError("frame-too-large", f"{label} has frames above the size limit.")
        container = parse_seconds((report.get("format") or {}).get("duration"))
        return Media(
            label=label,
            path=path,
            video_index=int(video["index"]),
            audio_index=int(audios[0]["index"]) if audios else None,
            width=width,
            height=height,
            aspect=display_aspect(video, width, height),
            rate=parse_rate(video),
            duration=parse_seconds(container, video.get("duration")),
            video_streams=len(videos),
            audio_streams=len(audios),
            video_duration=stream_seconds(video, container),
            audio_duration=stream_seconds(audios[0], container) if audios else None,
            is_movie=movie,
        )
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        raise unsupported from None


def choose_fps(
    media: Sequence[Media], requested: Optional[Fraction], warnings: Warnings
) -> Fraction:
    """Use the native frame rate, divided evenly to stay within the limits."""
    rates = [item.rate for item in media if item.rate]
    longest = max((item.duration or 0.0) for item in media)
    if longest > MAX_DURATION_SECONDS:
        raise ToolError(
            "too-long", f"Videos above {MAX_DURATION_SECONDS // 3600} hours are not supported."
        )
    if requested is None:
        native = max(rates) if rates else DEFAULT_RATE
        fps = native / math.ceil(native / MAX_AUTO_FPS)
    else:
        fps = requested
    samples = math.ceil(longest * fps)
    if samples > MAX_SAMPLES:
        fps /= math.ceil(samples / MAX_SAMPLES)
        warnings.append(
            (
                "reduced-sampling",
                f"The videos are long, so only {float(fps):.3g} frames per second were "
                "compared. Shorter changes can be missed and times are less exact.",
            )
        )
    return fps


@dataclass
class Samples:
    frames: List[bytes]
    signatures: List[bytes]
    had_errors: bool = False


def make_signature(frame: bytes) -> bytes:
    """Average every 4 x 4 luma cell."""
    values = bytearray()
    for top in range(0, LUMA_BYTES, WIDTH * 4):
        rows = (frame[top + WIDTH * row : top + WIDTH * (row + 1)] for row in range(4))
        columns = list(map(sum, zip(*rows)))
        values.extend(sum(columns[x : x + 4]) // 16 for x in range(0, WIDTH, 4))
    return bytes(values)


def make_samples(frames: Sequence[bytes]) -> Samples:
    return Samples(list(frames), [make_signature(frame) for frame in frames])


def read_video(ffmpeg: str, media: Media, fps: Fraction) -> Samples:
    samples = Samples([], [])

    def consume(frame: bytes) -> bool:
        if len(frame) == FRAME_BYTES:
            if len(samples.frames) > MAX_SAMPLES + 1000:
                raise ToolError(
                    "too-long",
                    f"{media.label} is longer than it declares. Pass a lower --fps value.",
                )
            samples.frames.append(frame)
            samples.signatures.append(make_signature(frame))
        return True

    filters = (
        f"fps=fps={fps.numerator}/{fps.denominator}:start_time=0,"
        f"scale={WIDTH}:{HEIGHT}:flags=area:out_range=tv,format=yuv420p"
    )
    command = [
        ffmpeg, "-nostdin", "-hide_banner", "-v", "error",
        *input_options(media.path, media.is_movie),
        "-map", f"0:{media.video_index}", "-an", "-sn", "-dn", "-vf", filters,
        "-c:v", "rawvideo", "-f", "rawvideo", "pipe:1",
    ]  # fmt: skip
    failure = ToolError("decode-failed", f"FFmpeg could not decode the video in {media.label}.")
    samples.had_errors = stream_output(
        command, FRAME_BYTES, consume, DECODE_TIMEOUT_SECONDS, failure
    )
    if not samples.frames:
        raise failure
    return samples


# --------------------------------------------------------------------------
# Alignment
# --------------------------------------------------------------------------


@dataclass
class Piece:
    """Samples first..last of BEFORE that match AFTER at one offset."""

    first: int
    last: int
    offset: int
    mismatch: float


@dataclass(frozen=True)
class Segment:
    """Samples start..end-1 of BEFORE aligned with AFTER at one offset."""

    start: int
    end: int
    offset: int


@dataclass(frozen=True)
class Cut:
    position: int
    earliest: int
    latest: int


def region_hashes(signature: bytes) -> List[int]:
    """Describe edges in six image regions, so a local change spares the others."""
    hashes = []
    for top in range(0, SIGNATURE_ROWS, 3):
        for left in (0, SIGNATURE_COLUMNS // 2):
            value = 0
            for row in range(top, top + 3):
                start = row * SIGNATURE_COLUMNS + left
                for x in range(start, start + SIGNATURE_COLUMNS // 2 - 1):
                    value = value * 2 + (signature[x + 1] - signature[x] > 5)
            hashes.append(value)
    return hashes


def anchors(signatures: Sequence[bytes]) -> Iterator[Tuple[int, Tuple[int, int, int]]]:
    """Yield the moments when a region changes, keyed by its old and new look."""
    previous: List[Optional[int]] = [None] * 6
    for position, signature in enumerate(signatures):
        for region, value in enumerate(region_hashes(signature)):
            old = previous[region]
            if old is not None and value != old:
                yield position, (region, old, value)
            previous[region] = value


def candidate_offsets(before: Samples, after: Samples, fps: float) -> List[int]:
    """Collect time offsets supported by anchors in any part of BEFORE."""
    index: Dict[Tuple[int, int, int], List[int]] = defaultdict(list)
    for position, key in anchors(after.signatures):
        index[key].append(position)

    window = max(1, round(fps * ANCHOR_WINDOW_SECONDS))
    totals: Counter = Counter()
    votes: Counter = Counter()
    current = 0
    for position, key in anchors(before.signatures):
        if position // window != current:
            totals.update(dict(votes.most_common(3)))
            votes.clear()
            current = position // window
        matches = index.get(key, ())
        if 0 < len(matches) <= MAX_ANCHOR_REPEATS:
            for match in matches:
                votes[match - position] += 1 / len(matches)
    totals.update(dict(votes.most_common(3)))

    offsets = {0, len(after.frames) - len(before.frames)}
    for offset, _ in totals.most_common():
        if len(offsets) >= MAX_OFFSETS:
            break
        offsets.add(offset)
    return sorted(o for o in offsets if -len(before.frames) < o < len(after.frames))


def signature_mismatch(first: bytes, second: bytes) -> float:
    """Return 0 for the same picture and 1 for an unrelated one."""
    total = sum(map(ALIGNMENT_COST.__getitem__, map(abs, map(sub, first, second))))
    return min(1.0, 3 * total / SIGNATURE_BYTES)


def find_path(
    before: Samples, after: Samples, offsets: Sequence[int], fps: float
) -> List[Piece]:
    """Find the cheapest sequence of offsets with dynamic programming."""
    first, second = before.signatures, after.signatures
    step = max(1, round(fps / STEPS_PER_SECOND))
    weight = step * STEPS_PER_SECOND / fps
    steps = (len(first) - 1) // step + 1
    count = len(offsets)

    def switch_cost(size: int) -> float:
        return SWITCH_COST + min(SWITCH_COST, 0.05 * size / fps)

    def edge_cost(size: int) -> float:
        """Price samples left over at the start or end. One sample is rounding."""
        return switch_cost(size) if size > 1 else 0.0

    # A larger offset skips samples of AFTER, a smaller one skips samples of BEFORE.
    moves = []
    for target in offsets:
        options = []
        for source_index, source in enumerate(offsets):
            if source != target:
                lag = 1 if target > source else (source - target) // step + 1
                options.append((source_index, lag, switch_cost(abs(target - source))))
        moves.append(options)

    entries = [max(0, -(offset // step)) for offset in offsets]
    scores: List[List[float]] = []
    origins: List[List[int]] = []
    for time in range(steps):
        position = time * step
        row = [math.inf] * count
        origin = [-1] * count
        for k, offset in enumerate(offsets):
            other = position + offset
            if not 0 <= other < len(second):
                continue
            best, source = math.inf, -1
            if time == entries[k]:
                best = edge_cost(abs(offset))
            if time and scores[time - 1][k] < best:
                best, source = scores[time - 1][k], count + k
            for source_index, lag, cost in moves[k]:
                if time >= lag and scores[time - lag][source_index] + cost < best:
                    best = scores[time - lag][source_index] + cost
                    source = lag * count + source_index
            if best < math.inf:
                row[k] = best + weight * signature_mismatch(first[position], second[other])
                origin[k] = source
        scores.append(row)
        origins.append(origin)

    finish, state, lowest = 0, 0, math.inf
    for k, offset in enumerate(offsets):
        last = min(len(first), len(second) - offset) - 1
        if last < 0:
            continue
        time = last // step
        total = scores[time][k] + edge_cost(abs(len(second) - len(first) - offset))
        if total < lowest:
            finish, state, lowest = time, k, total

    pieces: List[Piece] = []
    time = finish
    while True:
        position, offset = time * step, offsets[state]
        value = signature_mismatch(first[position], second[position + offset])
        if pieces and pieces[-1].offset == offset:
            piece = pieces[-1]
            size = (piece.last - piece.first) // step + 1
            piece.mismatch += (value - piece.mismatch) / (size + 1)
            piece.first = position
        else:
            pieces.append(Piece(position, position, offset, value))
        source = origins[time][state]
        if source < 0:
            break
        lag, state = divmod(source, count)
        time -= lag
    return pieces[::-1]


def merge_equal_offsets(pieces: Sequence[Piece]) -> List[Piece]:
    merged: List[Piece] = []
    for piece in pieces:
        if merged and merged[-1].offset == piece.offset:
            old = merged[-1]
            old_size = old.last - old.first + 1
            size = piece.last - piece.first + 1
            old.mismatch = (old.mismatch * old_size + piece.mismatch * size) / (
                old_size + size
            )
            old.last = piece.last
        else:
            merged.append(piece)
    return merged


def drop_weak_pieces(pieces: List[Piece], fps: float) -> List[Piece]:
    """Remove accidental matches inside passages that were replaced."""
    pieces = merge_equal_offsets(pieces)
    while len(pieces) > 1:
        weak = []
        for position, piece in enumerate(pieces):
            inner = 0 < position < len(pieces) - 1
            short = piece.last - piece.first < fps / 2
            if piece.mismatch > 0.5 or (short and (inner or piece.mismatch > 0.1)):
                weak.append(piece)
        if not weak:
            break
        worst = max(weak, key=lambda piece: (piece.mismatch, piece.first - piece.last))
        pieces = merge_equal_offsets([piece for piece in pieces if piece is not worst])
    return pieces


def cut_cost(first: bytes, second: bytes) -> float:
    """Compare thumbnails precisely enough to tell neighbouring frames apart."""
    pairs = map(sub, first[:LUMA_BYTES], second[:LUMA_BYTES])
    return sum(map(CUT_COST.__getitem__, map(abs, pairs))) / LUMA_BYTES


def refine_offsets(before: Samples, after: Samples, pieces: List[Piece]) -> None:
    """Correct offsets by up to two samples, keeping the pieces in order."""
    for number, piece in enumerate(pieces):
        low, high = 0, len(after.frames) - 1
        if number:
            low = pieces[number - 1].last + pieces[number - 1].offset + 1
        if number + 1 < len(pieces):
            high = pieces[number + 1].first + pieces[number + 1].offset - 1
        length = piece.last - piece.first
        probes = sorted({piece.first + length * k // 15 for k in range(16)})
        best, chosen = math.inf, piece.offset
        for delta in (0, -1, 1, -2, 2):
            offset = piece.offset + delta
            if piece.first + offset < low or piece.last + offset > high:
                continue
            cost = sum(cut_cost(before.frames[i], after.frames[i + offset]) for i in probes)
            if cost < best * 0.98:
                best, chosen = cost, offset
        piece.offset = chosen


@dataclass
class Audio:
    """Cumulative energy per sample for each frequency band."""

    energy: List[List[float]]
    had_errors: bool = False
    ended_early: bool = False


def audio_levels(audio: Audio, start: int, end: int) -> List[float]:
    return [
        10 * math.log10(max((band[end] - band[start]) / (end - start), 1e-12))
        for band in audio.energy
    ]


def level_difference(first: Sequence[float], second: Sequence[float]) -> float:
    """Compare band levels in dB and ignore bands that are close to inaudible."""
    floor = max(-50.0, max(*first, *second) - 25)
    return max(abs(max(a, floor) - max(b, floor)) for a, b in zip(first, second))


def place_cut(
    before: Samples,
    after: Samples,
    left: Piece,
    right: Piece,
    start: int,
    fps: float,
    audio: Optional[Tuple[Audio, Audio]],
) -> Cut:
    """Find the sample of BEFORE where the left offset stops and the right one starts."""
    reach = round(fps * CUT_SEARCH_SECONDS)
    removed = max(0, left.offset - right.offset)
    low = max(start, left.last + 1 - reach)
    high = min(right.last + 1, right.first + reach) - removed

    def total_costs(cost: Callable[[int, int], float], begin: int, end: int) -> List[float]:
        head, tail = [0.0], [0.0]
        for i in range(begin, end):
            head.append(head[-1] + cost(i, i + left.offset))
        for i in range(end - 1, begin - 1, -1):
            tail.append(tail[-1] + cost(i + removed, i + removed + right.offset))
        return list(map(add, head, reversed(tail)))

    def image_cost(i: int, j: int) -> float:
        return cut_cost(before.frames[i], after.frames[j])

    totals = total_costs(image_cost, low, high)
    best = min(totals)
    noise = min(2.0, best / max(1, high - low))
    options = [low + k for k, total in enumerate(totals) if total <= best + 1 + 4 * noise]
    position = low + totals.index(best)

    if audio and len(options) > 1:
        first_audio, second_audio = audio

        def sound_cost(i: int, j: int) -> float:
            return level_difference(
                audio_levels(first_audio, i, i + 1), audio_levels(second_audio, j, j + 1)
            )

        begin = options[0]
        totals = total_costs(sound_cost, begin, options[-1])
        best = min(totals)
        if totals[position - begin] > best + 3:
            position = begin + totals.index(best)
        options = [begin + k for k, total in enumerate(totals) if total <= best + 3]
    return Cut(position, min(options[0], position), max(options[-1], position))


def build_segments(
    before: Samples,
    after: Samples,
    pieces: Sequence[Piece],
    fps: float,
    audio: Optional[Tuple[Audio, Audio]],
) -> Tuple[List[Segment], List[Cut]]:
    segments, cuts = [], []
    start = max(0, -pieces[0].offset)
    for left, right in zip(pieces, pieces[1:]):
        cut = place_cut(before, after, left, right, start, fps, audio)
        segments.append(Segment(start, cut.position, left.offset))
        cuts.append(cut)
        start = cut.position + max(0, left.offset - right.offset)
    offset = pieces[-1].offset
    end = min(len(before.frames), len(after.frames) - offset)
    segments.append(Segment(start, end, offset))
    return segments, cuts


# --------------------------------------------------------------------------
# Comparison
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Difference:
    peak: float
    blocks: Tuple[Tuple[int, int], ...]


@dataclass
class Run:
    """Consecutive different samples of the same kind, in BEFORE positions."""

    start: int
    end: int
    kind: str
    peak: float
    samples: int
    share_total: float
    box: Tuple[int, int, int, int]

    def __len__(self) -> int:
        return self.end - self.start

    def join(self, other: "Run") -> None:
        if len(other) > len(self):
            self.kind = other.kind
        self.start = min(self.start, other.start)
        self.end = max(self.end, other.end)
        self.peak = max(self.peak, other.peak)
        self.samples += other.samples
        self.share_total += other.share_total
        a, b = self.box, other.box
        self.box = (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


@dataclass
class Change:
    kind: str
    before: Tuple[int, int]
    after: Tuple[int, int]
    peak: Optional[float] = None
    scope: Optional[str] = None
    box: Optional[Tuple[int, int, int, int]] = None
    earliest: Optional[int] = None
    latest: Optional[int] = None


@dataclass
class Comparison:
    segments: List[Segment]
    changes: List[Change]
    matched: int
    warnings: Warnings = field(default_factory=list)


def colour_difference(
    first: bytes, second: bytes, differences: Sequence[int], position: int, limit: float
) -> float:
    """Average the two pixels of a colour block. Return 0 if a slight shift explains them.

    Scaling and encoders place colour edges slightly differently. An edge has to be in
    both pictures at the same place, so new and removed objects count in full.
    """
    value = (differences[position] + differences[position + 1]) / 2
    if value <= limit:
        return value
    width = WIDTH // 2
    start = LUMA_BYTES + (position - LUMA_BYTES) // CHROMA_BYTES * CHROMA_BYTES
    rest = 0.0
    for place in (position, position + 1):
        row, column = divmod(place - start, width)
        near = []
        if column > 0:
            near.append(place - 1)
        if column < width - 1:
            near.append(place + 1)
        if row > 0:
            near.append(place - width)
        if row < HEIGHT // 2 - 1:
            near.append(place + width)
        step = min(max(abs(image[place] - image[x]) for x in near) for image in (first, second))
        rest += max(0.0, differences[place] - COLOUR_EDGE_SHIFT * step)
    return value if rest / 2 > limit else 0.0


def frame_difference(first: bytes, second: bytes, limit: float) -> Optional[Difference]:
    """List the blocks whose mean difference in brightness or colour is above the limit."""
    differences = list(map(abs, map(sub, first, second)))
    if max(differences) <= limit:
        return None
    peak = 0.0
    blocks = []
    for row in range(BLOCK_ROWS):
        base = row * 2 * WIDTH
        columns = list(
            map(
                add,
                differences[base : base + WIDTH],
                differences[base + WIDTH : base + 2 * WIDTH],
            )
        )
        u = LUMA_BYTES + row * (WIDTH // 2)
        v = u + CHROMA_BYTES
        for column in range(BLOCK_COLUMNS):
            x = 2 * column
            value = max(
                sum(columns[2 * x : 2 * x + 4]) / 8,
                colour_difference(first, second, differences, u + x, limit),
                colour_difference(first, second, differences, v + x, limit),
            )
            if value > limit:
                blocks.append((row, column))
                peak = max(peak, value)
    return Difference(peak, tuple(blocks)) if blocks else None


def sample_difference(
    before: Samples, after: Samples, i: int, j: int, limit: float
) -> Optional[Difference]:
    """Compare two samples and tolerate a timing error of one sample.

    A neighbour is used only if it differs in fewer blocks. Otherwise ordinary motion
    would enlarge the reported area of a local change.
    """
    best = frame_difference(before.frames[i], after.frames[j], limit)
    for other in (j - 1, j + 1):
        if best is None:
            break
        if 0 <= other < len(after.frames):
            difference = frame_difference(before.frames[i], after.frames[other], limit)
            if difference is None or len(difference.blocks) < len(best.blocks):
                best = difference
    return best


def similarity(first: bytes, second: bytes) -> float:
    """Correlate two signatures, so a graded or dimmed scene is still recognized."""
    mean_a, mean_b = sum(first) / len(first), sum(second) / len(second)
    a = [value - mean_a for value in first]
    b = [value - mean_b for value in second]
    power = math.sqrt(sum(map(mul, a, a)) * sum(map(mul, b, b)))
    return sum(map(mul, a, b)) / power if power else 0.0


def scan_segment(
    before: Samples, after: Samples, segment: Segment, limit: float, gap: int
) -> List[Run]:
    """Find different samples in an aligned segment and group them into runs."""
    runs: List[Run] = []
    for i in range(segment.start, segment.end):
        j = i + segment.offset
        difference = sample_difference(before, after, i, j, limit)
        if difference is None:
            continue
        share = len(difference.blocks) / BLOCKS
        replaced = (
            share >= FULL_FRAME_SHARE
            and similarity(before.signatures[i], after.signatures[j]) < SAME_SCENE_SIMILARITY
        )
        kind = "replaced" if replaced else "modified"
        rows = [row for row, _ in difference.blocks]
        columns = [column for _, column in difference.blocks]
        box = (min(columns), min(rows), max(columns) + 1, max(rows) + 1)
        run = Run(i, i + 1, kind, difference.peak, 1, share, box)
        if runs and runs[-1].kind == kind and i - runs[-1].end <= gap:
            runs[-1].join(run)
        else:
            runs.append(run)

    # Join a short run with its neighbour, for example one odd frame in a new shot.
    grouped: List[Run] = []
    for run in runs:
        if grouped and run.start - grouped[-1].end <= gap:
            old = grouped[-1]
            if run.kind == old.kind or min(len(run), len(old)) <= gap:
                old.join(run)
                continue
        grouped.append(run)
    return grouped


def join_change(
    before: Tuple[int, int],
    after: Tuple[int, int],
    left: List[Run],
    right: List[Run],
    left_offset: int,
    right_offset: int,
    gap: int,
) -> Change:
    """Describe a break in the alignment together with the replaced frames around it."""
    (a_start, a_end), (b_start, b_end) = before, after
    peak = None
    if left and a_start - left[-1].end <= gap:
        run = left[-1]
        if len(run) <= gap:
            left.pop()
        elif run.kind == "replaced":
            left.pop()
            a_start, b_start, peak = run.start, run.start + left_offset, run.peak
    if right and right[0].start - a_end <= gap:
        run = right[0]
        if len(run) <= gap:
            right.pop(0)
        elif run.kind == "replaced":
            right.pop(0)
            a_end, b_end = run.end, run.end + right_offset
            peak = max(peak or 0.0, run.peak)
    if a_end > a_start and b_end > b_start:
        kind = "replaced"
    else:
        kind = "inserted" if b_end > b_start else "removed"
    return Change(kind, (a_start, a_end), (b_start, b_end), peak)


def compare_images(
    before: Samples,
    after: Samples,
    fps: Fraction,
    limit: float,
    audio: Optional[Tuple[Audio, Audio]] = None,
) -> Comparison:
    rate = float(fps)
    total_before, total_after = len(before.frames), len(after.frames)
    pieces = find_path(before, after, candidate_offsets(before, after, rate), rate)
    pieces = drop_weak_pieces(pieces, rate)
    if len(pieces) == 1 and pieces[0].mismatch > 0.5:
        # Nothing matches, so a shared start is the only sensible reference.
        pieces = [Piece(0, min(total_before, total_after) - 1, 0, pieces[0].mismatch)]
    else:
        refine_offsets(before, after, pieces)
        pieces = merge_equal_offsets(pieces)
    segments, cuts = build_segments(before, after, pieces, rate, audio)

    gap = max(2, round(rate * MERGE_SECONDS))
    runs = [scan_segment(before, after, segment, limit, gap) for segment in segments]
    aligned = sum(segment.end - segment.start for segment in segments)
    matched = aligned - sum(run.samples for group in runs for run in group)

    changes: List[Change] = []
    drift = 0
    nothing = Segment(0, 0, 0)
    finish = Segment(total_before, total_before, total_after - total_before)
    borders = [nothing, *segments, finish]
    for number, (left, right) in enumerate(zip(borders, borders[1:])):
        a_range = (left.end, right.start)
        b_range = (left.end + left.offset, right.start + right.offset)
        size = max(a_range[1] - a_range[0], b_range[1] - b_range[0])
        if size <= 1:
            drift += size
            continue
        change = join_change(
            a_range,
            b_range,
            runs[number - 1] if number else [],
            runs[number] if number < len(runs) else [],
            left.offset,
            right.offset,
            gap,
        )
        if 0 < number < len(segments) and change.kind != "replaced":
            change.earliest = cuts[number - 1].earliest
            change.latest = cuts[number - 1].latest
        changes.append(change)

    brief = 0
    for segment, group in zip(segments, runs):
        for run in group:
            if len(run) < 2 and run.peak < 2 * limit:
                brief += 1
                continue
            change = Change(
                run.kind,
                (run.start, run.end),
                (run.start + segment.offset, run.end + segment.offset),
                run.peak,
            )
            if run.kind == "modified":
                full = run.share_total / run.samples >= FULL_FRAME_SHARE
                change.scope = "full-frame" if full else "local"
                change.box = run.box
            changes.append(change)
    changes.sort(key=lambda change: (change.after, change.before))

    result = Comparison(segments, changes, matched)
    for number, change in enumerate(changes, 1):
        if change.earliest is None or change.latest is None:
            continue
        if (change.latest - change.earliest) / rate > MERGE_SECONDS:
            result.warnings.append(
                (
                    "ambiguous-position",
                    f"Change {number} can start anywhere between "
                    f"{timecode(change.earliest, fps)} and {timecode(change.latest, fps)} "
                    "in BEFORE, because the frames around it look the same.",
                )
            )
    if brief:
        noun = "difference was" if brief == 1 else "differences were"
        result.warnings.append(
            ("brief-differences", f"{brief} weak single-frame {noun} ignored.")
        )
    if drift > 1:
        result.warnings.append(
            (
                "timing-drift",
                f"The timing shifts by one frame in {drift} places. "
                "These shifts are not listed as changes.",
            )
        )
    if matched < 0.2 * max(total_before, total_after):
        result.warnings.append(
            (
                "weak-alignment",
                "Less than 20% of the video matches, so the alignment is unreliable. "
                "Check that both files are versions of the same video.",
            )
        )
    return result


# --------------------------------------------------------------------------
# Audio
# --------------------------------------------------------------------------


@dataclass
class AudioChange:
    kind: str
    before: Optional[Tuple[int, int]]
    after: Optional[Tuple[int, int]]
    peak: Optional[float] = None


def read_audio(ffmpeg: str, media: Media, fps: Fraction, count: int) -> Audio:
    """Measure the energy of four frequency bands for every video sample."""
    energy: List[List[float]] = [[0.0] for _ in range(AUDIO_BANDS)]
    buffer = bytearray()
    position = 0
    unit = 2 * AUDIO_BANDS

    def boundary(number: int) -> int:
        return number * AUDIO_RATE * fps.denominator // fps.numerator

    def consume(chunk: bytes) -> bool:
        nonlocal position
        buffer.extend(chunk)
        used = 0
        while position < count:
            size = (boundary(position + 1) - boundary(position)) * unit
            if len(buffer) - used < size:
                break
            values = array("h")
            values.frombytes(bytes(buffer[used : used + size]))
            if sys.byteorder == "big":
                values.byteswap()
            for channel, band in enumerate(energy):
                track = values[channel::AUDIO_BANDS]
                power = sum(map(mul, track, track)) / max(1, len(track)) / 32768**2
                band.append(band[-1] + power)
            used += size
            position += 1
        del buffer[:used]
        return position < count

    command = [
        ffmpeg, "-nostdin", "-hide_banner", "-v", "error",
        *input_options(media.path, media.is_movie),
        "-filter_complex", AUDIO_GRAPH.format(stream=media.audio_index, rate=AUDIO_RATE),
        "-map", "[out]", "-vn", "-sn", "-dn", "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1",
    ]  # fmt: skip
    failure = ToolError("decode-failed", f"FFmpeg could not decode the audio in {media.label}.")
    had_errors = stream_output(command, CHUNK_BYTES, consume, DECODE_TIMEOUT_SECONDS, failure)
    if media.audio_duration is None:
        early = position == 0
    else:
        needed = min(media.audio_duration, float(count / fps))
        early = ended_early(float(position / fps), needed, fps)
    # Sound that ends before the image is treated as silence.
    for band in energy:
        band.extend([band[-1]] * (count + 1 - len(band)))
    return Audio(energy, had_errors, early)


def compare_audio(
    before: Audio, after: Audio, segments: Sequence[Segment], fps: float
) -> List[AudioChange]:
    """Compare band levels in a short window around every aligned sample."""
    reach = max(1, round(fps * 0.125))
    changes: List[AudioChange] = []
    for segment in segments:
        runs: List[List[float]] = []
        for i in range(segment.start, segment.end):
            low, high = max(segment.start, i - reach), min(segment.end, i + reach + 1)
            difference = level_difference(
                audio_levels(before, low, high),
                audio_levels(after, low + segment.offset, high + segment.offset),
            )
            if difference < AUDIO_LIMIT_DB:
                continue
            if runs and i - runs[-1][1] <= AUDIO_MIN_SECONDS * fps:
                runs[-1][1] = i + 1
                runs[-1][2] = max(runs[-1][2], difference)
            else:
                runs.append([i, i + 1, difference])
        for start, end, peak in runs:
            if (end - start) / fps >= AUDIO_MIN_SECONDS:
                a, b = int(start), int(end)
                other = (a + segment.offset, b + segment.offset)
                changes.append(AudioChange("audio-changed", (a, b), other, peak))
    return changes


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------


def timecode(sample: int, fps: Fraction) -> str:
    milliseconds = round(sample * 1000 / fps)
    seconds, milliseconds = divmod(milliseconds, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}.{milliseconds:03}"


def describe_range(
    samples: Optional[Tuple[int, int]], fps: Fraction
) -> Optional[Dict[str, object]]:
    if samples is None:
        return None
    start, end = samples
    return {
        "start_seconds": round(float(start / fps), 3),
        "end_seconds": round(float(end / fps), 3),
        "start": timecode(start, fps),
        "end": timecode(end, fps),
    }


def percent(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(value * 100 / 255, 1)


def describe_change(number: int, change: Change, fps: Fraction) -> Dict[str, object]:
    before_size = change.before[1] - change.before[0]
    after_size = change.after[1] - change.after[0]
    region = None
    if change.box:
        left, top, right, bottom = change.box
        region = {
            "left": round(100 * left / BLOCK_COLUMNS, 1),
            "top": round(100 * top / BLOCK_ROWS, 1),
            "right": round(100 * right / BLOCK_COLUMNS, 1),
            "bottom": round(100 * bottom / BLOCK_ROWS, 1),
        }
    uncertainty = None
    if change.earliest is not None and change.latest is not None:
        uncertainty = round(float((change.latest - change.earliest) / fps), 3)
    return {
        "number": number,
        "type": change.kind,
        "scope": change.scope,
        "before": describe_range(change.before, fps),
        "after": describe_range(change.after, fps),
        "duration_change_seconds": round(float((after_size - before_size) / fps), 3),
        "region_percent": region,
        "peak_difference_percent": percent(change.peak),
        "position_uncertainty_seconds": uncertainty,
    }


def describe_media(media: Media, samples: Samples, fps: Fraction) -> Dict[str, object]:
    return {
        "duration_seconds": round(float(len(samples.frames) / fps), 3),
        "width": media.width,
        "height": media.height,
        "frame_rate": round(float(media.rate), 3) if media.rate else None,
        "has_audio": media.audio_index is not None,
    }


def media_warnings(media: Sequence[Media], warnings: Warnings) -> None:
    before, after = media
    if abs(before.aspect / after.aspect - 1) > 0.02:
        warnings.append(
            (
                "aspect-ratio",
                "The videos have different aspect ratios. Both were stretched to the same "
                "shape, so reframing can appear as a change of the whole video.",
            )
        )
    for item in media:
        if item.video_streams > 1:
            warnings.append(
                ("extra-video", f"{item.label} has several video streams. Only the first was used.")
            )
        if item.audio_streams > 1:
            warnings.append(
                ("extra-audio", f"{item.label} has several audio tracks. Only the first was used.")
            )


def envelope(status: str, exit_code: int) -> Dict[str, object]:
    return {
        "tool": TOOL,
        "version": VERSION,
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "exit_code": exit_code,
    }


def load_audio(
    ffmpeg: str,
    media: Sequence[Media],
    counts: Sequence[int],
    fps: Fraction,
    warnings: Warnings,
) -> Tuple[str, Optional[Tuple[Audio, Audio]]]:
    """Return the audio status and, if both tracks are usable, their levels."""
    present = [item.audio_index is not None for item in media]
    if not any(present):
        warnings.append(
            ("no-audio", "Neither video has an audio track, so only the image was compared.")
        )
        return "not-present", None
    if not all(present):
        missing = "AFTER" if present[0] else "BEFORE"
        return f"missing-in-{missing.lower()}", None
    try:
        first, second = run_both(
            lambda pair: read_audio(ffmpeg, pair[0], fps, pair[1]), list(zip(media, counts))
        )
    except ToolError:
        warnings.append(
            ("audio-not-decoded", "The audio could not be decoded, so only the image was compared.")
        )
        return "not-decoded", None
    return "compared", (first, second)


def compare(
    before: str, after: str, requested: Optional[Fraction], threshold: float
) -> Dict[str, object]:
    labels = ("BEFORE", "AFTER")
    # Both paths are checked before the first file access.
    paths = [local_path(label, path) for label, path in zip(labels, (before, after))]
    identities = [file_identity(label, path) for label, path in zip(labels, paths)]
    movies = [is_movie(label, path) for label, path in zip(labels, paths)]
    ffmpeg, ffprobe = find_tool("ffmpeg"), find_tool("ffprobe")
    media = [probe(ffprobe, *item) for item in zip(labels, paths, movies)]

    warnings: Warnings = []
    media_warnings(media, warnings)
    fps = choose_fps(media, requested, warnings)
    first, second = run_both(lambda item: read_video(ffmpeg, item, fps), media)
    counts = (len(first.frames), len(second.frames))
    audio_status, audio = load_audio(ffmpeg, media, counts, fps, warnings)
    for label, path, identity in zip(labels, paths, identities):
        if file_identity(label, path) != identity:
            raise ToolError("input-changed", f"{label} changed while it was being read.")
    for number, (label, samples) in enumerate(zip(labels, (first, second))):
        if samples.had_errors or (audio and audio[number].had_errors):
            warnings.append(
                ("decoder-errors", f"{label} is damaged in places, so the result can be incomplete.")
            )
        short = ended_early(float(counts[number] / fps), media[number].video_duration, fps)
        if short or (audio and audio[number].ended_early):
            warnings.append(
                (
                    "incomplete-decoding",
                    f"{label} ended earlier than it declares, so the result can be incomplete.",
                )
            )

    comparison = compare_images(first, second, fps, threshold * 255 / 100, audio)
    warnings.extend(comparison.warnings)
    if audio:
        audio_changes = compare_audio(*audio, comparison.segments, float(fps))
    elif audio_status == "missing-in-after":
        audio_changes = [AudioChange("audio-track-removed", (0, counts[0]), None)]
    elif audio_status == "missing-in-before":
        audio_changes = [AudioChange("audio-track-added", None, (0, counts[1]))]
    else:
        audio_changes = []

    changes = comparison.changes
    totals = Counter(change.kind for change in changes)
    if max(len(changes), len(audio_changes)) > MAX_LISTED_CHANGES:
        warnings.append(
            ("too-many-changes", f"Only the first {MAX_LISTED_CHANGES} changes of each list are shown.")
        )
    found = bool(changes or audio_changes)
    doubts = [message for code, message in warnings if code in UNCONFIRMED]
    if doubts and not found:
        raise ToolError(
            "match-not-confirmed",
            f"No change was found, but a match cannot be confirmed. {' '.join(doubts)}",
        )
    report = envelope("problems" if found else "ok", EXIT_PROBLEMS if found else EXIT_OK)
    report.update(
        {
            "inputs": {
                "before": describe_media(media[0], first, fps),
                "after": describe_media(media[1], second, fps),
            },
            "analysis": {
                "frames_per_second": round(float(fps), 3),
                "time_resolution_seconds": round(float(1 / fps), 4),
                "threshold_percent": threshold,
                "matched_percent": round(100 * comparison.matched / max(counts), 1),
            },
            "summary": {
                **{kind: totals[kind] for kind in ("inserted", "removed", "replaced", "modified")},
                "audio": len(audio_changes),
            },
            "changes": [
                describe_change(number, change, fps)
                for number, change in enumerate(changes[:MAX_LISTED_CHANGES], 1)
            ],
            "audio": {
                "status": audio_status,
                "changes": [
                    {
                        "type": change.kind,
                        "before": describe_range(change.before, fps),
                        "after": describe_range(change.after, fps),
                        "peak_difference_db": None if change.peak is None else round(change.peak, 1),
                    }
                    for change in audio_changes[:MAX_LISTED_CHANGES]
                ],
            },
            "warnings": [{"code": code, "message": message} for code, message in warnings],
        }
    )
    return report


def print_json(payload: Dict[str, object]) -> None:
    print(json.dumps(payload, indent=2, allow_nan=False))


def print_failure(error: ToolError, as_json: bool) -> int:
    if as_json:
        payload = envelope("error", EXIT_FAILURE)
        payload["error"] = {"code": error.code, "message": error.message}
        print_json(payload)
    else:
        print(f"{TOOL}: {error.message}", file=sys.stderr)
    return EXIT_FAILURE


def show_range(label: str, item: Optional[Dict[str, object]]) -> str:
    if item is None:
        return f"{label} no track"
    if item["start"] == item["end"]:
        return f"{label} at {item['start']}"
    return f"{label} {item['start']} - {item['end']}"


def print_text_report(report: Dict[str, object]) -> None:
    analysis = report["analysis"]
    print(f"Drzecik VideoDiff {VERSION}\n")
    for label in ("before", "after"):
        media = report["inputs"][label]
        rate = f", {media['frame_rate']:g} fps" if media["frame_rate"] else ""
        sound = "with audio" if media["has_audio"] else "no audio"
        print(
            f"{label.upper() + ':':<8}{media['duration_seconds']:.3f} s, "
            f"{media['width']}x{media['height']}{rate}, {sound}"
        )
    print(
        f"Matched: {analysis['matched_percent']:g}% of the longer video, "
        f"compared at {analysis['frames_per_second']:g} frames per second"
    )

    print("\nImage")
    for change in report["changes"]:
        title = change["type"].capitalize()
        if change["scope"]:
            title += f" ({change['scope']})"
        print(f"  {change['number']}. {title}")
        print(f"     {show_range('BEFORE', change['before'])}")
        print(f"     {show_range('AFTER', change['after'])}")
        region = change["region_percent"]
        if region and change["scope"] == "local":
            print(
                f"     Area: {region['left']:g}-{region['right']:g}% of the width, "
                f"{region['top']:g}-{region['bottom']:g}% of the height"
            )
    if not report["changes"]:
        print("  No changes found.")

    audio = report["audio"]
    print("\nAudio")
    for change in audio["changes"]:
        print(f"  {change['type'].replace('-', ' ').capitalize()}")
        print(f"     {show_range('BEFORE', change['before'])}")
        print(f"     {show_range('AFTER', change['after'])}")
    if not audio["changes"]:
        compared = audio["status"] == "compared"
        print("  No changes found." if compared else "  Not compared.")

    if report["warnings"]:
        print("\nWarnings")
        for warning in report["warnings"]:
            print(f"  - {warning['message']}")

    total = sum(report["summary"].values())
    if total:
        print(f"\nResult: {total} {'change' if total == 1 else 'changes'} found.")
    else:
        print("\nResult: no changes found above the threshold.")


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------


def fps_value(text: str) -> Fraction:
    number = float(text)
    if not 1 <= number <= 60:
        raise ValueError
    return Fraction(number).limit_denominator(1001)


def threshold_value(text: str) -> float:
    number = float(text)
    if not 1 <= number <= 50:
        raise ValueError
    return number


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        # The original message can contain private argument values.
        if "arguments are required" in message:
            detail = "BEFORE and AFTER are required."
        elif "unrecognized arguments" in message:
            detail = "Unrecognized argument."
        elif message.startswith("argument --fps"):
            detail = "--fps must be a number from 1 to 60."
        elif message.startswith("argument --threshold"):
            detail = "--threshold must be a number from 1 to 50."
        else:
            detail = "Invalid option or value."
        raise ToolError("usage", f"{detail} Run with --help for usage.")


def build_parser() -> ArgumentParser:
    parser = ArgumentParser(
        prog=TOOL,
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Compare two versions of a video offline and list what changed, with times\n"
            "in both versions. Shifted but unchanged parts are not reported.\n\n"
            f"Inputs must be local {FORMAT_NAMES} files.\n"
            "FFmpeg and ffprobe must be available on PATH.\n\n"
            "Use trusted local copies. Mapped Windows network drives are refused,\n"
            "but other mounted filesystems are not detected."
        ),
        epilog=(
            "change types:\n"
            "  inserted  only in AFTER\n"
            "  removed   only in BEFORE\n"
            "  replaced  a different picture in the same place\n"
            "  modified  the same picture with a local or full-frame change\n\n"
            "exit codes:\n"
            "  0  no changes found and both videos decoded completely\n"
            "  1  changes found, possibly with warnings about incomplete decoding\n"
            "  2  usage, input or FFmpeg error, or no changes found in videos that\n"
            "     could not be decoded completely\n\n"
            f"{SIGNATURE}"
        ),
    )
    parser.add_argument("before", metavar="BEFORE", help="the earlier version")
    parser.add_argument("after", metavar="AFTER", help="the later version")
    parser.add_argument("--json", action="store_true", help="print a JSON report")
    parser.add_argument(
        "--fps",
        type=fps_value,
        metavar="N",
        help="frames compared per second, 1 to 60 (default: the native rate, at most "
        f"{MAX_AUTO_FPS})",
    )
    parser.add_argument(
        "--threshold",
        type=threshold_value,
        default=DEFAULT_THRESHOLD,
        metavar="PERCENT",
        help="smallest brightness or colour difference of an image block that counts as a "
        f"change, 1 to 50 (default: {DEFAULT_THRESHOLD:g})",
    )
    parser.add_argument("--version", action="version", version=f"{TOOL} {VERSION}")
    return parser


def use_utf8_output() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="backslashreplace")


def main(argv: Optional[Sequence[str]] = None) -> int:
    use_utf8_output()
    arguments = list(sys.argv[1:] if argv is None else argv)
    options = arguments[: arguments.index("--")] if "--" in arguments else arguments
    as_json = "--json" in options
    try:
        parsed = build_parser().parse_args(arguments)
        report = compare(parsed.before, parsed.after, parsed.fps, parsed.threshold)
    except ToolError as error:
        return print_failure(error, as_json)
    except KeyboardInterrupt:
        return print_failure(ToolError("interrupted", "The comparison was interrupted."), as_json)
    except Exception:  # A traceback would expose absolute local paths.
        return print_failure(
            ToolError("internal-error", "The comparison stopped unexpectedly."), as_json
        )
    if as_json:
        print_json(report)
    else:
        print_text_report(report)
    return int(report["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
