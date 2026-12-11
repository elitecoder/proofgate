# Changelog

All notable changes to proofgate are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Changed

- **The `Stop` hook gates only work headed for a pull request.** Before the claims
  check or the ready step, the hook reads the session's record and its helpers'
  records. Unless one shows an edit inside a git checkout, or a Bash call to
  `git commit`, `git push`, `gh pr create`, or `gh pr merge`, the hook stops there,
  with no model, `git`, or `gh` call. A command that only mentions one doesn't count.
  A background `claude -p` call, a chat, or an ops session that only reads, runs
  commands, or calls APIs now stops in about 75 ms instead of about 1.8 seconds, and
  no longer starts the claims judge. A session that edits a checkout, commits, pushes,
  or opens or merges a pull request is gated as before. So the claims check no longer
  reads a send or deploy claim from a session that does none of those.
  `pg_common.pr_bound` makes the decision.
- **`pg-ready`: small items and unverified claims are notes.** The judge weighs each
  gap `blocks` or `note`. A note (wording, an outdated comment or name, an unmeasured
  assumption, a low or nit review finding) holds nothing: it isn't work, and it
  needn't be written down. Code keeps proof gaps, holes in the fix, unenforced rules,
  and review findings rated medium or higher at `blocks`; a missing weight blocks. An
  unverified claim is a note too, so `unverified_claim` is no longer a blocker. A
  contradicted claim still blocks, and a claim with an unknown or missing state now
  reads as contradicted. A leftover or fit gap that names unfinished work
  (uncommitted, unpushed, failing, pending, a conflict) always blocks. Notes stay
  out of the Gaps block. Every verdict lists its notes, and the log marks each note
  gap.

### Added

- **`pg-ready`, a standalone ready check.** It reads a session transcript, and
  optionally a PR, artifact directories, and your standing rules (`--rules`), and
  shows a judge (opus by default) the change itself, numbered evidence, and facts
  computed in code. The bar: work may merge with gaps, as long as every gap is
  written down where the reviewer will see it and no claim goes beyond the evidence.
  The judge only reports gaps (proof, leftover, review, fit) and marks each claim
  supported, unverified, or contradicted; code decides the status from four blockers:
  a gap that defeats the change's claim, a contradicted claim, an undocumented gap
  that blocks, or failing checks and conflicts. An unverified claim is a note (see
  Changed). Contradicted claims and undocumented gaps are text fixes: they share one
  step that lists the claims to correct and the Gaps block to paste, and
  `text_only` says when that's all that's left. Checks that are only pending don't
  block: the result says `waiting_on_checks`, and no receipt is written until they
  finish. Code adds its own
  proof gaps when cited proof is missing, errored, or older than the last change, or
  when a `docs`, `tests_only`, or `analysis` change touches production files. Exit
  codes: `0` ready, `1` not yet, `3` needs a person, `2` error. A `ready` verdict
  writes a receipt with its gaps under `ledger/receipts/ready/`. It runs by hand, and from the
  `Stop` hook when `ready_gate` is set (see below).
- **`pg-ready` shows the judge the proof a long record holds.** Each change below
  comes from a judge that marked a claim unverified, or said a check hadn't run,
  while the record held the proof.
  - The evidence budget (`--max-chars`) defaults to 400,000 characters instead of
    150,000. Over the budget, the check keeps first the items that carry the PR text's
    own specifics (numbers of three or more digits, commit ids, file paths, test
    names, and quoted strings from the PR and the last message), then reads of a
    run's output file over the command that started the run. An item too big for the
    room left no longer stops smaller ones from going in. The evidence opens with a
    `[THE RECORD IS CUT: ...]` line that names the ids left out.
  - A background agent's result that arrives without a tool-use id now attaches to
    its launch by task id.
  - The PR body goes in whole up to GitHub's 65,536-character limit, instead of its
    first 7,200 and last 4,800 characters.
  - Inline review comments now reach the judge. Reviews, inline review comments,
    and comments go in newest first, up to 30 of each and 6,000 characters each,
    instead of 1,500, with a note for anything cut. The judge quotes a reviewer's own
    severity word and never assigns one.
  - Each check in the facts carries its description or summary text, up to 600
    characters.
  - The judge marks a claim unverified only when no evidence item shows it, and when
    the record was cut, it says so instead of saying the thing didn't happen.
