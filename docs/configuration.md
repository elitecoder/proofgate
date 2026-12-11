# Configuration and uninstall

This page is the full reference for tuning proofgate, turning parts of it off, and
removing it cleanly. For the file layout and schemas behind it, see
[architecture.md](architecture.md).

## Where settings live

proofgate reads one optional file, `config.json`, in the plugin's data directory.
Claude Code exposes that directory to hooks as `$CLAUDE_PLUGIN_DATA`, and anything
in it survives plugin updates.

```json
{
  "gates": {
    "llm_judge": true
  },
  "llm_judge_cmd": "claude -p --model haiku --setting-sources '' --strict-mcp-config --no-session-persistence --disable-slash-commands --tools ''",
  "ready_judge_cmd": "claude -p --model opus --setting-sources '' --strict-mcp-config --no-session-persistence --disable-slash-commands --tools ''",
  "ready_gate": "off",
  "notify_heads": ["notify-send", "terminal-notifier"],
  "notify_window_seconds": 300,
  "scope_budget": [50, 150]
}
```

Every key is optional. Unknown keys are ignored, so a config written for an older
release still loads.

## The Stop gate (verify-gate)

The Stop gate is an LLM judge, and `gates.llm_judge` is its only switch. It's on by
default; set it to `false` to turn the gate off entirely.

The gate, and the ready step below, run only when the session's work is headed for a
pull request: the session's record, or one of its helpers' records, shows an edit
inside a git checkout, or a Bash call to `git commit`, `git push`, `gh pr create`, or
`gh pr merge`. A command that only mentions one doesn't count. Any other session,
such as a background `claude -p` call, a chat, or an ops session that only reads, runs
commands, or calls APIs, stops without a model, `git`, or `gh` call. So the gate
doesn't check a claim in a session that never edits a checkout or commits, pushes,
opens, or merges.

When the agent tries to end a turn, the gate renders the session transcript: every
tool call and its real output (a test runner's `4 passed`, a `git push`'s output,
edits), in order, together with the final summary. It asks the model whether the
summary asserts a specific external-effect action that the transcript doesn't
support. Only four kinds of claims can block:

- pushed, merged, or shipped a branch or PR
- sent, posted, or delivered a message
- tests pass, the suite is green, or e2e passed
- deployed or released to an environment

Everything else passes: local edits, analysis, plans, questions, hedged statements,
and reports of a fact the agent verified some other way, such as reading a PR's
merged state with `gh`. Because the judge reads the actual output rather than a
classified log, an honest "specs green" backed by passing test output goes through.

Other behavior to know:

- **Model.** `llm_judge_cmd` is the shell command the gate pipes its prompt into.
  The default runs haiku with your normal Claude Code sign-in and loads no
  settings, plugins, MCP servers, slash commands, or tools:
  `claude -p --model haiku --setting-sources '' --strict-mcp-config --no-session-persistence --disable-slash-commands --tools ''`.
  Don't use `--bare`: it reads only `ANTHROPIC_API_KEY`, so on an OAuth sign-in it
  answers "Not logged in" and the gate passes every turn. The default skips every
  `settings.json`, so if your sign-in comes only from there (an `apiKeyHelper`, or
  provider variables such as Bedrock or Vertex ones in its `env` block), the judge
  can't sign in. Export those variables in your shell, or set `llm_judge_cmd` to a
  command that passes your settings file with `--settings`. The gate reads the last
  non-empty line of the command's output and blocks only if it starts with `BLOCK`.
- **Claim source.** The gate judges the hook input's `last_assistant_message`.
  Claude Code runs the Stop hook before the turn's final message reaches the
  transcript file, so the transcript supplies only the trace. If the hook input
  has no `last_assistant_message`, the gate falls back to the transcript's last
  assistant text. If the field is present but empty, the gate judges nothing.
  The judge rules on the final summary only, so a summary that retracts an earlier
  blocked claim passes.
- **No recursion.** The gate runs the judge with `PROOFGATE_JUDGE=1` set, and the
  gate does nothing when it sees that variable. A judge command that loads
  proofgate can't start a second judge.
- **Fails open.** If the command errors, prints something unparseable, or runs
  past 45 seconds, the gate passes. On a timeout the gate kills the judge's whole
  process group. `hooks/hooks.json` gives the Stop hook 60 seconds, so the judge
  timeout always fires first. Before you rely on the gate, confirm the judge
  command answers in your shell; if it can't, the gate silently passes every turn.
- **Loop cap.** The gate blocks at most twice per turn, then lets the stop through.
- **Escape hatch.** A final message that contains `UNVERIFIED` is never sent to the
  judge.
