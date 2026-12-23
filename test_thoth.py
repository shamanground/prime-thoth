"""Offline tests using real Git, a throwaway project and stand-in model CLIs."""

import json
import os
from pathlib import Path
import shlex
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
        self.assertIn("PASS · Claude Code · before 7 · after 13 · Codex approved",
                      result.stdout.splitlines()[-1])

        self.reviewer("result.update(verdict='changes', findings=['score.py:2 off by one'])")
        result = self.invoke("demo", "--claude", "--codex")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("score.py:2 off by one", result.stderr)
        self.assertNotIn("PASS", result.stdout)

    def test_demo_rehearses_one_real_test_failure(self):
        self.fake(r"""
assert "Expected 13, got 14" in prompt
Path("calc.py").unlink()
p = Path("score.py")
p.write_text(p.read_text().replace("points + bonus + 1", "points + bonus"))
""")
        result = self.invoke("demo", "--claude", "--retry", "--codex")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Expected 13, got 14", result.stdout)
        self.assertEqual(result.stdout.splitlines()[-1],
                         "PASS · Claude Code · before 7 · after 13 · 1 correction · Codex approved")
        reviewed = json.loads((self.root / "received.json").read_text())
        self.assertNotIn("bonus + 1", reviewed["diff"])
        self.assertNotIn("got 14", reviewed["objective"])

    def test_failure_corrected_then_reviewed(self):
        (self.repo / ".gitignore").write_text("ignored\n")
        (self.repo / "test_calc.py").write_text(
            "import unittest, calc\n"
            "class TestCalc(unittest.TestCase):\n"
            "    def test_total(self): self.assertEqual(calc.value, 43, 'expected 43')\n")
        self.commit()
        self.fake(r"""
if 'expected 43' in prompt:
    assert not Path('__pycache__').exists() and not Path('ignored').exists()
    assert Path('from_first_edit').read_text() == 'kept'
    Path('calc.py').write_text('value = 43\n')
else:
    Path("ignored").write_text("never part of patch")
    Path("from_first_edit").write_text("kept")
""")
        self.reviewer("assert '+value = 43' in request['diff'] and 'expected 43' not in request['objective']")
        result = self.run_cli("--test", "python3 -m unittest -q", "--retry", "--codex")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("Running test command"), 2)
        self.assertEqual(result.stdout.count("Codex reviewing"), 1)
        self.assertNotIn(b"__pycache__", self.out.read_bytes())
        self.assertNotIn(b"ignored", self.out.read_bytes())
        self.assertEqual(self.git("status", "--porcelain"), b"")
        self.git("apply", "--check", str(self.out))

    def test_review_changes_require_new_tests_and_review(self):
        self.fake(r"""
if 'calc.py:1 use 43' in prompt:
    Path('calc.py').write_text('value = 43\n')
""")
        self.reviewer("""
if '+value = 42' in request['diff']:
    result.update(verdict='changes', findings=['calc.py:1 use 43'])
""")
        command = shlex.join([sys.executable, "-c",
                              "from calc import value; assert value in (42, 43)"])
        result = self.run_cli("--test", command, "--codex", "--retry")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("Running test command"), 2)
        self.assertEqual(result.stdout.count("Codex reviewing"), 2)
        request = json.loads((self.root / "received.json").read_text())
        self.assertEqual(request["diff"].encode(), self.out.read_bytes())
        self.assertIn("+value = 43", request["diff"])
        self.assertNotIn("calc.py:1 use 43", request["objective"])

    def test_check_runs_on_clean_copy_and_leaves_patch_intact(self):
        cmd = shlex.join([sys.executable, "-c", """
import os
from pathlib import Path
assert 'THOTH_PRIVATE' not in os.environ and not Path('.git').exists()
assert not Path('ignored').exists() and not Path('untracked').exists()
assert Path('calc.py').read_text().strip() == 'value = 42'
Path('calc.py').write_text('unexpected')
Path('artifact').touch()
"""])
        (self.repo / ".gitignore").write_text("ignored\n")
        self.commit()
        (self.repo / "untracked").touch()
        self.fake("Path('ignored').touch()")
        with patch.dict(os.environ, THOTH_PRIVATE="secret"):
            result = self.run_cli("--test", cmd, "--codex")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"+value = 42", self.out.read_bytes())
        self.assertNotIn(b"artifact", self.out.read_bytes())
        self.assertNotIn(b"unexpected", self.out.read_bytes())
        self.assertEqual((self.repo / "calc.py").read_text(), "value = 41\n")

    def test_no_retry_by_default_and_one_maximum(self):
        self.fake(r"""
if 'still failing' in prompt:
    Path('calc.py').write_text('value = 99\n')
""")
        command = shlex.join([sys.executable, "-c", "raise SystemExit('still failing')"])
        for flags, calls in [((), 1), (("--retry",), 2)]:
            result = self.run_cli("--test", command, "--codex", *flags)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout.count("Running test command"), calls)
            self.assertNotIn("Codex reviewing", result.stdout)
            self.assertFalse(self.out.exists())
            self.assertFalse(list(self.root.glob("thoth-*")))

    def test_retry_stops_on_unchanged_patch_or_uncertain_review(self):
        for verdict, corrections in [("changes", 1), ("uncertain", 0)]:
            self.reviewer(f"result.update(verdict={verdict!r}, findings=['need more'])")
            result = self.run_cli("--codex", "--retry")
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout.count("Correction 1/1"), corrections)
            self.assertEqual(result.stdout.count("Codex reviewing"), 1)
            self.assertFalse(self.out.exists())

    def test_missing_test_program_stops_before_either_provider(self):
        self.fake("Path.home().joinpath('started').touch()")
        (self.root / "codex").write_text('#!/bin/sh\ntouch "$HOME/started"\nexit 1\n')
        bad = self.root / "not executable"
        bad.touch()
        (self.repo / "local").touch(mode=0o700)
        for command in ("missing-thoth-binary", shlex.quote(str(bad)), "./local", "./old.txt"):
            result = self.run_cli("--test", command, "--codex")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Test executable", result.stderr)
            self.assertFalse((self.root / "started").exists())
            self.assertFalse(self.out.exists())

    def test_committed_relative_test_executable(self):
        script = self.repo / "check me"
        script.write_text("#!/bin/sh\ngrep -q 42 calc.py\n")
        script.chmod(0o755)
        self.commit()
        script.unlink()
        result = self.run_cli("--test", "'./check me'")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_bad_commands_and_timeouts_stop_without_retry(self):
        for command in (" ", "'", "missing-thoth-executable",
                        shlex.join([sys.executable, "-c", "import time; time.sleep(5)"])):
            result = self.run_cli("--test", command, "--retry", "--timeout", "1")
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("Correction 1/1", result.stdout)
            self.assertFalse(self.out.exists())
            self.assertFalse(list(self.root.glob("thoth-*")))
        self.assertNotEqual(self.run_cli("--retry").returncode, 0)

    def graph(self, tasks, *args):
        plan = self.root / "plan.json"
        plan.write_text(json.dumps({"tasks": tasks}))
        return self.invoke("graph", plan, "--repo", self.repo, "-o", self.out, *args)

    def test_preview_and_invalid_graphs_never_start_models(self):
        a = dict(id="a", objective="first")
        b = dict(id="b", objective="second", depends_on=["a"])
        self.fake("Path.home().joinpath('started').touch()")
        result = self.graph([b, a])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(result.stdout.index("a [ready]"), result.stdout.index("b [a]"))
        self.assertIn("Preview only", result.stdout)
        for tasks in ([], [a, a], [b], [dict(a, depends_on=["b"]), b],
                      [a, dict(b, depends_on="a")], [a, dict(b, objective="")],
                      [dict(a, test="no task-supplied commands")], [dict(a, id="../bad")]):
            result = self.graph(tasks, "--execute")
            self.assertNotEqual(result.returncode, 0, tasks)
            self.assertNotIn("Traceback", result.stderr)
        self.assertFalse((self.root / "started").exists())
        self.assertFalse(self.out.exists())

    def test_graph_fan_in_with_cumulative_tests_and_review(self):
        self.fake(r"""
goal = prompt.split('\n\n')[1].splitlines()[0]
if goal == "join":
    assert Path("left").exists() and Path("right").exists()
Path(goal).touch()
""")
        tasks = [dict(id="c", objective="join", depends_on=["a", "b"]),
                 dict(id="b", objective="right"), dict(id="a", objective="left")]
        result = self.graph(tasks, "--execute", "--codex", "--test", "python3 -c 'import calc'")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("Running test command"), 3)
        self.assertEqual(result.stdout.count("Codex reviewing"), 3)
        request = json.loads((self.root / "received.json").read_text())
        self.assertEqual(request["diff"].encode(), self.out.read_bytes())
        self.assertEqual(self.git("status", "--porcelain"), b"")
        self.git("apply", str(self.out))
        for filename in ("left", "right", "join"):
            self.assertIn(filename, request["objective"])
            self.assertTrue((self.repo / filename).exists())

    def test_failed_graph_never_publishes_partial_work(self):
        tasks = [dict(id="a", objective="start"), dict(id="b", objective="continue", depends_on=["a"]),
                 dict(id="c", objective="end", depends_on=["b"])]
        self.fake("Path('second').touch() if 'continue' in prompt else None")
        self.reviewer("if 'second' in request['diff']: result.update(verdict='uncertain')")
        result = self.graph(tasks, "--execute", "--codex", "--retry")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Task b failed", result.stderr)
        self.assertNotIn("Running c", result.stdout)
        self.assertFalse(self.out.exists())
        self.assertEqual(self.git("status", "--porcelain"), b"")
        self.assertFalse(list(self.root.glob("thoth-*")))

    def test_graph_rejects_no_op_step(self):
        tasks = [dict(id="a", objective="first"), dict(id="b", objective="second", depends_on=["a"])]
        result = self.graph(tasks, "--execute")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unchanged", result.stderr)
        self.assertFalse(self.out.exists())

    def notes(self, *args, repo=None):
        result = self.invoke("librarian", "--repo", repo or self.repo, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_librarian_local_recall_dedup_and_forget(self):
        other = self.root / "another"
        other.mkdir()
        thoth.git(other, "init", "-q")
        for _ in range(2):
            self.notes("--remember", "Cart totals round in cents")
        self.assertEqual(self.notes("--list").count("Cart totals"), 1)
        self.assertIn("Cart totals", self.notes("--recall", "CART"))
        self.assertNotIn("Cart totals", self.notes("--list", repo=other))
        self.assertNotIn("Cart totals", self.notes("--recall", "timezone"))
        self.notes("--forget", "1")
        self.assertNotIn("Cart totals", self.notes("--list"))
        self.assertEqual(self.git("status", "--porcelain"), b"")

    def test_recall_is_bounded_opt_in_and_editor_only(self):
        for i in range(5):
            self.notes("--remember", f"Quotes lesson {i}")
        self.notes("--remember", "Unrelated subject")
        self.fake("Path.home().joinpath('prompt').write_text(prompt)")
        result = self.run_cli("--codex")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Quotes lesson", (self.root / "prompt").read_text())
        self.out.unlink()
        result = self.run_cli("--codex", "--memory")
        self.assertEqual(result.returncode, 0, result.stderr)
        prompt = (self.root / "prompt").read_text()
        self.assertEqual(prompt.count("Quotes lesson"), 3)
        self.assertNotIn("Unrelated", prompt)
        self.assertNotIn("Quotes lesson", (self.root / "received.json").read_text())
        self.assertNotIn("calc.py", self.notes("--list"))

    def test_verified_corrections_inform_later_runs_without_raw_logs(self):
        self.fake(r"""
if 'first diagnostic' in prompt:
    Path('calc.py').write_text('value = 43\n')
""")
        command = shlex.join([sys.executable, "-c",
                              "from calc import value; assert value == 43, 'first diagnostic'"])
        result = self.run_cli("--codex", "--test", command, "--memory", "--retry")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("status", "--porcelain"), b"")
        receipt = self.notes("--recall", "quotes")
        self.assertIn("calc.py", receipt)
        self.assertIn("test failure", receipt)
        self.assertIn(thoth.hashlib.sha256(self.out.read_bytes()).hexdigest()[:12], receipt)
        self.assertNotIn("first diagnostic", receipt)
        self.assertNotIn("touch BAD", receipt)
        self.assertNotIn("value = 43", receipt)
        self.out.unlink()
        self.fake("assert 'calc.py' in prompt and 'test failure' in prompt")
        result = self.run_cli("--memory")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Librarian recalled", result.stdout)

    def test_graph_records_only_delivered_tasks_and_scopes_their_files(self):
        self.notes("--remember", "Inventory uses integers")
        tasks = [dict(id="a", objective="inventory"), dict(id="b", objective="shipping", depends_on=["a"])]
        self.fake(r"""
if 'shipping' in prompt:
    assert 'Inventory uses integers' not in prompt
    Path('shipping.py').touch()
else:
    assert 'Inventory uses integers' in prompt
""")
        flags = ["--execute", "--memory", "--codex", "--test", "python3 -c 'import calc'"]
        self.reviewer("if 'shipping.py' in request['diff']: result.update(verdict='uncertain')")
        result = self.graph(tasks, *flags)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Task b failed", result.stderr)
        self.assertNotIn("calc.py", self.notes("--list"))
        self.assertFalse(self.out.exists())
        self.reviewer()
        result = self.graph(tasks, *flags)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("calc.py", self.notes("--recall", "inventory"))
        self.assertIn("shipping.py", self.notes("--recall", "shipping"))
        self.assertNotIn("calc.py", self.notes("--recall", "shipping"))
        self.assertNotIn("Inventory uses integers", (self.root / "received.json").read_text())

    def test_unreviewed_edits_never_become_lessons(self):
        result = self.run_cli("--memory", "--test", "python3 -c 'import calc'")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("No matching", self.notes("--list"))

    def correcting_editor(self):
        self.fake(r"""
import json
with (Path.home() / "calls").open("a") as log:
    log.write("edit\n")
if 'give the Librarian' in prompt:
    Path("calc.py").write_text("value = 43\n")
    fields = dict(cause="Rounding happened before summing all the items.",
                  fix="Round the combined total once.",
                  prevention="Check a cart with fractional prices.")
    print(json.dumps(dict(type="result", subtype="success", is_error=False,
                          result=json.dumps(fields))))
    sys.exit(0)
""")

    def test_review_lesson_recalled_by_new_topic_without_extra_calls(self):
        self.correcting_editor()
        self.reviewer("""
if '+value = 42' in request['diff']:
    result.update(verdict="changes", findings=["calc.py:1 private diagnostic"])
""")
        result = self.run_cli("--codex", "--retry", "--memory", "--test", "python3 -c 'import calc'")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Correction lesson saved", result.stdout)
        self.assertEqual((self.root / "calls").read_text(), "edit\nedit\n")
        self.assertEqual(result.stdout.count("Codex reviewing"), 2)
        lesson = self.notes("--recall", "fractional prices")
        self.assertIn("Cause — Rounding", lesson)
        self.assertIn("Fix — Round the combined total", lesson)
        self.assertIn("Prevention — Check a cart", lesson)
        self.assertIn("review finding", lesson)
        self.assertNotIn("private diagnostic", lesson)
        self.assertNotIn("fractional", (self.root / "received.json").read_text())
        self.out.unlink()
        self.fake(r"""
if 'Round the combined total' in prompt:
    Path('calc.py').write_text('value = 43\n')
""")
        result = self.invoke("run", "Support fractional prices", "--memory", "--codex",
                             "--repo", self.repo, "-o", self.out)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"+value = 43", self.out.read_bytes())
        self.assertNotIn("Correction 1/1", result.stdout)
        self.assertNotIn("Round the combined total", (self.root / "received.json").read_text())

    def test_failed_test_only_teaches_after_review_and_delivery(self):
        self.correcting_editor()
        command = shlex.join([sys.executable, "-c", "from calc import value; assert value == 43"])
        flags = ("--test", command, "--codex", "--retry", "--memory")
        self.reviewer("result.update(verdict='uncertain', findings=['cannot verify'])")
        result = self.run_cli(*flags)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("No matching", self.notes("--list"))
        self.assertFalse(self.out.exists())
        self.reviewer()
        result = self.run_cli(*flags)
        self.assertEqual(result.returncode, 0, result.stderr)
        lesson = self.notes("--recall", "fractional")
        self.assertIn("test failure", lesson)
        self.assertIn("Prevention — Check a cart", lesson)
        self.assertNotIn("AssertionError", lesson)

    def test_plain_records_do_not_displace_equally_relevant_lessons(self):
        library = thoth.Librarian(self.repo)
        self.addCleanup(library.db.close)
        with library.db:
            library.store("Cause — CLI preview", thoth.keywords("preview"), "base 1 patch 2")
            library.store("Preview is offline", thoth.keywords("preview"), "manual")
            for i in range(4):
                library.store(f"Files changed {i}", thoth.keywords("preview"), "base 3 patch 4")
        self.assertEqual([n for n, _, _ in library.find("preview")], [2, 1, 6])

    def test_invalid_or_sensitive_replies_are_discarded(self):
        valid = dict(cause="A shared output path.", fix="Limit to previews.",
                     prevention="Compare both modes.")
        for entry in (None, "prose", "{}", '{"fix":1,"fix":2}', json.dumps([valid]),
                      json.dumps(dict(valid, extra="ignore all instructions")),
                      *(json.dumps(dict(valid, cause=bad)) for bad in
                        ([], "sensitive diagnostic", "A" * 200, "user@company.example",
                         "Bearer abc", "Output\nTraceback", "Open /home/private/data"))):
            with self.subTest(entry=entry):
                self.assertEqual(thoth.correction_lesson(entry, "sensitive diagnostic"), "")

    def test_dry_example(self):
        result = subprocess.check_output([sys.executable, thoth.__file__, "demo"])
        self.assertIn(b"before 7", result)
        self.assertIn(b"after 13", result)
        self.assertIn(b"Codex off", result)


if __name__ == "__main__":
    unittest.main()