- `pg-ready --as-of` reads the PR body and title as they stood at that time, from
  the PR's edit history and rename events, instead of today's text. The facts
  record where each came from (`as_of_body_source`, `as_of_title_source`). When the
  text can't be recovered, the check keeps today's text, says why in
  `as_of_text_error`, and tells the judge to mark a claim about later work
  unverified, never contradicted.
- `pg-ready` reads each helper's own record from the `subagents` folder beside the
  transcript (or `--helpers-dir`), following helpers of helpers three levels deep.
  A helper's run-like calls and its reads of run output become evidence items
  marked `HELPER RUN`, and the evidence says whose records weren't found. An
  agent's returned text is now kept to 6,000 characters instead of 2,500.
- A read of the output file that a background run prints now counts as that run's
  output when the evidence budget is tight.
- The judge counts a successful check on the head commit as support for a claim
  that a suite, lint, or build passes, when the check names that suite. The facts
  name that commit in `checks.head`.
- The ready step judges only an open pull request. A merged or closed one gets a
  record that says so, with nothing judged or sent back. It also finds a PR a
  helper opened, from the helpers' records, and a PR the session names when the
  session or a helper pushed its branch; of the open ones, the latest wins.
- The ready step in `watch` runs the judge in the background, so a stop returns at
  once, with one run per session and a newer stop queued behind it. It judges only
  when something that can change the verdict changed: the PR's head, text, checks,
  or reviews, or the session's edits, uncommitted work, or runs in the PR's
  checkout. In `on`, a turn that's a conversation isn't sent back. The record gains
  `cwd`, `pr_title`, and a one-line `summary`, and `pg-ready --status` lists the
  records.
- **The `Stop` hook can run the ready check.** A new `ready_gate` setting (`off` by
  default, `watch`, or `on`) runs `pg-ready` on the session's pull request at each
  stop, skips when nothing changed, and writes a versioned record per session under
  `ready/` in the data directory, with a pointer per PR. `on` sends the session back
  for work it can do, sends it back once per head commit to wait on running checks,
  and stops at 6 send-backs a session or the shared per-turn cap. Any error lets the
  session stop. The `Stop` hook's timeout is now 480 seconds.
- **The `Stop` hook's ready step reads a repository's rules.** It passes the judge
  the files that `ready_rules` in `config.json` lists for the PR's `owner/repo` and
  for `*`, and `.proofgate/ready-rules.md` in the PR's checkout. The record lists
  them in `rules_files`.
- Three findings that rest on the judge's own reading are now notes: no Intent
  block, an Intent block written after the work started, and proof that cites only
  other work in the session. A note is listed and holds nothing, because the
  session has nothing to fix or write. `pg-ready` no longer tells a session to add
  an Intent block.
- A session's Intent block that names another repository isn't read as this PR's
  intent (`intent_other_target` in the facts).
- Proof that cites other work in the session beside this PR's own evidence no
  longer adds a gap. The gap stays for proof that rests only on other work.
- The ready step starts each turn's block count at zero when the claims check is
  off. A count left by an earlier turn no longer ends the send-backs early.
- **The judge keeps a log for each session.** Every verdict and everything a hook
  does with one adds a line to `ready/log/<session id>.jsonl`: what the session was
  told, the gaps that closed, stayed open, or are new since the last verdict, what
  the person typed since, and the last verdict before the PR merged or closed.
  `pg-ready --log` prints it.
- **The judge starts as soon as the PR opens.** A `PostToolUse` hook
  (`scripts/ready-gate/opened-gate.sh`) starts the judge in the background after
  `gh pr create`, and after `git push` while the session has an open PR. In `on`,
  the session gets the judge's steps after its next command, when the PR's head and
  text are still the ones judged. A `Stop` waits for an early run that is still
  going and hands its verdict over without judging again.
- **A merge gate for repositories where sessions merge their own PRs.** With
  `"merge_gate": "on"` for a repository under `ready_repos` in `config.json`, a
  `PreToolUse` hook (`scripts/ready-gate/merge-gate.sh`) judges the PR when the
  session runs `gh pr merge` on it. The merge goes on when the verdict is ready and
  no check is still running; otherwise the call is denied with the next step. A
  prompt from the person, after the verdict, that tells the session to merge lets it
  through. It shares the session's record and send-back count with the `Stop` step,
  and any error lets the merge go on.
