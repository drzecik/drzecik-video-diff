"""Copy this local skill to a selected project. No network or global edits."""
from __future__ import annotations

import argparse
import os
import tempfile
from pathlib import Path
import stat
import sys

NAME = "drzecik-video-diff"
SOURCE = Path(__file__).resolve().parent / "skills" / NAME
FILES = ("SKILL.md", "scripts/cli.py", "agents/openai.yaml", "LICENSE")
if NAME.startswith("drzecik-video-"):
    FILES += ("assets/review.html",)
if NAME == "drzecik-skill-benchmark":
    FILES += ("assets/record.html",)
AGENTS = {"codex": ".agents", "claude": ".claude"}


class Conflict(Exception):
    """The destination cannot be updated without touching unrelated data."""


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, "Invalid options. Use --help for the supported arguments.\n")


def check_windows_drive(anchor: str, get_type=None) -> None:
    """Reject mapped drives, devices and unknown volumes before directory I/O."""
    if len(anchor) != 3 or anchor[1:] != ":\\" or not (
            anchor[0].isascii() and anchor[0].isalpha()):
        raise Conflict("Select a local drive.")
    if get_type is None:
        import ctypes

        get_type = ctypes.WinDLL("kernel32", use_last_error=True).GetDriveTypeW
        get_type.argtypes = [ctypes.c_wchar_p]
        get_type.restype = ctypes.c_uint
    # DRIVE_REMOVABLE, DRIVE_FIXED, DRIVE_RAMDISK.
    if get_type(anchor) not in (2, 3, 6):
        raise Conflict("Select a local, writable drive.")


def project_root(value: str) -> Path:
    """Check all ancestors before reading or writing a local directory."""
    if value.replace("\\", "/").startswith("//") or not value.strip() or "\0" in value:
        raise Conflict("Select a local project directory.")
    candidate = Path(value).expanduser()
    if candidate.drive and not candidate.is_absolute():
        raise Conflict("Use an absolute drive path.")
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    if candidate.drive.startswith("\\\\"):
        raise Conflict("Network and device roots are unsupported.")
    if os.name == "nt":
        check_windows_drive(candidate.anchor)
    current = Path(candidate.anchor)
    for part in candidate.parts[1:]:
        if part == "..":
            current = current.parent
            continue
        if os.name == "nt" and (":" in part or part != part.rstrip(" .") or
                (os.path.isreserved(part) if hasattr(os.path, "isreserved") else Path(part).is_reserved())):
            raise Conflict("Select an unambiguous directory name.")
        child = current / part
        # macOS maps these system-owned aliases to the corresponding private paths.
        if sys.platform == "darwin" and child in (Path("/tmp"), Path("/var")):
            if child.resolve(strict=True) == Path("/private") / child.name:
                child = Path("/private") / child.name
        check_path(child.parent, child)
        if not child.is_dir():
            raise Conflict("Select an existing project directory.")
        current = child
    home = Path.home()
    # A roaming profile can point to a network share. Do not query that volume.
    home_match = current == home if os.name == "nt" and current.drive.lower() != home.drive.lower() else current.samefile(home)
    if home_match or current.samefile(Path(current.anchor)):
        raise Conflict("Select a project below the home or drive root.")
    return current


def check_path(root: Path, path: Path) -> None:
    current = root
    for part in path.relative_to(root).parts:
        current /= part
        try:
            item = current.lstat()
        except FileNotFoundError:
            return
        # Reparse points, offline files and placeholders requiring recall.
        if (stat.S_ISLNK(item.st_mode)
                or getattr(item, "st_file_attributes", 0) & 0x441400
                or getattr(item, "st_flags", 0) & 0x40000000):
            raise Conflict("Refusing a link, junction or offline placeholder.")
        if getattr(item, "st_nlink", 1) > 1 and stat.S_ISREG(item.st_mode):
            raise Conflict("Refusing to read a hard-linked file.")


def read_payload() -> dict[str, bytes]:
    payload = {}
    for relative in FILES:
        path = SOURCE / relative
        check_path(Path(__file__).resolve().parent, path)
        if not path.is_file() or path.stat().st_size > 512 * 1024:
            raise Conflict("Incomplete or unexpected source package.")
        payload[relative] = path.read_bytes()
    return payload


def plan(root: Path, choices: list[str], payload: dict[str, bytes]) -> list[Path]:
    pending = []
    for agent in choices:
        target = root / AGENTS[agent] / "skills" / NAME
        check_path(root, target)
        if target.exists():
            for name, data in payload.items():
                dest = target / name
                check_path(root, dest)
                if (not dest.is_file() or dest.stat().st_size != len(data)
                        or dest.read_bytes() != data):
                    raise Conflict(f"{agent}: an existing skill differs. Review it manually.")
            children = {target / name for name in payload}
            parents = {child.parent for child in children}
            for directory in parents:
                expected = {p.name for p in children | parents if p.parent == directory}
                if {p.name for p in directory.iterdir()} != expected:
                    raise Conflict(f"{agent}: unexpected files in the existing skill.")
            print(f"{agent}: identical copy found.")
        else:
            pending.append(target)
    return pending


def install(targets: list[Path], root: Path, payload: dict[str, bytes]) -> None:
    created = []
    directories = []
    try:
        for target in targets:
            check_path(root, target)
            for folder in (target.parent.parent, target.parent, target):
                check_path(root, folder)
                if folder != target and folder.is_dir():
                    continue
                folder.mkdir()
                directories.append((folder, folder.lstat()))
            # Finish each file before publishing its name. SKILL.md always comes last.
            for name in sorted(payload, key=lambda x: x == "SKILL.md"):
                path = target / name
                check_path(root, path)
                if path.parent != target and not any(p == path.parent for p, _ in directories):
                    path.parent.mkdir()
                    directories.append((path.parent, path.parent.lstat()))
                tmp = None
                try:
                    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
                        tmp = Path(f.name)
                        f.write(payload[name])
                    identity = tmp.stat()
                    # A hard link is atomic and refuses to replace an existing path.
                    os.link(tmp, path)
                    created.append((path, identity))
                finally:
                    if tmp is not None:
                        tmp.unlink(missing_ok=True)
    except (OSError, Conflict, KeyboardInterrupt):
        for path, identity in reversed(created):
            try:
                check_path(root, path)
                if os.path.samestat(identity, path.lstat()):
                    path.unlink()
            except (OSError, Conflict):
                pass
        for directory, identity in reversed(directories):
            try:
                check_path(root, directory)
                if os.path.samestat(identity, directory.lstat()):
                    directory.rmdir()
            except (OSError, Conflict):
                pass
        raise
    for target in targets:
        print(f"Copied {target.relative_to(root).as_posix()}")


def main() -> int:
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--project", required=True, help="Existing project directory")
    for agent in AGENTS:
        parser.add_argument("--" + agent, action="store_true", help=f"Include {agent}")
    parser.add_argument("--apply", action="store_true", help="Write new files (default: preview)")
    args = parser.parse_args()
    choices = [agent for agent in AGENTS if getattr(args, agent)]
    if not choices:
        parser.error("Choose --codex, --claude, or both.")
    try:
        root = project_root(args.project)
        payload = read_payload()
        targets = plan(root, choices, payload)
        if args.apply:
            install(targets, root, payload)
        else:
            for dest in targets:
                print(f"Would copy {dest.relative_to(root).as_posix()}")
            print("Preview only. Add --apply to copy.")
        return 0
    except (OSError, ValueError, RuntimeError, Conflict) as exc:
        print(str(exc) if isinstance(exc, Conflict) else
              "Could not read or write the selected files. Check paths, permissions and hard link support.",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
