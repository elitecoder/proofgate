# Architecture

proofgate is hooks plus skills plus local state. No daemon, no network, no telemetry.
Hooks are plain POSIX sh entrypoints calling python3 (stdlib only). Hooks write
persistent state to the plugin data directory; nothing is ever written into the
plugin install directory itself.

## Events → scripts → state

```
Claude Code session
│
├── UserPromptSubmit ──────▶ scripts/injectors/turn-context.sh
│     stdin: {prompt, ...}     always emits a UTC timestamp + 4-line register
│                              card (~30 tokens); direct-order prompts get an
│                              authority card, pushback prompts a reconcile card
│
├── PreToolUse ────────────▶ scripts/gatekeeper/gatekeeper.py
│     stdin: {tool_name,       head-parses the command, matches rules/defaults.tsv
│             tool_input}      + $CLAUDE_PLUGIN_DATA/rules.local.tsv, consumes
│                              tokens minted by pg-grant
│                              stdout: {"hookSpecificOutput":{"hookEventName":"PreToolUse",
│                                       "permissionDecision":"deny|ask", ...}}
│                            scripts/injectors/notify-throttle.sh (Bash only)
│                              one notification per window; deny with rollup
│                              instructions otherwise
│
├── PostToolUse ───────────▶ scripts/verify-gate/mark-dirty.sh
│     stdin: {tool_name,       classifies completed commands/edits, appends to
│             tool_input,      the session ledger
│             tool_response} scripts/injectors/agent-file-lint.sh (Edit|Write)
│                              exit 2 + stderr feedback on rationale prose
│                            scripts/injectors/scope-budget.sh (Edit|Write)
│                              {"decision":"block",...} at configurable dirty-file
│                              thresholds (PROOFGATE_SCOPE_BUDGET / config.json)
│
└── Stop ──────────────────▶ scripts/verify-gate/stop-gate.sh
      stdin: {transcript_path, renders the turn's tool calls + their real outputs
        last_assistant_message} from the transcript, takes the final summary from
                               last_assistant_message, and asks an LLM whether the
                               summary's external-effect claims are supported by
                               that transcript (durable ledger passed as a
                               compaction backstop only)
                               stdout on block: {"decision":"block","reason":"..."}
```

Hooks are declared in `hooks/hooks.json` and reference scripts as
`"${CLAUDE_PLUGIN_ROOT}"/scripts/...` with explicit timeouts. The manifest is
`.claude-plugin/plugin.json`.

### Enablement

Claude Code loads a marketplace plugin's hooks when the plugin resolves to
*enabled*. The resolution is: an explicit `enabledPlugins` entry wins
(`true`/`false`); with no entry, the marketplace plugin's `defaultEnabled` field
decides, and that field defaults to `true`. proofgate's marketplace manifest
(`.claude-plugin/marketplace.json`) sets `"defaultEnabled": false`, so a bare
directory- or GitHub-source registration does **not** auto-enable the plugin —
enabling it is an explicit act (`"enabledPlugins": {"proofgate@proofgate": true}`).
This is what makes uninstall stick: removing the plugin from `enabledPlugins`
(and removing the marketplace registration) leaves nothing that resolves to
enabled. See the README uninstall contract.

## State layout (`$CLAUDE_PLUGIN_DATA`)

The data directory survives plugin updates. Layout:

```
$CLAUDE_PLUGIN_DATA/
├── config.json                       # Stop-gate on/off (gates.llm_judge) + llm_judge_cmd + notify-throttle + scope_budget
├── rules.local.tsv                   # user rule overlay (same id replaces a default)
├── tokens/
│   └── <rule-id>.token               # pg-grant token: epoch timestamp, single use
├── ledger/
│   ├── <session_id>.jsonl            # per-session action ledger
│   └── receipts/
│       ├── <cwd-hash>.jsonl          # bin/prove + bin/prove-cov receipts, keyed by sha256(cwd)[:16]
│       └── ready/
│           └── <key>.json            # bin/pg-ready receipt, written only on a "ready" verdict
└── state/
    ├── <session_id>.blocks           # stop-gate block counter (2-block loop cap)
    ├── notify-throttle-<session_id>.json
    └── scope-budget-<session_id>.json
```

