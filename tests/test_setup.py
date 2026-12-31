"""Integration tests use only disposable project directories."""
from pathlib import Path
import subprocess
import importlib.util
from types import SimpleNamespace
from unittest.mock import patch
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
NAME = "drzecik-video-diff"


class SetupTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "Projekt próbny"
        self.root.mkdir()
        self.codex = self.root / ".agents" / "skills" / NAME
        self.claude = self.root / ".claude" / "skills" / NAME

    def execute(self, *args, status=0):
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(REPO / "setup_skill.py"),
             "--project", str(self.root), *args],
            cwd=self.root, capture_output=True, timeout=30
        )
        self.assertEqual(proc.returncode, status, proc.stderr)
        self.assertNotIn(b"Traceback", proc.stderr)
        return proc.stdout

    def test_preview_write_and_repeat(self):
        args = ("--codex", "--claude")
        self.assertIn(b"Preview", self.execute(*args))
        self.assertFalse(any(self.root.iterdir()))
        self.execute(*args, "--apply")
        for folder in (self.codex, self.claude):
            for filename in ("SKILL.md", "scripts/cli.py", "agents/openai.yaml", "LICENSE"):
                self.assertEqual((folder / filename).read_bytes(),
                                 (REPO / "skills" / NAME / filename).read_bytes())
            if NAME.startswith("drzecik-video-"):
                self.assertEqual((folder / "assets/review.html").read_bytes(),
                                 (REPO / "skills" / NAME / "assets/review.html").read_bytes())
            if NAME == "drzecik-skill-benchmark":
                self.assertEqual((folder / "assets/record.html").read_bytes(),
                                 (REPO / "skills" / NAME / "assets/record.html").read_bytes())
            cmd = [sys.executable, "-I", "-B", "-X", "utf8", str(folder / "scripts/cli.py"), "--help"]
            proc = subprocess.run(cmd, cwd=self.root, capture_output=True, timeout=20)
            self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.execute(*args, "--apply").count(b"identical"), 2)

    def test_single_agent(self):
        self.execute("--claude", "--apply")
        self.assertFalse(self.codex.exists())
        self.assertTrue(self.claude.is_dir())

    def test_sibling_project_as_in_readme(self):
        source = self.root.parent / "checkout"
        source.mkdir()
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(REPO / "setup_skill.py"), "--project",
             "../" + self.root.name, "--codex", "--apply"],
            cwd=source, capture_output=True, timeout=30
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((self.codex / "SKILL.md").is_file())
        self.assertFalse(any(source.iterdir()))

    def test_no_path_echo_on_parse_error(self):
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(REPO / "setup_skill.py"), "--project",
             str(self.root), "--codex", "PRIVATE_MARKER"],
            cwd=self.root, capture_output=True, timeout=30
        )
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn(b"PRIVATE_MARKER", proc.stdout + proc.stderr)

    def test_reject_unexpected_directory_and_hardlink(self):
        self.execute("--claude", "--apply")
        extra = self.claude / "extra"
        extra.mkdir()
        self.execute("--codex", "--claude", "--apply", status=2)
        self.assertFalse(self.codex.exists())
        extra.rmdir()
        import os
        os.link(self.claude / "SKILL.md", self.root / "other.md")
        self.execute("--codex", "--claude", "--apply", status=2)
        self.assertFalse(self.codex.exists())

    def test_ancestor_link(self):
        alias = self.root.parent / "link"
        try:
            alias.symlink_to(self.root.parent, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("Symlink creation unavailable")
        self.root = alias / self.root.name
        self.execute("--codex", "--apply", status=2)
        self.assertFalse(self.codex.exists())

    def test_reject_network_and_home_without_copy(self):
        spec = importlib.util.spec_from_file_location("setup_skill", REPO / "setup_skill.py")
        setup = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(setup)
        for bad in ("", " ", "//invalid.test/share", r"\\invalid.test\share", str(Path.home())):
            with self.subTest(root=bad), self.assertRaises(setup.Conflict):
                setup.project_root(bad)

    def test_no_overwrite_or_partial_update(self):
        self.claude.mkdir(parents=True)
        existing = self.claude / "SKILL.md"
        existing.write_bytes(b"customized")
        self.execute("--codex", "--claude", "--apply", status=2)
        self.assertFalse(self.codex.exists())
        self.assertEqual(existing.read_bytes(), b"customized")

    def test_offline_attributes_without_opening_a_file(self):
        spec = importlib.util.spec_from_file_location("setup_skill", REPO / "setup_skill.py")
        setup = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(setup)
        for info in (SimpleNamespace(st_mode=0o100644, st_flags=0x40000000),
                     SimpleNamespace(st_mode=0o100644, st_file_attributes=0x1000),
                     SimpleNamespace(st_mode=0o100644, st_file_attributes=0x400000)):
            with self.subTest(info=info), patch.object(Path, "lstat", return_value=info):
                with self.assertRaises(setup.Conflict):
                    setup.check_path(self.root, self.root / "example.txt")

    def test_windows_drive_policy_without_any_drive_access(self):
        spec = importlib.util.spec_from_file_location("setup_skill", REPO / "setup_skill.py")
        setup = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(setup)
        for code in (2, 3, 6):
            setup.check_windows_drive("X:\\", lambda root: code)
        for code in (0, 1, 4, 5, 7):
            with self.subTest(code=code), self.assertRaises(setup.Conflict):
                setup.check_windows_drive("Z:\\", lambda root: code)
        for value in ("", "C:", "\\\\test.invalid\\share\\", "/"):
            with self.subTest(value=value), self.assertRaises(setup.Conflict):
                setup.check_windows_drive(value, lambda root: self.fail("Unexpected drive access"))

    def test_parent_link(self):
        elsewhere = self.root.parent / "other"
        elsewhere.mkdir()
        try:
            (self.root / ".agents").symlink_to(elsewhere, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("Symlink creation unavailable")
        self.execute("--codex", "--apply", status=2)
        self.assertFalse(any(elsewhere.iterdir()))

    def test_abbreviated_apply_is_rejected(self):
        self.execute("--codex", "--a", status=2)
        self.assertFalse(any(self.root.iterdir()))

    def test_rollback_after_second_target_fails(self):
        spec = importlib.util.spec_from_file_location("setup_skill", REPO / "setup_skill.py")
        setup = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(setup)
        original = setup.os.link

        def fail_second(source, target):
            if self.claude in target.parents:
                raise PermissionError("test control")
            return original(source, target)

        with patch.object(setup.os, "link", side_effect=fail_second), self.assertRaises(PermissionError):
            setup.install([self.codex, self.claude], self.root, setup.read_payload())
        self.assertFalse(self.claude.exists())
        self.assertFalse(self.codex.exists())
        self.assertFalse(any(self.root.iterdir()))

    @unittest.skipUnless(sys.platform == "win32", "Windows junctions only")
    def test_windows_junction(self):
        other = self.root.parent / "other"
        other.mkdir()
        target = self.root / ".agents"
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", ".agents", r"..\other"],
                       cwd=self.root, check=True, capture_output=True, timeout=10)
        try:
            self.execute("--codex", "--apply", status=2)
            self.assertFalse(any(other.iterdir()))
        finally:
            target.rmdir()

    def test_no_implicit_targets(self):
        self.execute("--apply", status=2)
        self.assertFalse(any(self.root.iterdir()))


if __name__ == "__main__":
    unittest.main()