- **Compaction backstop.** The session ledger (the kinds `push`, `send`,
  `git_commit`, and `test_run` recorded after each command) goes to the judge too,
  so an action from a turn that compaction trimmed out of the transcript still
  counts. The ledger never decides a verdict on its own.

## The ready check (pg-ready)

`pg-ready` is a command you run yourself, and the `Stop` hook runs it too when you set
`ready_gate`:

- `off` (the default): the hook doesn't run it, and behaves as it always has.
- `watch`: at each stop where something that can change the verdict changed, the
  hook starts the judge in the background and returns at once. The judge writes a
  record under `ready/` in the data directory when it's done. It never keeps the
  session going.
- `on`: the hook judges before the session stops, and when the work isn't done and
  the rest is the agent's to do, it sends the session back with the next step, at
  most 6 times a session. It doesn't send back a turn that's a conversation, such
  as a question and its answer.

Run `pg-ready --status` to see the latest record for each session.

See [the ready step](architecture.md#the-ready-step-in-the-stop-hook) for how it
finds the PR, the caps, and the record's schema. `ready_judge_cmd` is the
shell command it pipes its prompt into. The `--judge-cmd` flag wins over this key,
and with neither set, the check uses the default shown above: opus with your
normal sign-in and no settings, plugins, MCP servers, slash commands, or tools. The
same `settings.json` sign-in caveat as the Stop gate applies. Unlike the Stop gate,
the ready check never passes on a judge failure: an error, a timeout after 240
seconds, or a reply with no valid JSON verdict exits `2`. The judge only reports gaps
and claims; code decides the status, so a model that holds work back can't block it
on its own. `--gaps-block` prints the Gaps block to paste into the pull request, and
`pg-gaps` reads those blocks back from merged pull requests. Neither has a
`config.json` key.

To change how much session evidence the judge sees, pass `--max-chars N`. The
default is 400,000 characters, about 180,000 tokens for the default opus judge,
which has a 1,000,000-token window. A smaller budget costs less per run; over the
budget, the check keeps first the items that carry the pull request's own numbers,
commit ids, paths, test names, and quoted text, and it tells the judge which items
it left out. The PR body, reviews, inline review comments, and check text have fixed
limits; see the [ready check](architecture.md#ready-check). There's no `config.json`
key for the budget.

The check reads the records of the session's helpers from the `subagents` folder
beside the transcript. To read them from another folder, pass `--helpers-dir <dir>`.
There's no `config.json` key for it.

To hold the check to your standing rules, such as which branch to target or how to
test, keep them in plain-text files and pass each with `--rules <file>`. The judge
treats a broken rule as a failed check. There's no `config.json` key for rules
files.

To judge a pull request as it stood at a past moment, such as when you replay an old
session, pass `--as-of <ISO 8601 time>` with `--pr`. The check reads the PR's commits,
reviews, comments, check runs, diff, body, and title as of that time through `gh`,
and treats the merge state as unknown. When the body or title at that time can't be
recovered, the check uses today's text and says so in the facts and the prompt. See the
[ready check](architecture.md#ready-check) for what it checks, including the
`analysis` kind, which paths count as production files, and how it shows the judge
the change itself.

## The command gatekeeper

The gatekeeper is configured through rules files, not `config.json`. It loads the
shipped `rules/defaults.tsv` first, then your overlay at
`$CLAUDE_PLUGIN_DATA/rules.local.tsv`. Updates never touch the overlay.

- To add a rule, add a row to `rules.local.tsv`.
- To replace a shipped rule, add a row with the same `id`.
- To disable a shipped rule, add a row with its `id` and a pattern that never
  matches, such as `(?!)`.

Malformed rows are skipped without a warning, so self-test every rule you write. The
`/codify` skill does this for you: it pipes a must-catch command and a near-miss
through the live gatekeeper and shows you both results. The
[rules.tsv schema](architecture.md#rulestsv-schema) and the
[measure-before-enable workflow](architecture.md#writing-and-measuring-a-custom-rule)
cover the details.

The shipped rules:

| Rule id | Fires on | Action |
|---|---|---|
| `rm-rf-outside-cwd` | `rm` with recursive and force flags, when a path resolves outside the working directory and temp dirs | deny |
| `git-discard-dirty` | `git reset --hard` or `git clean -f` in a repo with uncommitted changes | require-token |
| `git-push-force` | `git push --force`, `-f`, or a `+refspec`, unless `--force-with-lease` is present | deny |
| `git-commit-no-verify` | `git commit --no-verify` | ask |
| `chmod-777` | recursive `chmod` to `777` | ask |

`defaults.tsv` also carries two commented-out example rules you can copy into your
overlay: a repo-scoped "merge through the bot" rule and a terminal-workspace
teardown rule.

### Override tokens

A `require-token` rule denies the command unless a fresh token exists. A human mints
one with `pg-grant <rule-id>`; the deny message prints the exact command, including
the data directory and the path to `bin/pg-grant`. Tokens:

- can only be minted from a real terminal, because `pg-grant` refuses to run when
  stdin isn't a TTY
- expire after 15 minutes
- are consumed by the first command they let through

## Notification throttle

`notify-throttle` denies a second notification command within one window per
session and tells the agent to buffer updates into one rollup.

- `notify_heads` lists the commands that count as notifications. The defaults are
  `notify-send`, `osascript -e display notification`, and `terminal-notifier`. A
  custom list replaces the defaults entirely.
- `notify_window_seconds` sets the window. The default is 300 seconds.
- A command containing `ACTION:` always goes through, for alerts the user must act
  on now.

## Scope budget

`scope-budget` counts dirty and untracked files in the current git repo after each
edit. The first time the count crosses each threshold in a session, it blocks once
and asks the agent for a one-line scope inventory before editing further. Outside a
git repo it stays silent.

Settings, highest precedence first:

1. The `PROOFGATE_SCOPE_BUDGET` environment variable: comma-separated integers
   (`"50,150"`), a single integer (`"80"`), or `off`, `none`, or `0` to disable.
2. The `scope_budget` key in `config.json`: a list (`[50, 150]`), a single integer,
   `false`, `{"enabled": false}`, or `{"thresholds": [50, 150]}`.
3. The default, `[50, 150]`.

A value that doesn't parse falls through to the next source.

## Prompt injectors without switches

`turn-context` and `agent-file-lint` have no config switches in this release. To
turn one off, remove its entry from `hooks/hooks.json` in your checkout.

- `turn-context` adds a UTC timestamp and a four-line register card to every prompt.
  Prompts with direct-order phrasing ("just do it", "stop asking") also get an
  authority card; pushback phrasing ("are you sure", "that's wrong") gets a
  reconcile card.
- `agent-file-lint` checks text added to `CLAUDE.md`, `AGENTS.md`, `SKILL.md`,
  `*-runner.md`, and files under `.claude/` or `prompts/` directories. It bounces
  rationale markers ("because", "rationale", "for posterity", "why we",
  "background:") and lines over 250 characters, outside fenced code blocks.

## Fail-open guarantee

Every hook fails open. Any internal error exits without output, and the session
carries on as if proofgate weren't installed. The only deliberate non-zero exit is
`agent-file-lint`'s exit 2, which is feedback to the agent, not a wedge. The ready
step in the `Stop` hook follows the same rule: any error lets the session stop, and
its record carries the error. A broken
safety layer must never be the reason a command can't run or a session can't stop.

## Uninstall

```
/plugin uninstall proofgate@proofgate
/plugin marketplace remove proofgate
```

Run both commands. If you added proofgate from a local clone
(`/plugin marketplace add ~/proofgate`), the marketplace registration alone is enough
to keep the hooks loading. Claude Code auto-enables a registered marketplace plugin
when there's no explicit `enabledPlugins` entry for it, because a plugin's
`defaultEnabled` defaults to `true`.

proofgate ships `"defaultEnabled": false` in its marketplace manifest so a bare
directory registration no longer auto-enables it, but a registration left over from
before release 0.2.1 still resolves to enabled. Removing the marketplace, which
clears its `extraKnownMarketplaces` entry, is what actually stops the hooks. A GitHub
install (`/plugin marketplace add elitecoder/proofgate`) behaves the same way.

To keep proofgate registered but turned off, set
`"enabledPlugins": {"proofgate@proofgate": false}`. An explicit `false` always wins
over the marketplace default.

### Clean up local state

If you want a clean slate, delete the data directories. Hooks write under
`$CLAUDE_PLUGIN_DATA`, and two fallbacks hold state written outside hook context:

- `~/.claude/proofgate` holds `pg-grant` tokens and local rules when
  `$CLAUDE_PLUGIN_DATA` is unset.
- `~/.local/share/proofgate` holds `prove` receipts. `prove` runs inside the agent's
  Bash tool, where `$CLAUDE_PLUGIN_DATA` isn't exported.

`/defer` output (DEFERRALS.md lines and GitHub issues) is work product in your repos,
not plugin state, so uninstalling leaves it in place.