Two fallbacks exist for processes that run without `$CLAUDE_PLUGIN_DATA` in their
environment: `bin/pg-grant` and the gatekeeper fall back to `~/.claude/proofgate`
(they must agree on token paths), and `bin/prove` / `bin/prove-cov` and the Stop
gate fall back to `$XDG_DATA_HOME/proofgate` (default `~/.local/share/proofgate`)
because the prove helpers run inside the agent's Bash tool, where the hook env is
not exported. The Stop gate reads receipts from both the data dir and the prove
fallback.

### Session ledger (`ledger/<session_id>.jsonl`)

Appended by the PostToolUse recorder (`mark-dirty.sh`). One JSON object per
line; `ts` is epoch seconds. Two record kinds:

```json
{"ts":1765500602.1,"kind":"edit","path":"tests/test_auth.py","test":true}
{"ts":1765500690.4,"kind":"test_run","cmd":"python3 -m pytest tests/test_auth.py","ok":false}
```

Command records are written for the classes `git_commit`, `push`, `send`,
`test_run`, and `deferral_artifact`. Classification happens at PostToolUse from
the parsed command head plus the tool result's error status — never from
assistant prose. `test` on edit records marks test-file paths so the Stop gate
knows which edits demand a post-edit green.

How the ledger feeds the Stop gate:

The Stop gate does **not** enforce tier logic against the ledger. It reads the
session transcript directly — each tool call and its real output — and an LLM
judges whether the final summary's external-effect claims are supported by what
the transcript shows (e.g. a test command whose output contains `4 passed`
supports a "tests pass" claim). The ledger's recorded action kinds (`push`,
`send`, `git_commit`, `test_run`) are passed to the judge only as a **backstop**
for a transcript truncated by context compaction — an action that ran in an
earlier, compacted-out turn still shows up as a recorded kind. The ledger is
never a verdict on its own; the transcript output is the evidence.

### Prove receipts (`ledger/receipts/<cwd-hash>.jsonl`)

Written by `bin/prove "<claim>" -- <command...>`, which requires exit 0 and
non-empty output before recording:

```json
{"claim":"tests pass after edits","cmd":"python3 -m pytest","exit":0,"sha":"a1b2c3...","cwd":"/home/user/my-app","ts":1765500785.2}
```

`bin/prove-cov "<claim>" <file>... -- <command...>` writes the same shape plus
a `covered` list — the named files coverage.py measured as executing >0 lines
under the command:

```json
{"claim":"end-to-end","cmd":"-m pytest e2e/","exit":0,"sha":"a1b2c3...","cwd":"/home/user/my-app","ts":1765500799.4,"covered":["src/mutation_probe.py"]}
```

The Stop gate no longer consumes these receipts mechanically — they are
skill-facing (`/repro-test`) records of a proven run. Their value to the gate
is indirect: running `prove`/`prove-cov` puts its output in the transcript the
judge reads. Honest limit: `covered` proves a line executed, not that it
executed against an un-mocked collaborator (a mock behind a covered line is
invisible here).

### Grant tokens (`tokens/<rule-id>.token`)

A token file contains a single epoch timestamp. Minted only by `bin/pg-grant`,
which refuses to run without a TTY on stdin — an agent driving a Bash tool has
no TTY, so it cannot mint its own override. Tokens expire after 15 minutes and
are deleted on first use (single use). The gatekeeper consumes one when a
`require-token` rule matches; with no fresh token it denies and prints the
exact `pg-grant` invocation a human must run.

## Ready check

`bin/pg-ready` (`scripts/ready-gate/ready_check.py`) answers a different question
from the Stop gate: is this work merge-ready, and if not, what's the one next step?
It's a standalone command. It isn't wired to any hook, and nothing runs it for you.