- **A repository can say its PRs merge without a review.** With `"reviews": "none"`
  under `ready_repos`, a missing review isn't a gap, and the ready step doesn't wait
  for one after a push. Findings from a review that ran still need a fix or an answer.
- **The ready step judges only the session's own PR.** The PR on the checkout's
  branch counts when the session or a helper opened it, pushed its head branch, or
  edited one of its files. A command that only mentions `gh pr create` or `git
  push` no longer counts as opening or pushing one.
- **Fix first, write down second.** Each gap now says whether the session can close
  it now (`closable`). Such a gap raises `closable_gap`, which comes before any text
  fix, until the session has been sent back for it once. `pg-ready --previous
  <verdict or record>` tells the judge that attempt was made. After two send-backs
  that carried review work, a new review gap only has to be written down, so a
  review of each new commit can't repeat without end.
- A declined hole that is written in the PR with a ticket or revisit trigger, and
  that no PR claim contradicts, merges as a written gap without the person.
  `hole_needs_person` is raised only for a hole that isn't on record or that a claim
  still contradicts.
- `pg-ready` takes the intent only from the session's own statement: the main
  session's text, edits, or command output, not a helper's record, a test run, or a
  temp or scratch path. Of those, the last block before the first edit to the work
  wins, else the first after it.
- With a PR given, `pg-ready` marks the evidence that concerns that PR (`IN PR`,
  `pr_scope`) and judges the PR's work only. Proof, a user check, or a supported
  claim that rests only on other work in the session doesn't count for the PR, and
  the judge names the other work in `other_work`.
- `pg-ready` finds an Intent block that a command printed, in the session or a
  helper, and records `intent_source: tool_output`. The last filled block on the
  record wins, whatever wrote it. A command that only reads something back (a file
  viewer, `gh pr view`, `git show`) doesn't count, so printing an old PR body can't
  pass for this session's intent.
- **The judge asks what enforces each rule.** For a change that adds or changes a
  rule, the judge lists it with what enforces it (`code`, `instruction`, or
  `nothing`) and the simplest bypass. A rule that no code enforces gets a gap in
  plain words, and code makes that gap defeat the change's claim when the goal or a
  claim says the rule always, never, or every time holds. `code` without evidence
  reads as `instruction`. The list is in the verdict, the signal, and the receipt.
- **Code checks the Intent block, not the session's word.** The facts gain
  `intent_timing` (`before_work`, `after_work`, `no_work_seen`, or `none`) with
  where the block and the first edit to a file under work appear, by the session or
  a helper. A block written after the work started reads as `Confirmed: assumed`
  and adds a `fit` gap. `Confirmed: yes` counts only when a person's message follows
  the block; a block only in the PR text reads as `assumed`. When the PR's block
  and the session's differ in Goal or Target, `intent_mismatch` records both and a
  `fit` gap quotes them. The verified state shows in the prompt, the signal, and
  the receipt, and the `/intent` skill says to write the block before the first
  edit.
- **Every verdict pins the user check.** The judge reports `user_check`: what a
  person using the change expects, what was actually run, whether they match
  (`yes`, `partly`, or `no`), and the run that's missing. When they don't match
  and the judge lists no such gap, code adds a proof gap that says all three in
  plain words. A `yes` with proof below the level the kind needs reads as
  `partly`. The user check is in the verdict, the signal, and the receipt, and the
  `/intent` and `/repro-test` skills say how it's read.
- `pg-ready` no longer tells the judge that a helper's returned report is
  narration, no longer lists helpers whose record wasn't found in the prompt, and
  no longer says that a check that doesn't name a suite can't support a claim.
  Those lines made the judge mark claims unverified that it used to accept. A
  helper's own run output and a named, successful check still count as evidence,
  and a claim the judge lists twice counts once, in its worst state.
