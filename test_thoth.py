"""Offline tests using real Git, a throwaway project and stand-in model CLIs."""

import json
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
        self.reviewer()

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

    def reviewer(self, response=""):
        # The CLI writes its final JSON separately from incidental log output.
        cli = self.root / "codex"
        cli.write_text("""#!/usr/bin/env python3
import hashlib, json, sys
from pathlib import Path
if sys.argv[1:] == ['login', 'status']:
    sys.exit(0)
assert sys.argv[1] == 'exec' and sys.argv[-1] == '-'
def option(name):
    return sys.argv[sys.argv.index(name) + 1]
assert option('--sandbox') == 'read-only'
assert '--ephemeral' in sys.argv and '--ignore-user-config' in sys.argv
assert 'project_doc_max_bytes=0' in sys.argv and 'web_search="disabled"' in sys.argv
disabled = {sys.argv[i+1] for i, arg in enumerate(sys.argv) if arg == '--disable'}
assert {'shell_tool', 'hooks', 'multi_agent', 'plugins', 'view_image'} <= disabled
assert set(Path.cwd().iterdir()) == {Path.cwd() / 'schema.json'}
request = json.loads(sys.stdin.read().splitlines()[-1])
digest = hashlib.sha256(request['diff'].encode()).hexdigest()
schema = json.loads(Path(option('--output-schema')).read_text())
assert schema['properties']['patch_sha256']['enum'] == [digest]
assert request['patch_sha256'] == digest
Path.home().joinpath('received.json').write_text(json.dumps(request))
out = Path(option('--output-last-message'))
result = dict(patch_sha256=digest, verdict='approve', findings=[])
print(json.dumps(result))
""" + response + "\nout.write_text(json.dumps(result))\n")
        cli.chmod(0o700)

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

    def test_codex_reviews_exact_saved_patch(self):
        (self.repo / "notes").write_text("private local notes")
        result = self.run_cli("--codex")
        self.assertEqual(result.returncode, 0, result.stderr)
        request = json.loads((self.root / "received.json").read_text())
        self.assertEqual(request["diff"].encode(), self.out.read_bytes())
        self.assertEqual(request["objective"], "Fix $(touch BAD) & 'quotes'")
        self.assertEqual(request["base"], self.git("rev-parse", "HEAD").decode().strip())
        self.assertNotIn("private local notes", request["diff"])
        self.assertIn("Codex approved", result.stdout)
        self.assertFalse(list(self.root.glob("thoth-*")))

    def test_codex_is_opt_in(self):
        (self.root / "codex").write_text("#!/bin/sh\ntouch \"$HOME/contacted\"\nexit 1\n")
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / "contacted").exists())

    def test_codex_refusals_do_not_deliver(self):
        for response in (
            "result.update(verdict='changes', findings=['calc.py:1 incorrect'])",
            "result.update(verdict='uncertain', findings=['need context'])",
            "result.update(verdict='unknown')",
            "result.update(findings=['contradictory approval'])",
            "result.update(patch_sha256='0' * 64)",
            "out.write_text('not JSON'); sys.exit(0)",
            "out.write_text(json.dumps(result).replace('{', '{\"verdict\":\"changes\",')); sys.exit(0)",
            "sys.exit(0)",  # status and optimistic stdout alone cannot approve
            "out.write_text(json.dumps(result)); sys.exit(1)",
            "import time; time.sleep(15)",
        ):
            with self.subTest(response=response):
                self.reviewer(response)
                result = self.run_cli("--codex", "--timeout", "1")
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("Apply ", result.stdout)
                self.assertNotIn("Codex approved", result.stdout)
                self.assertFalse(self.out.exists())
                self.assertEqual(self.git("status", "--porcelain"), b"")
                self.assertFalse(list(self.root.glob("thoth-*")))

    def test_codex_login_failure_prevents_claude_call(self):
        (self.root / "codex").write_text("#!/bin/sh\nexit 1\n")
        self.fake("Path.home().joinpath('started').touch()")
        result = self.run_cli("--codex")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("codex login status", result.stderr)
        self.assertFalse((self.root / "started").exists())

    def test_codex_local_state_error_hides_logs(self):
        self.reviewer("sys.exit('private text: Read-only file system (os error 30)')")
        result = self.run_cli("--codex")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CODEX_HOME", result.stderr)
        self.assertNotIn("private text", result.stderr)
        self.assertFalse(self.out.exists())

    def test_missing_codex_stops_before_edit(self):
        with patch("thoth.shutil.which", return_value=None):
            with self.assertRaisesRegex(thoth.TaskError, "Codex is missing"):
                thoth.propose(self.repo, "fix", lambda *_: self.fail("edited"), review=True)

    def test_binary_patch_refused_before_review(self):
        self.fake("Path('raw').write_bytes(b'\\x00\\x01')")
        result = self.run_cli("--codex")
        self.assertIn("requires a text patch", result.stderr)
        self.assertFalse((self.root / "received.json").exists())
        self.assertFalse(self.out.exists())

    def test_demo_full_handoff(self):
        self.fake("Path('calc.py').unlink()\np = Path('score.py')\n"
                  "p.write_text(p.read_text().replace('points - bonus', 'points + bonus'))")
        result = self.invoke("demo", "--claude", "--codex")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Codex approved", result.stdout)
        self.assertIn("after 13", result.stdout)

        self.reviewer("result.update(verdict='changes', findings=['score.py:2 off by one'])")
        result = self.invoke("demo", "--claude", "--codex")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("score.py:2 off by one", result.stderr)
        self.assertNotIn("PASS", result.stdout)

    def test_dry_example(self):
        result = subprocess.check_output([sys.executable, thoth.__file__, "demo"])
        self.assertIn(b"before 7", result)
        self.assertIn(b"after 13", result)


if __name__ == "__main__":
    unittest.main()