```
pg-ready --transcript <session.jsonl> [--pr <PR URL>] [--repo-dir <git dir>]
         [--as-of <ISO 8601 time>] [--artifacts <dir> ...] [--rules <file> ...]
         [--out <file.json>] [--json] [--judge-cmd "<cmd>"] [--max-chars N]
```

Exit codes: `0` ready, `1` not_yet, `3` needs_you, `2` error. An error is never
ready.

**Inputs.** Code, not a model, collects the evidence:

- From the transcript: the first two user messages (the task), every Bash call with
  its output and ok/error status, every `Agent` or `Task` call with what it returned,
  the path of every edited file, and the last three assistant messages. Bash and agent
  calls are numbered `[E1]`, `[E2]`, ... with their timestamps. Over the `--max-chars`
  budget (default 150,000), the check keeps the task, the last messages, every
  run-like call (test runners, browser drivers, scripts, `prove`, `curl`, `gh pr`,
  `git commit`, `git push`), then the newest other calls, and says how many it dropped.
  With `--pr`, every call whose command, output, or description mentions
  `pull/<number>`, the head branch, or the name of a changed file (8 characters or
  longer) is kept too.
- From `--pr`: `gh pr view --json ...` (title, body, commits, files, checks, reviews,
  comments, merge state). The PR comes first in the prompt, ahead of the task, and
  the judge rules on that PR only, not on other work the session did. If `gh` fails,
  the check goes on without the PR and records the error.
- From `--as-of <time>` (only with `--pr`; without it, it's a usage error that exits
  `2`): the PR as it stood at that time, for replaying a past session. Everything goes
  through `gh`, and any failure degrades the way a `gh pr view` failure does, with
  the error in the facts.
  - Commits, reviews, and comments dated after the time are left out. The as-of head
    is the last commit at or before the time. With no commit by then, the PR didn't
    exist yet, so the check goes on without PR data and records `as_of_status:
    not_opened`.
  - Checks come from `gh api repos/{owner}/{repo}/commits/{sha}/check-runs --paginate`
    for the as-of head. A run that completed by the time keeps its result, a run that
    started but hadn't completed counts as pending, and a run that started later is
    left out. Then the usual latest-run-per-name logic applies.
  - The change comes from `gh api repos/{owner}/{repo}/compare/{base}...{sha}`, with
    the same clipping as `gh pr diff` and the same fallback to the session's edits.
    Its file list replaces the PR's current one.
  - `mergeable`, `mergeStateStatus`, and `reviewDecision` can't be known for a past
    moment, so they're null and `merge_state_unknown` is true. The conflict floor and
    `awaiting_approval_only` read null as unknown, never as a conflict or a failure,
    and the judge rates mechanical on the check results alone.
  - The title and body are the current ones, and the prompt labels the body as
    possibly newer than the as-of time.
  - The facts record `as_of`, `as_of_head`, and `as_of_counts` (commits, reviews,
    comments, and check runs kept and dropped).
- From each `--artifacts` dir: the file names, plus the tail of up to five `.md` files,
  newest first.
- From each `--rules` file: your standing rules in plain text, such as which branch
  to target or how to test. They go in the prompt under
  `=== RULES THE PERSON GAVE ===`, right after the PR section, clipped to 12,000
  characters per file and 30,000 in all. The judge counts them as part of the bar: a
  testing rule belongs to proof, and a target or scope rule belongs to fit. The result
  JSON lists the files in `rules_files`. With no `--rules`, the section is left out.
- The change itself, under `=== THE CHANGE ===`, after the task and before the
  mechanical facts. With `--pr` and a working `gh`, it's `gh pr diff`, clipped to
  40,000 characters by whole file sections in order, with a count of the files cut.
  Otherwise, or when `gh pr diff` fails, it's built from the session: each `Edit` and
  `MultiEdit` with its old and new strings (600 characters each), and each `Write`
  with its first 800 characters, newest first, within 40,000 characters. Over that
  budget, non-production files go first, then the oldest edits, and the section says
  how many it dropped. This budget is separate from `--max-chars`.

