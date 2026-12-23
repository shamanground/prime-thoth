# Prime Thoth

Turn one coding objective or a dependency graph into a Git patch. Thoth gives Claude Code a temporary copy of your last commit, collects the edits, and checks that the patch applies to that commit. You can request tests, independent Codex review, one correction per task and local project memory. Thoth saves the patch only after the requested checks pass.

## Try it offline

From this directory, with Python 3.11+ and Git on Linux or macOS, run

```sh
python3 thoth.py demo
```

A disposable scoring app subtracts a bonus instead of adding it. A fixed edit goes through the same Git patch pipeline as a live task. The demo applies it to the example and checks the result. It needs no account, network or Python packages.

```text
PASS · fixed edit · before 7 · after 13 · Codex off
```

## Try Claude Code

Live commands use your configured model accounts and their usage allowances. Check your billing settings first. Use a trusted project whose committed files you can share with Claude. The temporary copy separates edits from your checkout. It provides no operating system isolation.

With [Claude Code](https://code.claude.com/docs/en/cli-reference) on your PATH and support for `--restricted` (v2.1.248 or later), try the same tiny example with a real model call.

```sh
claude auth status
python3 thoth.py demo --claude
```

The live demo accepts only the expected scoring fix before running the example. Each model call has a two-minute limit.

## Add a Codex review

With the [Codex CLI](https://developers.openai.com/codex/cli/) installed and signed in, try both roles together.

```sh
python3 thoth.py demo --claude --codex
```

Thoth checks `codex login status` before starting Claude. To test just the reviewer, run `python3 thoth.py demo --codex` with the fixed edit. Omit `--codex` to skip Codex entirely.

After discarding the editing workspace, Thoth starts a fresh, read-only Codex session in a separate directory. It sends the objective, base commit ID, UTF-8 diff and its SHA-256 digest. The diff can include private code. Share it only with an account you trust.

The reviewer sees the patch without the full project. Thoth requires approval with the matching digest and no findings. Missing context, an invalid response, a binary patch or a timeout stops the run without saving a patch.

## Watch one correction

```sh
python3 thoth.py demo --retry
python3 thoth.py demo --retry --claude --codex
```

The first command runs offline. The second uses one live edit and one review. Both start with a deliberately faulty edit that scores 14. Thoth catches the error and asks the editor to fix it. The scoring test must pass before Codex sees the corrected patch. A successful live run ends with

```text
PASS · Claude Code · before 7 · after 13 · 1 correction · Codex approved
```

## Work on a project

```sh
python3 thoth.py run "Fix the empty-cart total and add a regression test" \
  --repo ../shop --codex --output ../cart.patch
```

- Point `--repo` at the root of a local Git project with a commit. It defaults to the current directory. Staged, unstaged and untracked changes stay local and are excluded from the snapshot.
- Claude gets file tools for reading, searching and editing, with up to 20 turns per call. Each model call and test command defaults to 600 seconds. Use `--timeout` to change the limit.
- The output must be a new file. Omit `--output` for a unique temporary patch. The patch may contain private code. Keep it outside the project and delete it when done.
- Thoth stops on worker failure, reported permission denials, an empty diff, symlinks or submodules. New files ignored by Git are excluded.

Review the patch, including any tests it changes. The check below verifies that the patch fits your current files. Apply it only when you want the changes, then run the project's own tests.

```sh
less ../cart.patch
git -C ../shop apply --check "$(pwd)/../cart.patch"
git -C ../shop apply "$(pwd)/../cart.patch"
```

Thoth prints the actual paths after each successful run. It never commits changes to the target project or pushes to a remote.

### Optional project tests and correction

By default Thoth runs no project code. **Only use `--test` in a trusted, disposable environment.** It runs generated code with your user permissions before review. The temporary directory and reduced environment do not prevent access to your files or network.

```sh
python3 thoth.py run "Fix the empty-cart total and add a regression test" \
  --repo ../shop --test "python3 -m unittest -q" --codex --retry
```

- Thoth checks the test executable before starting either provider. Use an executable on the absolute entries of `PATH`, an absolute path or a committed executable such as `./scripts/check`. This check covers the program itself. Modules, script arguments, interpreters and dependencies may still fail at runtime.
- Thoth runs your command directly, without a shell, on a fresh copy rebuilt from the patch. A zero exit status passes the check. Files created during tests stay out of the patch.
- By default a failed test or requested change stops delivery. With `--retry`, Thoth can send Claude the last 2,048 bytes of failing test output or Codex findings for **one** correction. Keep secrets out of diagnostics. A retry can consume an extra edit and review.
- Thoth repeats the requested checks from the start on the revised patch. An unchanged patch, another failure, a timeout or an inconclusive review ends the run without delivery.

## Run a task graph

Preview a plan without contacting either provider.

```sh
python3 thoth.py graph example-tasks.json
```

The example asks Thoth to improve its own graph preview and then document the result. Use a checkout of this version of Thoth as the target. Each task has a unique `id`, an `objective` and an optional list of prerequisite IDs in `depends_on`. Thoth rejects missing dependencies, cycles and unknown fields before calling a model. Supply test commands only on the CLI.

```sh
python3 thoth.py graph example-tasks.json --execute --repo . \
  --test "python3 -B -m unittest -q" --codex --retry --memory
```

Thoth runs one task at a time in dependency order. All tasks share one proposed change against the starting commit. Each task sees earlier edits, including independent work. When requested, tests run after each task and Codex reviews the cumulative patch against all objectives so far. Each task must change the patch. With `--retry`, each task gets at most one correction.

One failure stops the graph and discards the draft. A successful graph delivers one patch. A new run starts over. Keep plans small since each task consumes model usage.

## Librarian

Use a persistent checkout. The Librarian stores project notes in the target checkout's Git directory under `thoth/memory.sqlite3`. Git does not publish the database. New clones start empty. All four commands work offline.

```sh
python3 thoth.py librarian --remember "Graph previews must work without a model login."
python3 thoth.py librarian --recall "graph preview"
python3 thoth.py librarian --list
python3 thoth.py librarian --forget 1
```

Use `--repo PATH` to select another project. Use the ID from `--list` to remove a note. Repeating the same lesson keeps one copy.

- Add `--memory` to `run` or an executing `graph` to share up to three matching notes per task with Claude. Thoth ranks notes by shared keywords and shows the selected IDs. The Codex request stays independent. Without this flag, runs skip the Librarian.
- With `--memory --test "COMMAND" --codex`, Thoth also indexes successful tasks **after** the complete patch is saved. Each record points to changed files, the starting commit and delivered patch, and notes whether a test or review needed correction. These are clues for future work. They do not establish that a patch was applied or merged.
- Add `--retry` alongside `--memory`, `--test` and `--codex` to learn from a correction. In the same retry, Claude can return a brief cause, fix and regression check. Thoth indexes these words too. If the reply is missing, malformed or flagged by the text filter, Thoth keeps only the usual task record. A failed review or an undelivered graph files nothing.
- The editor's summary is a suggestion. Codex reviews the patch independently and never receives the summary from Thoth. Recall favors advice over plain file records when keyword counts tie. Review notes with `librarian --list` and remove stale ones with `--forget`.
- The search index uses hashed words. The local database stores file names, manual notes and generated summaries in plain text. Thoth skips raw transcripts and checks for common sensitive patterns, but summaries can still reveal private details. Only enable memory on projects where you can share those hints with Claude. No separate model call or external memory service is required.

## Test Thoth

```sh
python3 -B -m unittest -v
```

Tests use real temporary Git repositories and stand-in commands for Claude and Codex. They require no model credentials.