- **A known hole in the fix goes to a person.** For each gap that defeats the
  change's claim, the judge reports `decision` (`none`, `declined`, or `accepted`),
  `decision_reason`, and `decision_evidence`. `none` blocks as `defeating_gap`, and
  the step now says to fix it or say in the PR why it's left. `declined` adds the
  `hole_needs_person` blocker and a question that code writes from the gap and the
  reason; the status is `needs_you` once nothing the agent can clear is left. An
  `accepted` hole doesn't block as a hole; it must be written in the Gaps block
  with `Accepted: <who>, <date>.` before `Revisit:`. `pg-gaps list` and `digest`
  show accepted gaps, and `/defer` says how to record one.
- `pg-ready --gaps-block` prints a Gaps block with a stable id per gap, ready to paste
  into the PR. Nothing writes to a PR for you.
- **`pg-gaps`, so gaps stop getting lost.** It reads Gaps blocks back from merged PRs:
  `list` shows open or closed gaps oldest first, `digest` counts open gaps by kind and
  age, and `parse` reads a block from a file. A gap closes when its line is checked or
  a later PR carries a close line for its id.
- `--as-of <time>` judges a PR as it stood at a past moment: commits, reviews,
  comments, check runs, and the diff as of that time, with the merge state treated as
  unknown rather than as a conflict.
- `/defer` refuses to defer an item that means the change doesn't do what it says,
  and adds a deferred item to the PR's Gaps block when there's a PR.
- **A stated intent, written before the work.** The new `/intent` skill writes an
  Intent block (goal, smallest change, out of scope, target, confirmed) into the first
  reply and the PR text, and `pg-ready --intent-template` prints an empty one.
  `pg-ready` reads the block from the PR body or the transcript, shows it to the judge,
  and the judge rates fit against it. A PR with no block anywhere gets a text-only
  `fit` gap that asks for one.

## [0.3.2] - 2026-11-07

### Fixed

- **An honest retraction got blocked a second time.** After a block, the judge
  saw the blocked claim in the trace and blocked the agent's correction too. The
  judge now rules on the final summary only, and a summary that retracts an
  earlier claim passes.
- **An empty `last_assistant_message` judged a stale claim.** The gate fell back to
  the transcript, whose last text can belong to an earlier turn. A present but
  empty field now means there's nothing to judge.
- **A judge timeout could lose the verdict.** If the judge exited just as its
  timeout fired, killing its process group raised an error. The gate now ignores
  that error and passes.

### Changed

- The README's judge check now runs the exact default command, and the docs warn
  that the default judge skips `settings.json`, so a sign-in set up only there
  can't reach it.
- The Stop gate diagram and its alt text show the claim coming from
  `last_assistant_message`.
- Tests now check every isolation flag of the default judge, check that a judge
  timeout kills the judge's child processes, and ignore a stray `PROOFGATE_JUDGE`
  in the developer's shell.

## [0.3.1] - 2026-11-07

### Fixed

- **The Stop gate never blocked on Claude Code 2.1.319.** Three faults stacked:
  - The gate read the claim only from `transcript_path`. Claude Code runs the Stop
    hook before the turn's final message reaches that file, so the gate never saw
    the claim. The gate now judges the hook input's `last_assistant_message` and
    falls back to the transcript when that field is absent.
  - The default judge, `claude --bare -p --model haiku`, reads only
    `ANTHROPIC_API_KEY`. On an OAuth sign-in it answers "Not logged in", so every
    turn passed. The default now drops `--bare` and loads no settings, plugins, MCP
    servers, slash commands, or tools. The gate sets `PROOFGATE_JUDGE=1` for the
    judge and does nothing when it sees that variable, so the judge can't trigger
    the gate again.
  - The judge could run for 45 seconds, but the Stop hook had 15. The Stop hook now
    has 60 seconds. On a judge timeout the gate kills the judge's process group and
    passes, as it does on any judge error.

## [0.3.0] - 2026-06-19

### Changed