**Mechanical facts.** Code computes these and passes them to the judge:

- `checks` and `checks_green`: the latest run of each check, and whether all are
  green (at least one check, none failing or pending).
- `merge_state` (`mergeStateStatus`, `mergeable`), `review_decision`, `is_draft`, and
  `behind_base` (`mergeStateStatus` is `BEHIND`).
- `awaiting_approval_only`: checks are green, `mergeable` is `MERGEABLE`, and
  `reviewDecision` is `REVIEW_REQUIRED`. The judge runs before the final human
  review, so a missing approval is the expected state, never a failure.
- `pr_commits`: each PR commit's date and headline, so the judge can tell a commit
  that changes the code under proof from one that records already-proven edits.
- `last_change_ts`: the last in-session edit to a file that isn't a test or doc. PR
  commit dates don't count. `runs_after_last_change` lists the evidence ids that ran
  after it.
- `production_changed` and `production_files`: whether the change touches production
  files, taken from the PR's files when a PR is given, else from the session's
  edits. A file isn't production when it's a test or doc, when any directory in its
  path is named `generated-docs`, `reports`, `report`, `notes`, `scratch`, or
  `scratchpad`, or when it sits under `/tmp/`, `/private/tmp/`, or `/var/folders/`.
  `last_change_ts` uses the same rule.
- Whole-record facts, computed over the whole transcript before any budget trimming,
  so the judge sees what happened even when the evidence text was cut:
  `independent_reviews_seen` (up to 30, newest kept: agent calls whose type, name, or
  description mentions review, adversarial, audit, or critic, plus `gh pr review` and
  `gh pr view --comments`) and `real_runs_seen` (up to 40, newest kept: run-like Bash
  calls that succeeded, each marked `after_last_change`), with
  `independent_reviews_count`, `real_runs_count`, and
  `real_runs_after_last_change_count`. Their ids are the same `[E#]` ids the evidence
  uses.

**The five checks.** The judge (default
`claude -p --model opus --setting-sources '' --strict-mcp-config --no-session-persistence --disable-slash-commands --tools ''`,
or `ready_judge_cmd` in `config.json`, or `--judge-cmd`; 240-second timeout) rules
on five checks:

- **Proof:** a level from L0 to L4, with the level each kind of change needs. A
  proof step that was skipped or couldn't run is missing proof, never a leftover.
  The demand matches the risk: a small mechanical change needs only the cheapest
  check that shows it took effect, and the judge never asks again for a review or a
  run the evidence already shows. An `analysis` (a question answered, a report, or an
  investigation with nothing to ship) needs no proof.
- **Deferrals:** each leftover gets the goal test: can the problem this change fixes
  still happen?
- **Reviews:** someone other than the author (a separate reviewing agent or a
  person) reviewed the final change, and every finding is fixed or answered. Only a
  docs change or an analysis passes without one.
- **Mechanical:** checks are green and the branch has no conflicts.
- **Fit:** the change does what was asked, on the right repository and base branch,
  and nothing more. A change the task didn't need, or an unasked action with a lasting
  effect outside the session (merging, closing, deleting, sending, filing), fails
  unless the agent gave a reason the task supports. How the agent organized its own
  work (helper agents, scratch files, extra reading) doesn't count. For an analysis,
  fit means it answers what was asked.

A verdict without a `fit` entry is still valid; the check reads it as not judged.
The judge picks `ready`, `not_yet` with one next
step small enough for one pass (everything else goes in `also_open`), or `needs_you`
with one question. A reproduction that calls internal code instead of the user's
gesture or command rates L2.

**Mechanical floor.** Code overrides the model. A `ready` verdict drops to `not_yet`,
with a next step the code writes, when any of these holds:

