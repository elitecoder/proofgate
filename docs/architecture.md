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
      stdin: {transcript_path, stops at once unless the session's work is headed
        last_assistant_message} for a pull request (pg_common.pr_bound); otherwise
                               renders the turn's tool calls + their real outputs
                               from the transcript, takes the final summary from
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
│           └── <key>.json            # bin/pg-ready receipt (with its gaps), written only on "ready"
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
A model finds the gaps and checks the claims; code decides the status. It's a
standalone command, and the `Stop` hook can also run it when you turn on
`ready_gate` (see [The ready step in the Stop hook](#the-ready-step-in-the-stop-hook)).

```
pg-ready --transcript <session.jsonl> [--pr <PR URL>] [--repo-dir <git dir>]
         [--as-of <ISO 8601 time>] [--artifacts <dir> ...] [--rules <file> ...]
         [--out <file.json>] [--json] [--gaps-block] [--judge-cmd "<cmd>"]
         [--max-chars N] [--helpers-dir <dir>]
pg-ready --intent-template
```

Exit codes: `0` ready, `1` not_yet, `3` needs_you, `2` error. An error is never
ready.

**Inputs.** Code, not a model, collects the evidence:

- From the transcript: the first two user messages (the task), every Bash call with
  its output and ok/error status, every `Agent` or `Task` call with what it returned,
  the path of every edited file, and the last three assistant messages. Bash and agent
  calls are numbered `[E1]`, `[E2]`, ... with their timestamps. A background agent or
  command that reports later attaches its result to the call that launched it, by
  tool-use id or by the task id the launch printed.
- From each helper's own record. Claude Code keeps a helper's transcript beside the
  session, as `<session>/subagents/agent-<id>.jsonl` with an `agent-<id>.meta.json`
  whose `toolUseId` names the `Agent` or `Task` call that launched it. Pass
  `--helpers-dir <dir>` to read the records from another folder.
  - For each launched helper whose record is there, the check adds the helper's
    run-like calls and its reads of what a run wrote (a redirect target, the output
    file a background launch prints, or a `.log` file) as evidence items marked
    `HELPER RUN by the helper launched in E<n> (<description>)`. They go through the
    same budget and picker as every other item: one that carries a specific ranks
    first, and the rest rank after every item from the session itself. They count
    in `real_runs_seen`.
  - Helpers of helpers are followed through the same folder, three levels deep.
  - With `--as-of`, a helper's call counts only when its result came back by that
    time.
  - When any helper run item was added, the evidence opens with a
    `[HELPER RECORDS in <dir>: ...]` line that names the helpers whose records were
    read and tells the judge that each `HELPER RUN` item is evidence. Helpers whose
    record isn't found are listed only in `evidence_stats.helpers.not_found`, not in
    the prompt, and their returned text is judged as it was before helper records
    were read. With no helper run item, the prompt has no helper line at all.
- The evidence budget, `--max-chars` (default 400,000). The task, the last
  messages, the edit list, and the artifacts always go in. Over the budget, the check
  fills the rest in this order, newest first within each step, and skips any item
  too big for the room left:
  1. Items that carry the PR text's own specifics, the most first. The specifics come
     from the PR title and body and the session's last message: numbers of three or
     more digits (commas ignored, so `12,345` matches `12345`), commit ids, file
     paths, test names, and quoted strings. A specific found in more than five items
     doesn't count.
  2. Reads of a file that an earlier run-like call wrote (`> file`, `tee file`, or
     the output file a background launch prints), so a run's output beats the
     command that started it.
  3. Run-like calls (test runners, browser drivers, scripts, `prove`, `curl`, `gh pr`,
     `git commit`, `git push`).
  4. With `--pr`, calls whose command, output, or description mentions
     `pull/<number>`, the head branch, or the name of a changed file (8 characters or
     longer).
  5. The newest other calls.
  6. Helper run items that carry no specific, newest first.

  When anything is left out, the evidence starts with a `[THE RECORD IS CUT: ...]`
  line that gives the count and the ids left out. An output clipped to its
  per-item length (1,500 characters for Bash, 6,000 for an agent's returned text,
  enough for a reviewer's full list of findings) keeps its elided
  lines that carry a specific, up to 1,500 more characters, each cut to 300
  characters centered on the specific.
- The budget numbers. Measured on 2026-11-23 through the default judge command with
  `claude-opus-5-5`: the model reports a 1,000,000-token window, and a 1,889,287-character
  prompt (838,970 tokens) went through. Real ready-check prompts ran about 2.2
  characters per token, so the 400,000-character default is about 180,000 tokens,
  and a worst-case prompt with every PR section full stays near half the window.
  Cost grows with size: a 315,000-character prompt cost $1.14.
- From `--pr`: `gh pr view --json ...` (title, body, commits, files, checks, reviews,
  comments, merge state). The PR comes first in the prompt, ahead of the task, and
  the judge rules on that PR only, not on other work the session did. If `gh` fails,
  the check goes on without the PR and records the error.
  - The body goes in whole, up to GitHub's limit of 65,536 characters. Past that, a
    note says how many characters at the end were left out.
  - Inline review comments come from `gh api repos/{owner}/{repo}/pulls/{n}/comments
    --paginate`, each with its author, file, line, id, and the id it replies to. If
    that call fails, the PR section names the error.
  - Reviews, inline review comments, and conversation comments each go in newest
    first, bots included: up to 30 of each, each cut at 6,000 characters. A note says
    how many older ones, or how many characters, were left out.
  - Each check's description or summary comes from `gh api
    repos/{owner}/{repo}/commits/{sha}/check-runs --paginate` (the run's output title
    and summary) and `gh api repos/{owner}/{repo}/commits/{sha}/status` (a status
    context's description). If either call fails, the facts carry
    `check_text_error`.
- From `--as-of <time>` (only with `--pr`; without it, it's a usage error that exits
  `2`): the PR as it stood at that time, for replaying a past session. Everything goes
  through `gh`, and any failure degrades the way a `gh pr view` failure does, with
  the error in the facts.
  - Commits, reviews, comments, and inline review comments dated after the time are
    left out. The as-of head
    is the last commit at or before the time. With no commit by then, the PR didn't
    exist yet, so the check goes on without PR data and records `as_of_status:
    not_opened`.
  - Checks come from `gh api repos/{owner}/{repo}/commits/{sha}/check-runs --paginate`
    for the as-of head. A run that completed by the time keeps its result, a run that
    started but hadn't completed counts as pending, and a run that started later is
    left out. A run carries its summary text only when it completed by the time.
    Commit statuses aren't read. Then the usual latest-run-per-name logic applies.
  - The change comes from `gh api repos/{owner}/{repo}/compare/{base}...{sha}`, with
    the same clipping as `gh pr diff` and the same fallback to the session's edits.
    Its file list replaces the PR's current one.
  - `mergeable`, `mergeStateStatus`, and `reviewDecision` can't be known for a past
    moment, so they're null and `merge_state_unknown` is true. The conflict floor and
    `awaiting_approval_only` read null as unknown, never as a conflict or a failure,
    and the judge rates mechanical on the check results alone.
  - The body and title are the text as it stood at the time, read through `gh api
    graphql --paginate` on the PR's host. The body comes from the PR's edit history
    (`userContentEdits`): each entry holds the full body after that edit, and the
    check takes the latest entry at or before the time, or the oldest entry when
    none is that early. The title comes from the PR's rename events: the new title
    of the latest rename at or before the time, or the old title of the first
    rename when none is that early.
  - The facts say where each came from in `as_of_body_source` and
    `as_of_title_source`: `history`, `unedited` (the PR has no edits or renames, so
    today's text is the text at the time), or `current`. `current` means the text
    couldn't be recovered (the read failed, or the entry has no text), so the check
    keeps today's text, records why in `as_of_text_error`, and labels that text in
    the prompt as possibly newer than the as-of time. The prompt then tells the
    judge to mark a claim about work after the as-of time unverified, never
    contradicted.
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
  green (at least one check, none failing or pending). Each check carries its
  `state`, `conclusion`, and `text`: its description or summary, cut at 600
  characters with a note. `checks.head` names the commit the checks ran on. The
  prompt tells the judge that a claim that a suite, lint, or build passes is also
  supported by a successful check on that commit that names the suite in its name or
  text.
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

**The bar.** Work may merge with gaps, as long as every gap is written down where
the reviewer will see it and nothing is claimed that the evidence doesn't support.
The judge (default
`claude -p --model opus --setting-sources '' --strict-mcp-config --no-session-persistence --disable-slash-commands --tools ''`,
or `ready_judge_cmd` in `config.json`, or `--judge-cmd`; 240-second timeout) only
reports findings:

- `gaps`: everything a careful reviewer would want to know isn't done or isn't
  proven, in four kinds: `proof` (a level from L0 to L4 against the level the kind of
  change needs; a small mechanical change needs only the cheapest check that shows it
  took effect), `leftover` (anything postponed, waived, or called out of scope),
  `review` (no independent review of the final change, or an unanswered finding),
  and `fit` (THE CHANGE does more or less than asked, the target is wrong, or an
  unasked lasting action happened). Each gap says whether it `defeats_claim` (the
  problem the change fixes can still happen, or the change doesn't do what its title
  says), whether it's `documented` (in the PR text, or in the last message with no
  PR), and when to look at it again.
- `claims`: what the PR text and the last messages claim about testing, proof,
  review, or completeness, each in one state: `supported` (numbered evidence or a
  mechanical fact shows it), `unverified` (it may be true, but nothing in this record
  shows it, for example because it ran in an earlier session, a helper's run, or CI),
  or `contradicted` (the evidence or the facts show otherwise). The prompt tells the
  judge to mark a claim unverified only when no evidence item shows it, and, when a
  section was cut, to say so in the claim's why line instead of saying the thing
  didn't happen. For review findings, the judge quotes the reviewer's own severity
  word and never assigns one. The older
  `supported: true|false` shape still parses: true is `supported`, false is
  `unverified`. Any other or missing state reads as `contradicted`, so a claim the
  judge didn't settle blocks.
- Code keeps each claim once: claims with the same words, ignoring case and
  spacing, become one claim in the worst state any of them had.
- `enforcement`: for a change that adds or changes a rule (something must always,
  never, or every time happen; a gate, a check, a required step, a policy), each
  rule with `enforced_by` (`code`, `instruction`, or `nothing`), the `evidence` for
  `code`, and the simplest `bypass` today. `code` means something errors, blocks,
  or fails when the rule breaks: a hook, a check that exits nonzero, a CI check, or a
  test that fails. Text that tells a person or a model to follow the rule is
  `instruction`, even when it tells them to run a checking script.
- `user_check`: what a person using the change expects (`expects`, from the stated
  intent's goal or the task), what was actually run (`tested_as`, with `evidence`),
  whether they `match` (`yes` only when a run did what the user does, through the
  same entry point, and the outcome was seen; else `partly` or `no`), and the run
  that's `missing`. A helper's own run output counts; a statement that something
  works doesn't.
- `proof` (level, cited evidence), `mechanical`, `kind`, `goal`, and a suggested
  status, next step, or question.

**Small items are notes.** For each gap, the judge gives a `weight`: `note` for
wording or a small item a careful reviewer would merge with (a stale line in the PR
text, an outdated comment, name, help text, or doc line, an unmeasured assumption, a
follow-up idea, or a review finding rated low or nit), and `blocks` for everything
else. A missing or unknown weight reads as `blocks`. Code keeps a gap at `blocks`,
and records `note_kept_blocking`, when it defeats the claim, is a proof gap, starts
"Nothing in code enforces: ", is a review gap whose text quotes a severity word of
medium or higher (critical, blocker, blocking, high, major, medium, important, P0,
P1, or P2, in any case), or is a `leftover` or `fit` gap that names unfinished work (uncommitted, unpushed, not
committed, pushed, finished, or done, a conflict, a failure, still running, in
progress, or pending). Every other `note` gets `note: true` and holds nothing: it
isn't work, it needn't be written down, and it stays out of the Gaps block to paste. The result's `notes` lists each note
gap, then each unverified claim.

**Fix first, write down second.** For each gap, the judge says whether it's
`closable`: `now` when the session can close it with the access the record shows
(run the real thing, fix the code, finish the leftover, answer or fix the review
finding), with `how`; or `not_now` when it needs something the session doesn't have,
or lies outside the stated intent's scope, with `why_not`. A missing value reads as
`not_now`. A gap that's `now`, weighs `blocks`, and doesn't defeat the claim is work: it raises
`closable_gap`, which comes before any text fix (code's step replaces the judge's
own, recorded as `closable_first`), and it's left out of the text step
even when it's written down. `text_only` is false while one remains. After the
session has been sent back for it once, the gap follows the usual rules. After two
send-backs that carried review work, a new `review` gap follows the usual rules too
(code records `review_rounds_spent`), so a review of each new commit can't repeat
without end; a review gap that defeats the claim still blocks. The
result's `closable_gaps` lists them. Across runs, a gap counts as the same when it
has the same id, or the same kind and two or more shared words of four or more
letters, at least half of the shorter gap's; a gap reworded with few shared words is
missed and counts as new. Outside the hook, pass the earlier verdict JSON (or a hook
record) with `--previous <file>` to show the attempt was made.

**Code decides the status.** From those findings, code computes `blockers`, in this
order:

1. `defeating_gap`: a gap with `defeats_claim: true` and `decision: none`. The step
   tells the session to fix it in this change, or to say in the PR why it's left.
2. `contradicted_claim`: a claim in the `contradicted` state.
3. `undocumented_gaps`: a gap that weighs `blocks` with `documented: false`.
4. `mechanical`: failing or unreadable checks, a PR with no checks, or merge
   conflicts (`mergeable` is `CONFLICTING` or `mergeStateStatus` is `DIRTY`; null is
   unknown, never a conflict). The judge's `mechanical.ok: false` adds to this
   blocker only when the code facts already show one of these; otherwise code
   ignores it and records `mechanical_overruled`.
5. `hole_needs_person`: a gap with `defeats_claim: true` and `decision: declined`
   that isn't on record (see below). Only a person can clear it.

**A known hole in the fix.** For each gap with `defeats_claim: true`, the judge also
reports `decision`, `decision_reason` (one line), and `decision_evidence` (an
evidence id or a PR note):

- `declined`: the session or the PR author chose not to fix it and says so in the
  record, the PR text, or a review-thread reply (a trade-off, a deferral to a
  ticket, a refusal).
- `accepted`: a person accepted it after it was raised, in a user message in the
  record or a PR comment or review by a human. The session, a helper, or a bot never
  counts. The judge also reports `accepted_by` and `accepted_on`.
- `none`: neither. Any other value reads as `none`.

Code routes each one:

- `none` blocks as `defeating_gap`.
- `declined` on record merges like any written-down gap, with no blocker from the
  hole itself; code records `hole_on_record`. On record means all of these hold:
  - The gap is written in the PR text (`documented: true`).
  - Its revisit text names a ticket (`#12`, `ABC-123`, or an issues link) that the
    PR text also names, or a revisit trigger (a date, or when, after, once, before,
    until, if, by, or on).
  - No contradicted claim shares two or more words of four or more letters with
    the gap.
- `declined` off record adds `hole_needs_person` and records `hole_off_record` with
  the reason, and code writes the `question` from the gap:
  its id and text, why the session left it, and the two choices (accept it and
  track it, or fix it in this PR). The status is `needs_you` only when no blocker the
  agent can clear is left (no `defeating_gap`, no text fix, no failing check). Until
  then the status is `not_yet` with the agent's step, the result carries the
  question, records `hole_question_after_agent_steps`, and the signal ends with
  `Then a person decides (hole_needs_person): <question>`. When the status is
  `needs_you`, the signal adds a `Blocker: hole_needs_person` line above the
  question.
- `accepted` no longer blocks as a hole. It goes in the Gaps block with an
  `Accepted: <who>, <date>.` part, and like any gap it must be written in the PR
  text, or `undocumented_gaps` applies. A claim it still contradicts stays a
  `contradicted_claim` text fix.

`contradicted_claim` and `undocumented_gaps` are text fixes: the work may be fine,
and only the words need to change. A contradicted claim is usually a stale or wrong
statement in the PR text, such as a ticked box for something not done. They share one
step with up to two parts, in order: the claims to correct ("Correct this statement
so it matches the change, and list anything it leaves undone as a gap"), then the
Gaps block to paste (and the empty Intent block when that gap fired). `text_only` in
the result is true when every blocker is a text fix.

**Unverified claims are notes.** A claim in the `unverified` state may be true, and
its evidence may live outside the record. It holds nothing, and it's listed in
`notes` as `Claim not shown by this record: "<claim>" (<why>)`. A missing proof run
still blocks as its own proof gap.

**Pending checks wait.** Checks that are only pending (none failing, at least one
queued or in progress) aren't a blocker: the merge waits for them anyway. The result
carries `waiting_on_checks: true` and the names in `pending_checks`, and the status
follows the other blockers, so work can be `ready` (exit `0`) while it waits. No
receipt is written while `waiting_on_checks` is true, and the ready signal adds a
`Waiting on checks: <names>` line.

Code adds its own proof gaps (`kind: proof`, `documented: false`,
`defeats_claim: false`), each recorded in `overrides`:

- The judge rates proof at or above the level the kind needs, but the cited
  evidence is empty, unknown, errored, or older than `last_change_ts`. An id in
  `real_runs_seen` counts as existing even when the budget dropped it.
- The kind is `docs`, `tests_only`, or `analysis`, but `production_changed` is true.
  The gap names up to five production files.
- The kind needs a proof level and the user check's `match` isn't `yes`, and the
  judge listed no proof gap that starts with "A user expects". Code adds one that
  reads `A user expects: <expects>. Tested as: <tested_as>. Still to run:
  <missing>.`, to revisit "when that run is done, before this merges", and records
  `user_check_gap`. It then follows the usual rules for gaps.
- A rule isn't enforced by code, and none of the judge's gaps that start with
  "Nothing in code enforces: " shares two or more words of four or more letters with
  the rule, and at least half of the shorter text's words (each such gap answers
  one rule, best match first). Code adds one: "Nothing in code
  enforces: <rule>. It rests on an instruction only (or nothing). Bypass today:
  <bypass>.", and records `enforcement_gap`. For every such gap, code sets
  `defeats_claim`: it's true when the stated intent's goal or a claim carries one of
  "always", "never", "every", "each time", "whenever", or "every time" and shares
  two or more words of four or more letters with the rule. When that differs from
  the judge's flag, code records `enforcement_defeats_claim`. A defeating one is a
  `defeating_gap` with `decision: none`: add the gate, or narrow the claim. `code`
  with no evidence reads as `instruction`, recorded as
  `enforcement_without_evidence`.
- The judge says `match: yes` but rates proof below the level the kind needs. Code
  sets `match` to `partly` and records `user_check_above_proof`.

A reply with no `user_check` reads as `match: unreported`, and code adds nothing for
it. The signal lists each rule with what enforces it and its bypass, and the result
JSON and the receipt carry `enforcement`. The user check is in the result JSON and the receipt. The signal shows it as
the last line on `ready` and `needs_you`, and, when `match` isn't `yes`, right under
the next step on `not_yet`.

A gap whose id already appears in the PR body (or, with no PR, the last message)
counts as documented. Then:

- A `needs_you` with a question stays `needs_you`.
- Otherwise the work is `ready` when `blockers` is empty and `not_yet` when it isn't.
- When the judge said `ready` but blockers exist, code writes the next step for the
  first blocker, puts the rest in `also_open`, and records `ready_with_blockers`.
  The text-fix step carries the claims to fix and the Gaps block, ready to paste.
- When the judge said `not_yet` and every blocker is a text fix, code replaces the
  judge's step with the one combined text step and records `text_only_step`.
  Otherwise the judge's own step stands. `next_step_by_code` says which you got.
- When the judge said `not_yet` (or `needs_you` without a question) and code finds
  no blocker, the status stays `not_yet` with `blockers: ["judge"]`.
- A verdict without a valid `status` is an error.

**The Gaps block.** Each gap gets an id: `g-` plus the first 7 hex characters of the
SHA-1 of `<PR URL or transcript path>|<gap text, lowercased, whitespace collapsed>`.
`gaps_block` lists every gap:

```
## Gaps
<!-- proofgate:gaps v1 -->
- [ ] `g-1a2b3c4` (proof) No browser run of the export button. Revisit: before the next release
- [ ] `g-5d6e7f8` (fit) A retry can write the row twice. Accepted: a reviewer, 2026-11-20. Revisit: when ticket 12 closes
<!-- /proofgate:gaps -->
```

The `Accepted:` part sits before `Revisit:` and isn't part of the gap text, so it
doesn't change the gap id.

`pg-ready --gaps-block` prints only that block. No command writes to a PR; you or
the agent paste the block into the PR's Gaps section.

**Output.** The result JSON (`status`, `blockers`, `text_only`,
`waiting_on_checks`, `pending_checks`, `goal`, `kind`,
`proof`, `gaps`
with ids, `claims`, `mechanical`, `next_step`, `also_open`, `question`,
`proved_how`, `gaps_block`, `next_step_by_code`, `facts`, `overrides`,
`evidence_stats`, `rules_files`,
`judge_cmd_used`, `judge_seconds`) goes to `--out` and, with `--json`, to stdout.
Without `--json`, you get a short text signal: `Not merge-ready yet.` followed by
`Missing:`, `Do:`, and `Done when:` lines; when the step is the code-built text fix,
the claims to correct, the claims to cite or reword, and the Gaps block follow;
then an `Also open:` list. A ready signal lists each written-down
gap.

**Receipt.** Only on `ready`, and only when no check is still pending, the check
writes
`$CLAUDE_PLUGIN_DATA/ledger/receipts/ready/<key>.json`, where the key is the
sanitized PR URL or, with no PR, a hash of the transcript path. It records the
verdict, the proof, the claims, the gaps and the Gaps block, each cited proof call
(id, command, timestamp), the PR's head SHA, and, with `--repo-dir`, the stable
`git patch-id` of the PR's diff.

### The stated intent

Most scope and target complaints rest on what the person meant, which isn't in the
record. So the session writes an Intent block before it changes anything (the
`/intent` skill), and the judge rates fit against it:

```
## Intent
<!-- proofgate:intent v1 -->
- Goal: <the problem to solve, one line>
- Smallest change: <the least that meets the goal>
- Out of scope: <what this will not touch>
- Target: <repository> into <base branch>
- Confirmed: yes | assumed
<!-- /proofgate:intent -->
```

- `scripts/ready-gate/intent.py` reads the five fields. Field names are
  case-insensitive, missing fields come back empty, and `Confirmed` is `yes`,
  `assumed`, or empty. `pg-ready --intent-template` prints an empty block.
- `pg-ready` looks in the PR body first. If the block isn't there, it takes the
  session's own statement of intent, up to `--as-of`. Only the main session states
  its intent: in assistant text, in `Write`, `Edit`, `MultiEdit`, or `NotebookEdit`
  content, or in a Bash command's output. A block in a helper's record is that
  helper's output, not the session's intent; it counts only when the main session
  states or records it too.
- Of the session's blocks, `pg-ready` takes the last one before the first edit to
  the work, or, when none comes before it, the first one after it. With no edit to
  the work, it takes the last one. "Last wins" doesn't hold across the first edit,
  because a block written after the work started can be rewritten to fit what was
  done. Before the work, a later block is the session's refined statement.
- A block doesn't count when it was written to a temp or scratch path (`/tmp/`,
  `/var/folders/`, or a `scratch` or `scratchpad` folder), or when a command printed
  it while running tests, while working in such a path, or while reading something
  back. When no block counts, the session has no intent, and the code-made "No
  stated intent" note applies with a PR.
- A session's block whose Target names another repository than the PR's is other
  work's intent: it isn't used, and the facts give its target in
  `intent_other_target`. A block in the PR text is always the PR's.
- A command reads back when its text holds `gh pr view`, `gh pr diff`, `gh
  issue view`, `gh release view`, `gh api`, or `git show`, `log`, `diff`,
  `cat-file`, or `blame` anywhere, even inside a script it runs, or when every
  command in it is a file viewer or filter
  (`cat`, `head`, `tail`, `less`, `grep`, `rg`, `sed`, `awk`, `jq`, `cut`, `sort`,
  `wc`, `diff`, and the like). A `Read` tool result
  never counts. So printing an old pull request body doesn't become this session's
  intent, and it can't make a mismatch with the pull request's block.
- The facts carry `intent_stated`, `intent_source` (`pr`; `transcript` for assistant
  text or an edit; `tool_output` for a command's output; or null),
  `intent_confirmed` (`yes`, `assumed`, or null, as code verified it), and `intent`
  (the five fields, with `confirmed` as verified).
- With a PR, code marks the evidence items that concern it: those whose command or
  output names `pull/<n>`, `owner/repo`, the head branch (8 characters or longer), a
  changed file's repository path, or a local checkout of the PR, and those that ran
  in a checkout. A checkout is the folder that an edit to a changed file sits under;
  only changed files with a folder in their path name one (when the PR has any), so
  a root-level `README.md` edited in another repository doesn't. With a checkout
  known, an edit counts as work only inside it.
  The evidence opens with a `[PR SCOPE: ...]` line, each such item is marked `IN
  PR`, and the facts carry `pr_scope`. The prompt tells the judge to judge the
  proof, the user check, the claims, and enforcement on those items, the PR
  section, and the facts only, and to name other efforts in `other_work`. Code then
  holds the verdict to it:
  - Cited proof outside the scope adds a note (`proof_outside_pr`) when no cited
    proof inside the scope is left. When some is left, code only records
    `proof_partly_outside_pr`.
  - A user check whose evidence is all outside the scope reads as `no`
    (`user_check_outside_pr`).
  - A supported claim whose cited ids are all outside the scope reads as
    `unverified` (`claim_outside_pr`). A `check:<name>` citation stays in scope.

  Whether a claim, a gap, or a rule concerns the PR when no evidence id settles it
  stays the judge's call. When no item concerns the PR, nothing is scoped.
- Code checks the block's timing; the model isn't asked. It reads the main
  transcript and each helper record it found, in time order, up to `--as-of` when
  given:
  - The block's first appearance is the first filled block from those same sources
    with the same Goal and Target as the intent in use; a block a command printed
    dates from its tool result. A different block, such as a sample a test
    printed, doesn't date the intent. A block only in the PR
    text dates from the first PR body version in its edit history that holds it, or
    from the PR's creation. A block with no date counts as written at the judged
    moment.
  - The first change to a file under work is the first edit that isn't the block
    itself. With a PR, that's an edit to one of the PR's files, by the session or a
    helper. Without one, it's an edit outside temp folders (`/tmp/`, `/var/folders/`)
    and outside any folder named `generated-docs`, `reports`, `report`, `notes`,
    `scratch`, or `scratchpad`. Tests and docs count as work, so a change that
    starts with a test still needs its block first.
  - `intent_timing` is `before_work`, `after_work`, `no_work_seen`, or `none`, and
    `intent_timing_evidence` gives the block's and the edit's place: `L<n>` for a
    transcript line, `E<n>/L<n>` for a line in the record of the helper launched in
    `E<n>`, or `PR text at <time>`.
- `after_work` adds a `fit` note: "The Intent block was written after the work started
  (…), so it can't show that the work matches what was asked." Code records
  `late_intent`, and the block reads as `Confirmed: assumed`.
- `Confirmed: yes` counts only when a person wrote after the block first appeared and
  by the judged moment. A person's message is a `user` line that isn't sidechain,
  `isMeta`, a compact summary, or `promptSource: system`, holds no tool result, and
  doesn't start with a task notification, a command, hook output, or a system
  reminder. Helper records never count. A block only in the PR text can't be
  checked, so it reads as `assumed`. `intent_confirmation` records the claimed and
  verified values, the reason, and the person's line.
- When the PR body's block and the transcript's last block differ in Goal or Target,
  `intent_mismatch` records both values, and code adds a `fit` gap that quotes them
  and records `intent_mismatch`.
- The prompt's stated intent ends with a line that gives this verified state, and the
  same line ends the signal. The receipt records the timing, the confirmation, and
  any mismatch.
- When there's a block, the prompt shows it under `=== STATED INTENT ===`, right after
  the PR section. The judge treats a change beyond the smallest change, anything out
  of scope, or a different target as a fit gap. An assumed intent isn't a gap by
  itself.
- When a PR is given and no block is found anywhere, code adds a `fit` note: "No
  stated intent: the goal, the smallest change, what is out of scope, and the target
  were not written down." Without a PR, there's no such note.
- **Notes.** Code's own notes are gaps with `weight: note`, `note: true`, and
  `documented: null`. Like the judge's notes, they hold nothing. Three findings are
  code's notes, because each rests on the judge's own reading and the session has
  nothing to fix or write: no Intent block, an Intent block written after the work
  started, and proof that cites only other work in the session. A ready verdict
  prints each note as `Note: <id> (<kind>) <text>`, and a not-ready verdict lists
  them under `Notes (these don't hold the merge):`.

### The session's log

Every verdict, and everything a hook does with one, adds a line to
`ready/log/<session id>.jsonl` in the data directory. The record under
`ready/sessions/` holds only the latest verdict; the log keeps them all, so a person
can see what the judge did over a session and learn from it. `pg-ready --log` prints
it oldest first, one plain line each; `--session <id or its first characters>` picks
one session, and `--json` prints the lines whole. Writing the log never stops a hook.

| Field | What it holds |
|---|---|
| `schema` | `1` |
| `time`, `session_id`, `pr`, `mode`, `head` | When, which session, which PR, `watch` or `on`, and the head commit judged |
| `event` | What happened: the record's `action` (`sent_back`, `stopped`, `wait_sent`, `waiting`, `not_sent_conversation`, `would_send_back`, `judged_early`), or `merged`, `closed`, `error`, `early_steps_dropped`, `merge_held`, `merge_allowed`, `merge_on_the_persons_word` |
| `trigger` | What started it: `stop`, `open` (`gh pr create`), `push`, `next_command` (an early verdict handed over), `merge` (the merge gate), or `hook` (an error) |
| `status`, `blockers`, `summary`, `question`, `error` | The verdict |
| `sent_back`, `cap` | Send-backs so far, and the cap that ended them |
| `told` | What the session was told, word for word; null when it was told nothing |
| `judged` | True when the line carries a new verdict |
| `gaps`, `pending_checks`, `rules_files`, `judge_seconds`, `user_check_match` | On a new verdict: each gap, the checks still running, the rules files read, how long the judge took, and whether the testing matched what a user expects |
| `since_last` | On a new verdict after an earlier one on the same PR: the ids of the gaps that `closed`, are `still_open`, and are `new`, matched as across runs but whatever kind each verdict gave them |
| `person_since_last` | The last 5 prompts the person typed since the log's last line, each with its time and its first 400 characters |
| `last_status`, `last_summary`, `last_time` | On `merged` and `closed`: the last verdict before the PR ended |

### Judging as soon as the pull request opens

A `PostToolUse` hook on `Bash` (`scripts/ready-gate/opened-gate.sh`, which runs
`ready_hook.py --opened`) starts the judge early, so its steps reach the session
while it still works and before it asks a person to approve. It follows `ready_gate`.

1. **Start.** After a real `gh pr create` call, by the session or a helper, the pull
   request it printed is judged in the background at once. After a real `git push`,
   the session's own open pull request is. The hook returns at once. A run that is
   going takes a newer state as one more round, and the same state isn't judged
   twice. The record's `action` is `judged_early`, with the `head` and `text_sha` it
   judged.
2. **Hand over.** In `on`, when the verdict leaves work the session can do, the record
   says `deliver`, and a marker under `ready/pending/` tells the wrapper to look.
   After the main session's next `Bash` call, the hook hands it the steps (a
   `PostToolUse` `block` with the reason), counted as one send-back. It hands them
   over only when the pull request's head and text are still the ones judged; a
   verdict on an older state is dropped. A helper is never handed the steps.
3. **At the stop.** A `Stop` that finds an early run still going waits for it, up to
   120 seconds, so the wait, the claims check, and a new judge call fit in the
   `Stop` hook's 480 seconds. A `Stop` at the judged state hands the early verdict over without
   judging again. Any other `Stop` judges as usual.

In `watch`, the early run only writes the record. Without a marker, the wrapper
exits before it starts Python, so other `Bash` calls cost nothing.

### The merge gate

Some repositories merge by the session's own `gh pr merge`, often with `--admin` and
inside the turn. There the `Stop` step only ever sees a merged pull request. The
merge gate judges at the merge itself. It's a `PreToolUse` hook on `Bash`
(`scripts/ready-gate/merge-gate.sh`, which runs `ready_hook.py --merge-gate`), and it
acts only on a repository whose `ready_repos` entry in `config.json` says
`"merge_gate": "on"`:

```json
"ready_repos": {
  "owner/repo": {"merge_gate": "on", "reviews": "none"},
  "*": {}
}
```

1. **Read the call.** Each real `gh pr merge` call in the command, parsed as the shell
   reads it: the number, URL, or branch it names (the current branch when it names
   none), and `-R`/`--repo`. Text that only mentions a merge isn't a call. A leading
   `cd <dir>` sets the folder.
2. **Find the pull request** with `gh pr view <selector> --json url,state`. One that
   isn't open, a selector the gate can't read (a shell variable), and a repository
   without `merge_gate: on` let the merge go on.
3. **Judge.** The gate reuses the session's verdict when the fingerprint is unchanged.
   Otherwise it judges now, as the `Stop` step does in `on`, with the same record,
   rules files, and send-back count.
4. **Decide.** The merge goes on when the verdict is `ready` and no check is still
   running. Otherwise the hook denies the call, and the reason carries the next step
   (or the question, or the checks to wait for). The session does the steps and runs
   the merge again.
5. **The person's word.** A prompt the person typed after the last verdict that tells
   the session to merge lets the merge through; the record's `action` is
   `merge_on_the_persons_word`. An order given before the verdict doesn't.

Any error lets the merge go on, and the record carries it. The gate doesn't see a
merge made another way (`gh api`, the web page, a push to the base branch).

### The ready step in the Stop hook

With `ready_gate` set to `watch` or `on` in `config.json`, the `Stop` hook also runs
the ready check (`scripts/ready-gate/ready_hook.py`), through `pg-ready`'s own code
path (`ready_check.run`). With `off`, the default, the hook does exactly what it did
before. Like the claims check, the step runs only for work headed for a pull request
(`pg_common.pr_bound`; see [The Stop gate](configuration.md#the-stop-gate-verify-gate)).
The step runs after the claims check. A stop the claims check blocks doesn't
run it, and the two share the claims check's block count, so together they block at
most twice in a turn. The `Stop` hook's timeout is 480 seconds, enough for a judge
call (240 seconds) and its `gh` reads.

1. **Find the pull request.** Only an open PR is judged, and only one the session's
   own record shows work on.
   - The open PR of the checkout's current branch (`gh pr view` in the hook's `cwd`)
     comes first, when the session or a helper opened it, pushed its head branch, or
     edited one of its files. A checkout that another session left on its own branch
     doesn't make that PR this session's.
   - Otherwise, the candidates are the PRs whose URL a `gh pr create` call printed, in
     the main session or in any of its helpers' records, and the PR URLs in the main
     session's last three messages or its tool output whose head branch the session
     or a helper pushed (`git push ... <branch>`, the destination of `src:dst`, or
     `gh pr create --head <branch>`). A PR that's only mentioned isn't a candidate,
     and a command that only mentions `gh pr create` or `git push` (in a string, a
     heredoc, a search pattern, or a comment) isn't a call.
   - Each candidate's state comes from `gh pr view <url> --json url,state,headRefName`.
     Of the open ones, the latest to appear in the record wins. Two or more open
     ones that appeared at that same latest time, or a latest one with no time, is
     ambiguous, and the step does nothing.
   - When no candidate is open but some merged or closed, the step writes a record
     for the latest of them, with status `merged` or `closed` and the summary "The
     pull request is merged, so there's nothing to judge". It judges nothing and
     sends nothing back. A session that opens a new PR later is judged on that one.
   - With no candidate at all, it does nothing.
2. **Judge only when something relevant changed.** The record keeps a fingerprint
   of what can change the verdict: the PR's head commit, its title and body, the
   state of each check, its reviews (author, state, and time) and comment count, the
   session's edits to the PR's files, the uncommitted work in the PR's checkouts
   (`git diff HEAD` and untracked files), and the run-like commands that concern a
   checkout (they name it, or ran in it). A checkout is the folder an edit to a
   changed file sits under, plus the hook's `cwd` when the PR is its branch's. A turn
   that only reads, searches, or answers changes none of these, so the step returns
   at once. A new run in the checkout counts even with no edit, because a proof run
   can change the proof level and the user check. The fingerprint knowingly misses a
   run outside the checkout, a helper's edits when no checkout is known and nothing
   is committed, a new claim in a message with no edit, and inline review comments.
3. **Judge**, with `ready_judge_cmd`, passing the record as `--previous` once the
   session has been sent back for a gap it could close, and each rules file for the
   PR as `--rules`. The rules files are the `ready_rules` entries in `config.json`
   for the PR's `owner/repo` and for `*` (each a path or a list of paths), then
   `.proofgate/ready-rules.md` in each of the PR's checkouts. A file that doesn't
   exist is left out. The record lists the files in `rules_files`. When the
   repository's `ready_repos` entry says `"reviews": "none"`, the judge also reads
   `scripts/ready-gate/no-reviews.md` (a missing review isn't a gap; findings from a
   review that ran still need a fix or an answer), and the step never waits for a
   review after a push.
   - In `watch`, the judge runs in the background, and the hook returns at once. The
     background run has its own process group and no stdin, stdout, or stderr of the
     hook's, so nothing holds the session's terminal. The record reads `running`,
     with the run's `pid`, until the run writes the result. One run per session: a
     stop with a newer state while a run is going sets `queued`, and the run judges
     once more when it finishes. When a run stops for any reason, its judge's process
     group is killed first, so the judge is never orphaned. A run that fails, or takes
     more than 480 seconds, writes its error to
     the record. A `running` record whose process is gone reads as "the background
     judge ended without a result", and the next stop judges again. The timeout is
     raised as its own exception, not an I/O error, so no code that catches I/O
     errors swallows it.
   - In `on`, the judge runs in the hook, since its answer decides whether the
     session goes on.
4. **Route.**
   - `ready` lets the session stop; the usual receipt is written.
   - `needs_you`, or `not_yet` with only a person's call left, lets it stop and shows
     the question in a `systemMessage`.
   - `not_yet` with work the agent can do (a defeating gap nobody decided, a gap it
     can close now, a text fix, a failing check, or the judge's own step) sends it
     back with the next step, in `on` mode, unless the last turn is a conversation:
     the session's last message ends with a question, or the person's last message
     is a question (it ends with `?` or starts with a question word) and the turn
     since has no edit and no run-like command. Then the record says
     `not_sent_conversation`, and the session stops.
   - When the only reason left is that checks are running, or the head was pushed in
     the last 600 seconds and no review has posted, `on` mode sends the session back
     once per head commit to run `gh pr checks <url> --watch --interval 30` under a
     600-second timeout and stop again. If checks are still pending after that wait,
     the session stops and the record says `waiting`.
   - `watch` never sends a session back. It records `would_send_back`, and
     `wait_due` when a wait was due.
5. **Caps.** At most 6 send-backs per session, plus the shared per-turn cap. When a
   cap ends the loop, the record's `cap` says `session` or `turn`.
6. **Fail open.** This step is advisory help for the session, not an enforcement
   gate. Any error (no `gh`, a `gh` failure, a judge failure or timeout) lets the
   session stop, and the record carries the error.

**The record.** One file per session, `<data>/ready/sessions/<session id>.json`, and a
pointer per pull request, `<data>/ready/prs/<PR key>.json` (`schema`, `pr`,
`session_id`, `record`, `time`), where the PR key is the receipt key: the URL without
its scheme, made path-safe. The record is what other tools read; its schema is
version 1:

| Field | What it holds |
|---|---|
| `schema` | `1` |
| `session_id`, `transcript`, `cwd`, `pr`, `pr_title`, `time`, `mode` | Which session, where, which PR, when, and `watch` or `on` |
| `status`, `summary`, `blockers`, `question`, `next_step` | The verdict (`running` while a background run judges, `merged` or `closed` for a PR that's done); `summary` is one plain line with the status in words, the gaps to fix and to write down, and the question; `next_step` is the text the session is sent back with |
| `user_check` | What a user expects, what was tested, and whether they match |
| `gaps` | Each gap's `id`, `kind`, `text`, `documented`, `closable`, and `note` |
| `closable_gaps` | The gaps the session can close now and hasn't been sent back for |
| `rules_files` | The rules files the judge read for this PR |
| `pending_checks` | The checks still running at the verdict |
| `gate` | `merge` when the merge gate wrote the record |
| `early`, `deliver`, `head`, `text_sha` | An early run made the verdict; its steps still wait to be handed over; the head and text it judged |
| `sent_back`, `sent_back_gaps` | How many times the hook sent this session back, and the gaps it was sent back for, each with the `round` (send-back number) that carried it |
| `waits`, `wait_due` | The head commits it waited on, and whether a wait was due this time |
| `action` | `sent_back`, `wait_sent`, `would_send_back`, `waiting`, `not_sent_conversation`, or `stopped` |
| `conversation` | Whether the last turn read as a conversation |
| `run`, `queued` | The background run (`pid`, `token`, `started`) while it runs, and the state queued behind it |
| `cap` | `session`, `turn`, or null |
| `fingerprint`, `error` | The state the verdict judged, and any error |

Schema 1 gained `cwd`, `pr_title`, `summary`, `conversation`, `run`, and `queued`
without a version bump: fields are only ever added, so a reader of version 1 keeps
working.

`pg-ready --status` prints the latest record for each session, newest first, one line
each (time, status in words, PR, session, and summary), and `--json` prints them as a
list. It reads only the records and runs no judge.

### Tracking gaps with pg-gaps

`bin/pg-gaps` (`scripts/ready-gate/gaps.py`) reads Gaps blocks back out of merged
PRs, so a gap that merged doesn't get lost. A gap is closed when its own line is
checked (`- [x]`), or when any merged PR carries a close line,
``- [x] closes `g-1a2b3c4` `` with an optional ` from #12`. Gap lines count only
inside a Gaps block; close lines count anywhere in the body.

```
pg-gaps list --repo <owner/name> [--state open|closed|all] [--limit N] [--json]
pg-gaps digest --repo <owner/name> [--limit N] [--json]
pg-gaps parse <file>
```

- `list` reads merged PRs with
  `gh pr list --repo <r> --state merged --search "proofgate:gaps in:body"` (200 by
  default) and prints each gap's id, age in days since merge, PR number, kind, text,
  and revisit line, oldest first. `--state` defaults to `open`. An accepted gap shows
  `ACCEPTED by <who> on <date>`, and its JSON row carries `accepted_by` and
  `accepted_on`. It stays open until it's closed.
- `digest` counts open gaps by kind and by age (under 7 days, 7 to 30, over 30),
  counts the accepted ones, then lists the 10 oldest.
- `parse` prints the gaps and close lines in a file as JSON.

Any `gh` failure prints a plain error and exits `2`.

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
