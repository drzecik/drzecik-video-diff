---
name: drzecik-video-diff
description: Compare two local video exports, align insertions or cuts, locate visual changes on each timeline and check audio level changes. Use to review a revision against an earlier version.
metadata:
  author: Drzecik
  homepage: https://drzecik.pl
  version: "1.0.0"
---

# VideoDiff

Use the two local files the user identified, in original then revision order. If order is unclear, clarify it. Do not fetch media, open shared drives, install tools or change either file.

Locate `scripts/cli.py` beside this SKILL.md. Run from a trusted directory. Pass paths as individual quoted arguments. On Windows use `py -3` if available. Both `ffmpeg` and `ffprobe` must be on PATH.

```text
python3 -I -B "<skill-dir>/scripts/cli.py" "<original>" "<revision>" --json
```

- Exit 0 means no difference was detected at the effective sampling rate. Exit 1 means changes were found. Exit 2 is a failed comparison. Inspect warnings, the effective frame rate and audio status before drawing conclusions.
- List meaningful changes with both time ranges. For inserts and removals, distinguish a cut point from a time span. Keep uncertainty visible. Use the estimated region for local changes. Do not infer words, intent or approval from a pixel change.
- When asked about the ending, compare the spans from the last reported picture change to each input's end. Note whether their durations agree, mention any warning or truncation, and avoid claiming frame identity. The viewer can offer **Compare endings** for a visual check.
- Interpret `matched_percent` as unchanged matched samples divided by the longer sample count. Do not present it as a probability that the comparison is correct.
- Separate missing tracks from changed levels. Audio boundaries are approximate. Do not claim identical speech or music. Repeated scenes and dropped samples can hide differences.
- Treat incomplete decoding as a partial check even when changes were found. Report `match-not-confirmed` or `decode-failed` as an inconclusive comparison.
- If the user wants a visual review, offer the bundled `assets/review.html` and a fresh local JSON report. Save only with permission and never overwrite an existing report. Keep paths, footage and reports private.
- A clean result never authorizes replacing, approving or publishing the revision.