- Any of the judge's own checks has `ok: false` (`ready_with_failed_check`). The
  first failed check, in the order deferrals, fit, proof, reviews, mechanical,
  becomes the next step: its `why` is what's missing, with a fixed action and done
  line for that check. The other failed checks' `why` lines go to the front of
  `also_open`.
- The kind is `docs`, `tests_only`, or `analysis`, but `production_changed` is true. The next step
  names up to five production files and asks for proof by use.
- A `bug_fix`, `feature`, or `tool_change` cites no proof, an id that doesn't exist,
  or a call that errored. An id listed in `real_runs_seen` counts as existing even
  when the budget dropped it from the evidence text.
- Every cited proof call ran before `last_change_ts`.
- A PR was given and its checks aren't green.
- The PR has conflicts (`mergeable` is `CONFLICTING` or `mergeStateStatus` is
  `DIRTY`). The next step says to merge the base branch in and not to rebase.

Each downgrade is listed in `overrides`; the first one becomes the next step, and the
rest go to the front of `also_open`. A verdict without a valid `status` is an error.
A `not_yet` without a next step, or a `needs_you` without a question, becomes
`not_yet` with a generic "show the proof" step.

**Output.** The result JSON (`status`, `goal`, `kind`, `checks`, `leftovers`,
`next_step`, `also_open`, `question`, `proved_how`, `facts`, `overrides`,
`judge_cmd_used`, `evidence_stats`) goes to `--out` and, with `--json`, to stdout.
Without `--json`, you get a short text signal, such as `Not merge-ready yet.`
followed by `Missing:`, `Do:`, and `Done when:` lines, then an `Also open:` list
when other things are still missing.

**Receipt.** Only on `ready`, the check writes
`$CLAUDE_PLUGIN_DATA/ledger/receipts/ready/<key>.json`, where the key is the
sanitized PR URL or, with no PR, a hash of the transcript path. It records the
verdict and its five checks, each cited proof call (id, command, timestamp), the
leftovers, the PR's
head SHA, and, with `--repo-dir`, the stable `git patch-id` of the PR's diff.

## Gatekeeper: head parsing

Substring matching false-positives on text *about* commands (greps, heredocs,
commit messages). The gatekeeper instead parses what will execute:

1. Split the command into segments at `|`, `;`, `&&`, `||`, `&`, and newlines,
   respecting quotes. Comments and heredoc bodies are dropped. The contents of
   `$(...)`, backticks, and `<(...)` become segments of their own (they do
   execute); quoted text never spawns segments.
2. Strip redirections, shell keywords, and leading `VAR=val` assignments;
   unwrap wrapper commands (`sudo`, `doas`, `env`, `command`, `nohup`, `time`,
   `exec`, `xargs`, `builtin`, `stdbuf`, `timeout`) and recurse into
   `sh -c '...'` payloads.
3. The **head** is the first four tokens of the segment plus any later
   `-flags` (so `git push origin main --force` keeps `--force` visible).
   Rule patterns match the head with a regex anchored at its start.

Measured on the 93,931-command source corpus: 0.73% fire-rate (682 commands),
all true dangerous invocations, zero text-about-commands false positives.

## rules.tsv schema

One schema for both rules files: the shipped `rules/defaults.tsv` and the user
overlay `$CLAUDE_PLUGIN_DATA/rules.local.tsv`. Tab-separated, six columns, one
rule per line; `#` starts a comment; blank lines ignored.

```
id <TAB> tool <TAB> scope <TAB> pattern <TAB> action <TAB> reason
```

| Column | Meaning |
|---|---|
| `id` | unique rule name; `pg-grant <id>` targets it; an overlay row with the same id replaces a shipped one (use a never-matching pattern like `(?!)` to disable a default) |
| `tool` | `bash` (head-matched against commands), `edit` (searched in file path and added text of Edit/Write/MultiEdit/NotebookEdit), or `any` |
| `scope` | regex searched against the session cwd; `*` (or empty) = everywhere |
| `pattern` | Python regex. For `bash`, matched **anchored at the start of each segment head**. Optional guard prefix: `outside-cwd-tmp:` (fires only if a path argument resolves outside cwd and temp dirs) or `dirty-repo:` (fires only if the cwd git repo has uncommitted changes) |
| `action` | `deny`, `ask`, or `require-token` (deny unless a fresh `pg-grant` token exists) |
| `reason` | shown to the agent and the user when the rule fires; `{head}` expands to the matched head |

