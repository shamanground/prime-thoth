# Prime Thoth

Turn one coding objective into a Git patch you can review. Thoth gives Claude Code a temporary copy of your last commit, collects the edits, and checks that the patch applies to that commit. Your working files, index and branches stay where you left them.

## Try it offline

From this directory, with Python 3.11+ and Git on Linux or macOS, run

```sh
python3 thoth.py demo
```

A disposable scoring app subtracts a bonus instead of adding it. A fixed edit goes through the same Git patch pipeline as a live task. The demo applies it to the example and checks the result. It needs no account, network or Python packages.

```text
PASS · 10 points + 3 bonus · before 7 · after 13
```

## Try Claude Code

Live commands use your existing Claude Code login and usage allowance. Check your account's billing settings first. Use a trusted project whose committed files you can share with Claude. The temporary copy separates edits from your checkout. It is not an operating system sandbox.

With [Claude Code](https://code.claude.com/docs/en/cli-reference) on your PATH and support for `--restricted` (v2.1.248 or later), try the same tiny example with a real model call.

```sh
claude auth status
python3 thoth.py demo --claude
```

The live demo accepts only the expected scoring fix before running the example. It times out after two minutes.

## Work on a project

```sh
python3 thoth.py run "Fix the empty-cart total and add a regression test" \
  --repo ../shop --output ../cart.patch
```

- Point `--repo` at the root of a local Git project with a commit. It defaults to the current directory. Staged, unstaged and untracked changes stay local and are excluded from the snapshot.
- Claude gets file tools for reading, searching and editing. The run allows up to 20 turns and defaults to 600 seconds. Use `--timeout` to change the time limit.
- The output must be a new file. Omit `--output` for a unique temporary patch. The patch may contain private code. Keep it outside the project and delete it when done.
- Thoth stops on worker failure, reported permission denials, an empty diff, symlinks or submodules. New files ignored by Git are excluded.

Review the patch, including any tests it changes. The check below verifies that the patch fits your current files. Apply it only when you want the changes, then run the project's own tests.

```sh
less ../cart.patch
git -C ../shop apply --check "$(pwd)/../cart.patch"
git -C ../shop apply "$(pwd)/../cart.patch"
```

Thoth prints commands with the actual paths after each successful run. It never runs the target project's code, commits changes to it or pushes to a remote.

## Test Thoth

```sh
python3 -B -m unittest -v
```

Tests use real temporary Git repositories and a stand-in command for Claude. They require no model credentials.
