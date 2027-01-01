# <img src="docs/icon.svg" width="38" alt=""> VideoDiff

**A two-second insert shifted the timeline. Which shots actually changed?** Compare two video edits on aligned timelines. Jump straight to the changed shot in both exports.

[Try the example](#compare-two-generated-clips) · [Quick install](#quick-install) · [Still image](docs/still.png)

![The same shot reads OPEN TODAY at 00:09 and CLOSED NOW at 00:11. The viewer first shows the insert, then the changed image.](docs/demo.gif)

**Try it in a browser.** After extracting the source archive, open [review.html](skills/drzecik-video-diff/assets/review.html) locally and select **Changed image**. The illustrated sample above runs without Python or FFmpeg. It shows a caption edit. The comparison detects the changed area without reading the words.

## Compare two generated clips

Use Python 3.9 or later and trusted local copies of `ffmpeg` and `ffprobe` on PATH. The tool has no Python package dependencies. The optional demo uses FFmpeg with lavfi, libx264 and AAC. On Windows replace `python3` with `py -3` in the commands below.

```sh
python3 -I -B examples/demo.py --keep
```

This second demo generates test footage with a white rectangle in a different position in each cut. It creates a new folder with `original.mp4`, `revision.mp4` and `report.json`. In the local viewer, click **Open report**, choose that JSON file, then attach the two videos in order.

| What to inspect | Original | Revision |
| --- | --- | --- |
| New purple section | Cut at 00:05 | 00:05–00:07 |
| White rectangle moves | 00:08–00:10 | 00:10–00:12 |

Select the second change. At the middle of the interval, the two clocks should read **00:09 and 00:11**. That is the same moment in the underlying footage. A direct comparison at equal timestamps would show different scenes.

Click **Compare endings**. Both players jump into the final two seconds, at **00:11 and 00:13**. Use this to check that the pictures line up after the edit. The shortcut appears when the sections after the last reported picture change are long enough and have nearly equal durations. Warnings other than missing sound on both sides hide it. Select a change to return.

## Review your own exports

```sh
python3 -I -B skills/drzecik-video-diff/scripts/cli.py "first cut.mp4" "second cut.mp4"
python3 -I -B skills/drzecik-video-diff/scripts/cli.py "first cut.mp4" "second cut.mp4" --json > comparison.json
```

Choose a fresh report filename. Shell redirection can replace an existing file. Exit 0 means no change was detected at the chosen sensitivity. Exit 1 means differences were found. Exit 2 means the comparison failed or a match could not be confirmed. Read `warnings` and `audio.status` even on exit 0.

If decoding fails partway through, changes found before the failure can still appear with warnings. Treat these reports as partial. When no change was found but decoding was incomplete, expect an error such as `match-not-confirmed` or `decode-failed`. Check the original files before trying again.

The viewer accepts JSON reports up to 8 MiB with at most 5,000 intervals. You can attach `.mp4`, `.mov`, `.m4v`, `.webm` and `.mkv` files if your browser supports their codecs. For AVI, MPEG-TS or other playback problems, use the report times in your editor.

Use **Start**, **Middle** and **End** to seek both players. Playback controls on each player are independent. The highlighted area is an estimate based on sampled blocks.

## How to read the report

- `inserted` and `removed` identify material present on only one side. The other side marks the cut point.
- `modified` and `replaced` indicate a picture change in aligned footage. A local change can be a new caption. The tool does not read the text.
- `audio.changes` lists added or removed tracks and sustained level changes in aligned regions. The comparison uses four frequency bands on the first audio stream. It may miss subtle mix changes or equally loud substitutions.
- `analysis.frames_per_second` gives the effective sampling rate. `position_uncertainty_seconds` can be positive where similar frames make a precise cut ambiguous. Use the source editor for frame-accurate decisions.
- `analysis.matched_percent` is the share of the longer sampled timeline that aligned without a detected picture change. In the demo, ten unchanged seconds out of fourteen give 71.4%. Use this as a measure of coverage.

**How close are the time ranges?** In one two-minute synthetic test at 24 fps, a one-second picture change at 01:46 was reported at 01:46–01:47. A muted section at 01:51–01:53 was reported at about 01:51.13–01:52.92. Audio boundaries are approximate. Listen on both sides of each reported change.

## Tuning and limits

The default samples at up to 30 fps. Use `--fps 60` for a short high-frame-rate clip or `--fps 4` for a first look at a long export. The analysis is limited to 36,000 samples per input and may reduce the requested rate. Brief changes between samples can be missed. Files over 12 hours are unsupported.

`--threshold` sets the image block difference threshold in percent, from 1 to 50. The default is 4. Lower values pick up smaller changes and more compression noise. The alignment uses small thumbnails, repeated visual anchors and bounded offset changes. Large reframes, long still scenes, repeated sequences and radical recuts can make the alignment ambiguous.

Use trusted, self-contained local MP4, MOV, MKV, WebM, AVI or MPEG-TS files. Only the first video and audio streams are analyzed. Keep source files stable during the scan. Use a current FFmpeg build. Inspect weak alignment, decode warnings and truncated result lists before making a decision.

## Quick install

From a fresh, trusted project, install the skill for Codex and Claude Code with Node.js 22.20+ and npm. Running the tool requires Python 3.9+. Video analysis also needs FFmpeg and ffprobe on PATH.

```sh
npx skills@1.13.1 add drzecik/drzecik-video-diff -p --copy -a codex claude-code -s drzecik-video-diff
```

For one agent, keep only its name after `-a`. Review the prompts. This downloads the current GitHub version and makes separate project copies. Back up any existing edits first. The installer may send anonymous installation telemetry to skills.sh. Append `--no-telemetry` to opt out. For a fixed release or a setup without Node.js, use the [source ZIP](https://github.com/drzecik/drzecik-video-diff/releases/download/v1.0.0/drzecik-video-diff-source.zip) and the Python installer below.

Open a new session and start with `$drzecik-video-diff` in Codex or `/drzecik-video-diff` in Claude Code. Try this request after the skill name.

> Open the bundled review.html example. Which times should I compare after the two-second insert? Use the sample only.

[Try the illustrated example without installing anything](https://drzecik.github.io/drzecik/#video-diff)

## Use with Codex or Claude Code

You can run the Python file directly without installing a skill. To enable it in an existing project, review the files first. From this repository, preview the copy and then apply it.

```sh
python3 -I -B setup_skill.py --project "../my project" --codex --claude
python3 -I -B setup_skill.py --project "../my project" --codex --claude --apply
```

On Windows use `py -3` instead of `python3`. Omit either agent flag to install just one copy. Use an existing local directory on a filesystem with hard links, such as APFS or NTFS. Keep the checkout and project outside network drives and synced folders, including OneDrive. Even a downloaded folder can be a reparse point. The installer refuses to replace a different copy and leaves global configuration alone.

| Agent | Project path | Invoke in a new session |
| --- | --- | --- |
| [Codex](https://developers.openai.com/codex/skills/) | `.agents/skills/drzecik-video-diff/` | `$drzecik-video-diff` |
| [Claude Code](https://code.claude.com/docs/en/skills) | `.claude/skills/drzecik-video-diff/` | `/drzecik-video-diff` |

Try this request after enabling the skill.

> Compare these two exports and give me the time ranges to inspect.

To remove the skill, review the applicable directory above and remove only that copy. For updates, compare your local copy with the new files, preserve any edits and rerun the installer on a clean destination.

## Development

Run `python3 -I -B -X utf8 -m unittest discover -s tests -v` from the repository root. Tests use synthetic inputs. The workflow targets macOS and Windows. Check each run for failures and platform-specific skips. Read the [privacy notes](SECURITY.md) before sharing reports or using an agent connected to a hosted model.

For a bug report, include the tool version, operating system, Python version and the smallest synthetic example that reproduces the issue. Keep real projects, personal paths, conversation history and credentials private.

---

### Created by Drzecik

Independent creator building open-source tools for AI and automation.

🌐 [drzecik.pl](https://drzecik.pl) · [sedno.info](https://sedno.info) · [kontakt@sedno.info](mailto:kontakt@sedno.info)  
▶️ [YouTube Drzecik](https://www.youtube.com/@drzecik) · [YouTube Dziwnym Trafem](https://www.youtube.com/@DziwnymTrafem) · [TikTok Drzecik](https://www.tiktok.com/@drzecik) · [Instagram Drzecik](https://www.instagram.com/drzecik/)