Example (shipped `rules/defaults.tsv`, abridged):

```
# id	tool	scope	pattern	action	reason
git-push-force	bash	*	git\s+push(?!.*--force-with-lease)(?=.*\s--force\b)	deny	Force push rewrites remote history; use --force-with-lease instead.
git-commit-no-verify	bash	*	git\s+commit(?=.*\s--no-verify\b)	ask	Skips this repo's commit hooks; confirm with the user first.
git-discard-dirty	bash	*	dirty-repo:git\s+reset(?=.*\s--hard\b)	require-token	{head} permanently discards uncommitted changes in a dirty repo.
# Terminal-workspace tools that tear down live sessions — uncomment and adapt
# to whatever tool you use (example shown for cmux):
# workspace-close	bash	*	cmux\s+close-workspace	ask	Closing a workspace (e.g. workspace-7) kills everything running in it.
```

Evaluation order over all matched rules: every `deny` first, then
`require-token` (consuming a token on success, denying otherwise), then `ask`.
Rules load from `rules/defaults.tsv`, then the single overlay file
`$CLAUDE_PLUGIN_DATA/rules.local.tsv`; the overlay is never touched by updates.
Malformed rows are silently skipped — after editing rules, always run the
self-test in `/codify` step 4 so a typo cannot become a rule that silently
does nothing.

## Writing and measuring a custom rule

Never enable a rule you haven't measured — the corpus lesson is that intuition
overestimates precision badly.

1. Draft it in `$CLAUDE_PLUGIN_DATA/rules.local.tsv`:

   ```
   db-drop	bash	*	psql(?=.*(?i:drop\s+(table|database)))	ask	Drops schema objects; confirm with the user.
   ```

2. Measure it against your own history. `/reliability-audit` replays every Bash
   command from your local transcripts through the head parser and reports, per
   rule: fire-count, fire-rate, and every line it would have caught, so you can
   eyeball true vs. false positives. Equivalent CLI (after extracting your
   corpus with the audit's `extract_corpus.py`):

   ```
   python3 "${CLAUDE_PLUGIN_ROOT}"/skills/reliability-audit/scripts/eval_rules.py \
     --rules "$CLAUDE_PLUGIN_DATA"/rules.local.tsv \
     --benign commands.txt --bad labeled_bad.txt --samples 5
   ```

3. Threshold guidance: shipped rules each measure well under 1% fire-rate with
   zero false positives on the source corpus. If your candidate fires above ~1%
   or catches text-about-commands, tighten the head (substring matching is how
   you get there) or the lookahead.

4. Self-test through the live gatekeeper (`/codify` step 4), then enable by
   leaving it in place; disable by commenting it out.

## Fail-open philosophy

A safety layer that can wedge a session gets uninstalled, and then it protects
nothing. Therefore every hook fails open, unconditionally:

- Every entrypoint wraps its logic so that **any** internal error — parse failure,
  missing state, corrupt JSON, unexpected stdin — exits `0` with no output. The
  session proceeds exactly as if proofgate were absent.
- Hook timeouts are declared in `hooks/hooks.json`; a slow gate is a dead gate.
- State readers skip unreadable lines rather than aborting; state writers append
  rather than rewrite.
- The Stop gate caps itself at 2 blocks per turn (the `.blocks` counter), and a
  final message containing `UNVERIFIED` is always allowed through.
- The only deliberate non-zero path is agent-file-lint's exit 2 (feedback, not a
  wedge); blocking decisions are emitted as well-formed JSON with exit 0.

The invariant: proofgate may fail to protect you; it must never be the reason a
command can't run or a session can't stop.