- **The Stop gate is now a single LLM judge that reads the session transcript —
  the mechanical claim tiers are gone.** The previous gate classified evidence
  into a lossy ledger (command *heads* → kinds like `test_run`) and the judge
  reasoned over that digest, never the real output. So an honest "specs green"
  backed by `4 passed (48.6s)` in a Playwright run's output was blocked because
  no `test_run` head was recorded — the judge was never shown the output the
  gate had already parsed. The gate now renders the turn's tool calls **and
  their real outputs** (plus the final summary) and hands that transcript to the
  model, which decides whether the summary's external-effect claims (pushed/
  merged, sent/posted, tests-pass, deployed) are supported by what actually
  happened. Reporting a fact verified via `gh` passes; a bare unsupported
  "merged" blocks. The durable ledger is passed only as a backstop for a
  transcript truncated by compaction. **Removed** the `checkable_claim`,
  `promissory`, `ship_state`, `red_green`, and `vacuous_test` tiers and all
  their regexes/git/receipt plumbing; `config.json` now has a single gate switch
  (`gates.llm_judge`, default on; set false to disable). Still fails open on any
  model/parse error, caps at 2 blocks/turn, and honours `UNVERIFIED:`.
  `bin/prove` / `bin/prove-cov` and the session ledger remain (skill-facing and
  as the compaction backstop), but the gate no longer consumes receipts
  mechanically.

## [0.2.1] - 2026-06-19

### Fixed

- **Uninstalling proofgate did not stop its hooks.** A directory-source
  marketplace registration (`/plugin marketplace add <local-path>`, recorded in
  `extraKnownMarketplaces` + `known_marketplaces.json`) keeps Claude Code loading
  this plugin's `hooks/hooks.json` even with **no** `enabledPlugins` entry,
  because a marketplace plugin's `defaultEnabled` defaults to **true** — "starts
  enabled when the user has no explicit enabled/disabled setting." So a plugin
  that looked uninstalled (absent from `enabledPlugins`, cache orphaned) still
  fired its `Stop`/`PreToolUse`/`PostToolUse` hooks straight from the registered
  directory. The marketplace manifest now sets `"defaultEnabled": false`, so a
  bare directory registration no longer auto-enables the plugin; it must be
  enabled explicitly. The **uninstall contract** is now documented (README):
  `/plugin uninstall` alone is not enough for a directory-source install — you
  must also `/plugin marketplace remove proofgate`.

## [0.2.0] - 2026-06-18

### Added

- **verify-gate `vacuous_test` tier** (`Stop` hook, **off by default**): catches
  failure mode 7 (vacuous green / mocked end-to-end). A *strong* claim
  ("validated end-to-end", "exercised the real code path") made after editing a
  production file must be backed by real-path evidence — an e2e/browser runner
  (`playwright`, `cypress`) that ran after the edit, or a `prove-cov` coverage
  receipt covering an edited production file (matched by path-suffix, not bare
  basename). A unit-test pass, an informational no-op (`playwright --version`),
  and a send-class command do not clear it. The strong-claim trigger is a
  precision tripwire on validation-verb phrasing (low recall by design);
  measured benign fire-rate 0% on a 53-line corpus that includes the
  affirmative phrasings an earlier broader draft fired on. Gated by
  `config.json` `gates.vacuous_test`.
- **`bin/prove-cov`**: coverage-receipt variant of `bin/prove`. Runs the command
  under coverage.py and records which named files actually executed lines
  (`covered` field on the receipt), so the gate can distinguish a real-path run
  from a mocked unit pass.
- **`e2e_run` command class** in the head parser for real-path runners
  (`playwright`, `cypress`, `pnpm e2e`, `npm run test:e2e`, ...).
- Failure mode 7 (vacuous green) added to the field guide, with its honest
  residual stated: coverage proves a line ran, not that it ran un-mocked.

### Changed

- **The Stop gate now leads with an LLM judge instead of keyword tiers.** The
  `checkable_claim` / `promissory` tiers matched bare words ("merged", "pushed",
  "I'll next…") against mechanical state, which mis-fired on turns that took no
  such action (most turns) and on legitimate cross-turn summaries. A new
  `llm_judge` tier (default ON) sends the final summary **plus the session
  evidence** (durable-ledger actions, command classes, git upstream state) to a
  small model (`claude --bare -p --model haiku` by default, override via
  `llm_judge_cmd`) and asks for a `PASS` / `BLOCK <reason>` verdict. It is told
  most turns legitimately take no action and to default to PASS. `checkable_claim`
  and `promissory` now default OFF (the judge subsumes them); the deterministic
  `ship_state` / `red_green` / `deferral` ledger checks stay on. **Fails open** on
  any model or parse error — a flaky judge never wedges the session. To run the
  pure-deterministic gate with no model calls, set `llm_judge: false` and flip the
  keyword tiers back on.
