"""Offline tests using real Git, a throwaway project and a stand-in Claude CLI."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import thoth


class ThothTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.repo = self.root / "sample project"
        self.repo.mkdir()
        self.out = self.root / "my changes.patch"
        self.cli = self.root / "claude"
        self.git("init", "-q")
        (self.repo / "calc.py").write_text("value = 41\n")
        (self.repo / "old.txt").write_text("obsolete\n")
        self.commit()
        self.fake("")

    def git(self, *args):
        return thoth.git(self.repo, *args)

    def commit(self):
        self.git("add", "--all")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "fixture")

    def fake(self, body):
        self.cli.write_text(
            "#!/usr/bin/env python3\nimport sys, time\nfrom pathlib import Path\n"
            "prompt = sys.stdin.read()\n"
            "Path('calc.py').write_text('value = 42\\n')\n" + body +
            "\nprint('{\"type\":\"result\",\"subtype\":\"success\",\"is_error\":false}')\n"
        )
        self.cli.chmod(0o700)

    def invoke(self, *args):
        env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"],
                   HOME=str(self.root), TMPDIR=str(self.root))
        return subprocess.run(
            [sys.executable, "-B", thoth.__file__, *args],
            cwd=self.root, capture_output=True, env=env, text=True, timeout=12,
        )

    def run_cli(self, *args):
        return self.invoke("run", "Fix $(touch BAD) & 'quotes'",
                           "--repo", self.repo, "--output", self.out, *args)

    def test_patch_round_trip(self):
        self.fake(r"""
assert "--restricted" in sys.argv and "--strict-mcp-config" in sys.argv
assert sys.argv[sys.argv.index("--tools") + 1] == "Read,Glob,Grep,Edit,Write"
assert prompt.endswith("Fix $(touch BAD) & 'quotes'")
assert not Path(".git").exists()
Path("new file.txt").write_text("created\n")
Path("old.txt").unlink()
""")
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("status", "--porcelain"), b"")
        self.assertEqual(self.out.stat().st_mode & 0o077, 0)
        self.assertFalse((self.root / "BAD").exists())
        self.git("apply", "--check", str(self.out))
        self.git("apply", str(self.out))
        self.assertEqual((self.repo / "calc.py").read_text(), "value = 42\n")
        self.assertEqual((self.repo / "new file.txt").read_text(), "created\n")
        self.assertFalse((self.repo / "old.txt").exists())

    def test_only_committed_files_are_copied(self):
        source = self.repo / "calc.py"
        source.write_text("staged\n")
        self.git("add", "calc.py")
        source.write_text("uncommitted\n")
        (self.repo / "private").write_text("local only")
        before = self.git("status", "--porcelain")

        def inspect(work, objective):
            self.assertEqual((work / "calc.py").read_text(), "value = 41\n")
            self.assertFalse((work / "private").exists())
            (work / "calc.py").write_text("value = 42\n")

        base, diff = thoth.propose(self.repo, "update", inspect)
        self.assertEqual(base, self.git("rev-parse", "HEAD").decode().strip())
        self.assertIn(b"+value = 42", diff)
        self.assertEqual(self.git("status", "--porcelain"), before)
        self.assertEqual(source.read_text(), "uncommitted\n")
        self.assertEqual(self.git("show", ":calc.py"), b"staged\n")

    def test_partial_changes_never_escape_a_failed_run(self):
        for body in (
            "sys.exit(2)",
            "print('{\"type\":\"result\",\"subtype\":\"success\",\"is_error\":false,"
            "\"permission_denials\":[{}]}'); sys.exit(0)",
            "print('oops'); sys.exit(0)",
            "print('{\"type\":\"result\",\"subtype\":\"success\",\"is_error\":true}'); sys.exit(0)",
            "print('{\"type\":\"result\",\"subtype\":\"error_max_turns\",\"is_error\":false}'); sys.exit(0)",
            "Path('link').symlink_to('calc.py')",
            "time.sleep(15)",
        ):
            with self.subTest(body=body):
                self.fake(body)
                result = self.run_cli("--timeout", "1")
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.out.exists())
                self.assertIn("Thoth stopped", result.stderr)
                self.assertEqual(self.git("status", "--porcelain"), b"")
                self.assertFalse(list(self.root.glob("thoth-*")))

    def test_no_changes(self):
        with self.assertRaisesRegex(thoth.TaskError, "No changes"):
            thoth.propose(self.repo, "noop", lambda work, goal: None)

    def test_symlink_in_source_stops_before_worker(self):
        (self.repo / "link").symlink_to("../private")
        self.commit()
        with self.assertRaisesRegex(thoth.TaskError, "symlink"):
            thoth.propose(self.repo, "noop", lambda *_: self.fail("worker ran"))

    def test_no_overwrite(self):
        self.out.write_text("keep")
        self.assertNotEqual(self.run_cli().returncode, 0)
        with self.assertRaises(FileExistsError):
            thoth.save_patch(b"new", self.out)
        self.assertEqual(self.out.read_text(), "keep")

    def test_missing_cli(self):
        with patch("thoth.shutil.which", return_value=None):
            with self.assertRaisesRegex(thoth.TaskError, "missing"):
                thoth.edit_with_claude(self.repo, "fix", 5)

    def test_demo_through_cli(self):
        self.fake("""
Path('calc.py').unlink()
p = Path('score.py')
p.write_text(p.read_text().replace('points - bonus', 'points + bonus'))
""")
        result = self.invoke("demo", "--claude")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("after 13", result.stdout)

    def test_demo_rejects_unexpected_code_before_running_it(self):
        self.fake("""
Path('calc.py').unlink()
Path('score.py').write_text("raise RuntimeError('should never run')")
""")
        result = self.invoke("demo", "--claude")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("did not match", result.stderr)
        self.assertNotIn("should never run", result.stderr)

    def test_dry_example(self):
        result = subprocess.check_output([sys.executable, thoth.__file__, "demo"])
        self.assertIn(b"before 7", result)
        self.assertIn(b"after 13", result)


if __name__ == "__main__":
    unittest.main()
