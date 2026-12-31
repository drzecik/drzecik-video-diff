"""Make a short synthetic example and check the bundled tool. No source footage required."""
from pathlib import Path
import argparse
import json
import os
import runpy
import subprocess
import sys
import tempfile


TOOL = "drzecik-video-diff"
SKILL = Path(__file__).resolve().parents[1] / "skills" / TOOL
CLI = SKILL / "scripts" / "cli.py"
SOURCE = ["-f", "lavfi", "-i", "testsrc2=s=400x224:r=24:d=12"]
PROGRAMS = {}


def run(cmd, directory):
    env = os.environ.copy()
    env.pop("FFREPORT", None)
    env.pop("AV_LOG_FORCE_COLOR", None)
    return subprocess.run(
        cmd, cwd=directory, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180, check=False,
    )


def render(directory, name, args):
    cmd = [
        PROGRAMS["ffmpeg"], "-nostdin", "-v", "error", "-n", "-filter_threads", "1",
        "-filter_complex_threads", "1", *args, "-map_metadata", "-1",
        "-c:v", "libx264", "-threads", "1", "-preset", "veryfast",
        "-pix_fmt", "yuv420p", "-c:a", "aac", name,
    ]
    if run(cmd, directory).returncode:
        raise ValueError("Check FFmpeg support for lavfi, testsrc2, libx264 and AAC.")


def prepare(directory):
    # A two-second insertion changes the timeline. A later rectangle changes position.
    def marker(x):
        return (
            f"drawbox=x={x}:y=146:w=130:h=44:color=white:t=fill:"
            "enable='gte(t,8)*lt(t,10)'"
        )
    render(directory, "original.mp4", [*SOURCE, "-vf", marker(34)])
    render(directory, "revision.mp4", [
        *SOURCE, "-f", "lavfi", "-i", "color=c=purple:s=400x224:r=24:d=2",
        "-filter_complex",
        "[0:v]" + marker(236) + ",split[one][two];"
        "[one]trim=end=5,setpts=PTS-STARTPTS[a];"
        "[two]trim=start=5,setpts=PTS-STARTPTS[b];"
        "[a][1:v][b]concat=n=3:v=1:a=0[v]", "-map", "[v]",
    ])
    return ["original.mp4", "revision.mp4"]


def expected_findings(report):
    def spans(item, start, end):
        return (abs(item["start_seconds"] - start) < 0.15 and
                abs(item["end_seconds"] - end) < 0.15)

    changes = report["changes"]
    if [c["type"] for c in changes] != ["inserted", "modified"]:
        return False
    insert, change = changes
    return (spans(insert["before"], 5, 5) and spans(insert["after"], 5, 7) and
            change["scope"] == "local" and spans(change["before"], 8, 10) and
            spans(change["after"], 10, 12))


def demo(directory, keep):
    files = prepare(directory)
    cmd = [sys.executable, "-I", "-B", "-X", "utf8", str(CLI), *files]
    result = run([*cmd, "--json"], directory)
    if result.returncode != 1:
        raise ValueError("Expected findings. Check the FFmpeg tools and the CLI.")
    report = json.loads(result.stdout)
    if report.get("exit_code") != 1 or report.get("tool") != TOOL:
        raise ValueError("Unexpected report format.")
    if not expected_findings(report):
        raise ValueError("The reported changes do not match the sample.")
    if keep:
        with (directory / "report.json").open("xb") as f:
            f.write(result.stdout)
        print("Saved report.json and", ", ".join(files), "in", directory.name)
        print("Open skills/" + TOOL + "/assets/review.html locally and choose report.json.")
    else:
        print(json.dumps(report, indent=2, ensure_ascii=True))
        print("Run the demo with --keep to retain the sample and review it locally.")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--keep", action="store_true", help="Keep a new sample folder in the current directory.")
    args = parser.parse_args()
    try:
        # Apply the same program and path checks as the bundled command.
        tools = runpy.run_path(str(CLI))
        try:
            for name in ("ffmpeg", "ffprobe"):
                PROGRAMS[name] = tools["find_tool"](name)
            directory = tools["local_path"]("Demo directory", str(Path.cwd()))
            tools["check_chain"]("Demo directory", directory)
        except tools["ToolError"]:
            print("Use a local folder and place trusted ffmpeg and ffprobe programs on PATH.",
                  file=sys.stderr)
            return 2
        if args.keep:
            folder = Path(tempfile.mkdtemp(prefix=TOOL + "-demo-", dir=directory))
            return demo(folder, True)
        with tempfile.TemporaryDirectory(dir=directory) as folder:
            return demo(Path(folder), False)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print(
            "Demo failed. Check the local checkout, write permissions, time limit and FFmpeg "
            "support for testsrc2, libx264 and AAC. A partial demo folder may remain with --keep.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    sys.exit(main())