- **scope-budget thresholds are now configurable and the default is raised.** The
  hard-coded `(12, 30, 60)` first threshold fired on ordinary focused work — a
  37-file coverage PR tripped it on nearly every edit. The default is now
  `[50, 150]`, and the thresholds are settable via the `PROOFGATE_SCOPE_BUDGET`
  env var (`"50,150"`, a single int, or `off`/`0` to disable) or a `scope_budget`
  key in `config.json` (a list, a single int, `false`, or
  `{"enabled": false}` / `{"thresholds": [...]}`). Env overrides config; bad
  values fall through to the next source. The gate still fires once per threshold
  per session and stays silent in non-git directories.

### Fixed

- **Stop gate's `red_green` tier re-flagged files already proven green in earlier
  turns.** The tier collapsed every test edit to a single global max-edit
  timestamp, so a coverage session that proved 36 test files green across many
  turns, then touched one more test file once without re-running it, had **all**
  37 re-blocked as "never proven green" — the same cross-turn false-positive
  class the `checkable_claim` fix addressed, on the one tier that still ran by
  default after the LLM judge passes. It now evaluates **per file**: a green run
  or `prove` receipt clears every test file edited at or before it, and only a
  file whose last edit post-dates the most recent green proof blocks. Added
  regression tests (per-file isolation + cross-turn green clearing) with a
  mutation probe against the old global-max logic.

- **Gatekeeper missed git subcommand rules under `git <global-opts> <subcommand>`.**
  `git`'s global options (`-c name=value`, `-C path`, `--git-dir=…`) sit between
  `git` and the subcommand; combined with the 4-token head window they pushed the
  subcommand out of the matched head entirely, so `git -c user.email=… commit
  --no-verify` (and the same shape for `push --force` / `reset --hard`) slipped
  past silently. Head extraction now strips git's leading global options so the
  real subcommand surfaces. Repairs all three git rules at once; added regression
  tests for the `-c`/`-C`/`--git-dir`/`--work-tree` forms plus benign-subcommand
  controls.
- **Stop gate blocked legitimate summaries after context compaction.** The
  `checkable_claim` tier built its `session_classes` only from the live transcript,
  which compaction truncates — so a `push` / `send` / `git_commit` that ran in an
  earlier turn vanished, and a final summary restating it ("pushed", "posted",
  "merged") read as unverified and was blocked. The PostToolUse recorder already
  persists those kinds to the session ledger (which survives compaction), but the
  Stop gate didn't consult it. Now folds the ledger's recorded kinds
  (`push` / `send` / `git_commit` / `test_run`) into `session_classes`, so a
  cross-turn action verifies the claim. Added regression tests for the
  ledger-backed push and send cases.

## [0.1.0] - 2026-06-11

Initial release.

### Added

- **verify-gate** (`Stop` hook): checkable-claim cross-referencing — pushed → git
  state, sent → send-class command receipt, edited tests → recorded post-edit green
  run or `prove` receipt. Also blocks promissory endings and deferral language with
  no artifact. Optional LLM-judge tier, off by default; tiers toggleable in
  `config.json`.
- **gatekeeper** (`PreToolUse` hook): command-head parsing per pipeline segment with
  six-column TSV rule matching (deny/ask/require-token) and a single user overlay at
  `$CLAUDE_PLUGIN_DATA/rules.local.tsv`.
- **pg-grant**: TTY-gated, time-boxed, single-use override tokens for
  `require-token` rules.
- **injectors**: turn-context (`UserPromptSubmit`: timestamp + register card on every
  prompt; authority card on direct-order prompts, reconcile card on pushback),
  notify-throttle (`PreToolUse` Bash: one notification per window), scope-budget and
  agent-file-lint (`PostToolUse` Edit|Write).
- **Skills**: `/codify`, `/defer`, `/repro-test`, `/reliability-audit` (local-only
  transcript mining and rule measurement).
- Hook state in the plugin data directory; every hook fails open.
- Docs: README, failure-modes field guide, architecture reference.
