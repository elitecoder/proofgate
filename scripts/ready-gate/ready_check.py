#!/usr/bin/env python3
"""proofgate ready check: is this work merge-ready, and if not, what is the
ONE next step?

A standalone command, not a hook. It collects evidence from a session
transcript (and optionally a pull request and artifact directories), computes
mechanical facts in code, asks a judge model for a verdict, and then applies a
mechanical floor: code can downgrade a "ready" verdict, the model can never
talk the code into one.

Exit codes: 0 ready, 1 not_yet, 3 needs_you, 2 error. An error is never ready.
"""
import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(_HERE), "verify-gate"))
import pg_common as pg  # noqa: E402
from stop_gate import _clip, _result_text  # noqa: E402

DEFAULT_JUDGE_CMD = ("claude -p --model opus --setting-sources '' "
                     "--strict-mcp-config --no-session-persistence "
                     "--disable-slash-commands --tools ''")
JUDGE_ENV_GUARD = "PROOFGATE_JUDGE"
JUDGE_TIMEOUT_S = 240
GH_TIMEOUT_S = 60

DEFAULT_MAX_CHARS = 150000
TASK_CHARS = 3000
CMD_CHARS = 400
OUTPUT_CHARS = 1500
AGENT_CHARS = 2500
LAST_MSG_CHARS = 3000
PR_BODY_CHARS = 12000
PR_NOTE_CHARS = 1500
ARTIFACT_TAIL_CHARS = 6000
ARTIFACT_MD_FILES = 5

EXIT = {"ready": 0, "not_yet": 1, "needs_you": 3, "error": 2}
STATUSES = ("ready", "not_yet", "needs_you")
KINDS = ("bug_fix", "feature", "tool_change", "refactor", "tests_only", "docs",
         "analysis")
NO_PROOF_KINDS = {"refactor", "tests_only", "docs", "analysis"}
SKIP_PROOF_KINDS = {"tests_only", "docs", "analysis"}
RULES_FILE_CHARS = 12000
CHANGE_CHARS = 40000
EDIT_STR_CHARS = 600
WRITE_HEAD_CHARS = 800
MAX_REVIEWS_SEEN = 30
MAX_RUNS_SEEN = 40
_REVIEW_WORD_RE = re.compile(r"review|adversar|audit|critic", re.I)
RULES_TOTAL_CHARS = 30000
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
AGENT_TOOLS = {"Agent", "Task"}
PR_FIELDS = ("title,body,commits,files,statusCheckRollup,reviewDecision,"
             "mergeStateStatus,mergeable,headRefOid,headRefName,baseRefName,isDraft,url,"
             "reviews,comments")

_NOT_A_USER_PROMPT = ("<task-notification", "<command-", "<local-command",
                      "<system-reminder", "<bash-", "[Request interrupted",
                      "Caveat:")
_NOTIFY_ID_RE = re.compile(r"<tool-use-id>\s*([^<\s]+)\s*</tool-use-id>")
_NOTIFY_RESULT_RE = re.compile(r"<result>(.*?)</result>", re.S)
_NOTIFY_STATUS_RE = re.compile(r"<status>\s*([^<]+?)\s*</status>")


class InputError(Exception):
    pass


# --- time -------------------------------------------------------------------

def to_epoch(ts):
    if not isinstance(ts, str) or not ts.strip():
        return None
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.timestamp()


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


# --- transcript -------------------------------------------------------------

def _user_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result"
               for b in content):
            return ""
        return "\n".join(str(b.get("text") or "") for b in content
                         if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _is_real_prompt(obj, text):
    if obj.get("isMeta") or obj.get("isSidechain") or obj.get("isCompactSummary"):
        return False
    if obj.get("promptSource") == "system":
        return False
    t = text.strip()
    return bool(t) and not t.startswith(_NOT_A_USER_PROMPT)


def parse_transcript(path):
    """Read a session transcript into ordered evidence.

    Returns {"task", "items", "edits", "assistant"}. Items are the numbered
    Bash and agent calls; edits are file paths only.
    """
    try:
        f = open(path, encoding="utf-8", errors="replace")
    except OSError as e:
        raise InputError("cannot read transcript %s: %s" % (path, e))
    task, items, edits, assistant, changes = [], [], [], [], []
    by_tool_id = {}
    with f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict) or obj.get("isSidechain"):
                continue
            ts = obj.get("timestamp") if isinstance(obj.get("timestamp"), str) else None
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            content = msg.get("content")
            kind = obj.get("type")
            if kind == "assistant":
                _read_assistant(msg, content, ts, items, edits, assistant,
                                by_tool_id, changes)
            elif kind == "user":
                _read_user(obj, content, ts, task, by_tool_id)
    return {"task": task, "items": items, "edits": edits,
            "assistant": assistant, "changes": changes}


def _read_assistant(msg, content, ts, items, edits, assistant, by_tool_id,
                    changes):
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return
    texts = []
    for b in content:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text" and str(b.get("text") or "").strip():
            texts.append(str(b.get("text")))
        elif b.get("type") == "tool_use":
            name = b.get("name") or ""
            ti = b.get("input") if isinstance(b.get("input"), dict) else {}
            if name == "Bash":
                item = {"kind": "bash", "command": str(ti.get("command") or "")}
            elif name in AGENT_TOOLS:
                item = {"kind": "agent",
                        "command": str(ti.get("description") or ""),
                        "agent_type": str(ti.get("subagent_type") or ""),
                        "agent_name": str(ti.get("name") or "")}
            elif name in EDIT_TOOLS:
                p = ti.get("file_path") or ti.get("notebook_path") or ti.get("path")
                if p:
                    edits.append({"path": str(p), "ts": ts, "epoch": to_epoch(ts)})
                    changes.append(_change_of(name, str(p), ti, ts))
                continue
            else:
                continue
            item.update({"id": "E%d" % (len(items) + 1), "ts": ts,
                         "epoch": to_epoch(ts), "ok": None, "output": "",
                         "tool_use_id": b.get("id")})
            items.append(item)
            if b.get("id"):
                by_tool_id[b.get("id")] = item
    if texts:
        joined = "\n".join(texts)
        mid = msg.get("id")
        if assistant and mid and assistant[-1].get("mid") == mid:
            assistant[-1]["text"] += "\n" + joined
        else:
            assistant.append({"ts": ts, "text": joined, "mid": mid})


def _read_user(obj, content, ts, task, by_tool_id):
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                item = by_tool_id.get(b.get("tool_use_id"))
                if item is not None:
                    item["ok"] = not b.get("is_error", False)
                    item["output"] = _result_text(b.get("content"))
    if isinstance(content, str) and content.lstrip().startswith("<task-notification"):
        _read_notification(content, ts, by_tool_id)
        return
    text = _user_text(content)
    if len(task) < 2 and _is_real_prompt(obj, text):
        task.append({"ts": ts, "text": text})


def _read_notification(content, ts, by_tool_id):
    """A background agent or command reports its result later, in a
    task-notification; attach it to the call that launched it."""
    m = _NOTIFY_ID_RE.search(content)
    item = by_tool_id.get(m.group(1)) if m else None
    if item is None:
        return
    r = _NOTIFY_RESULT_RE.search(content)
    s = _NOTIFY_STATUS_RE.search(content)
    status = s.group(1).strip().lower() if s else ""
    text = r.group(1).strip() if r else ""
    if text:
        item["output"] = (item["output"] + "\n" if item["output"] else "") + text
    if status in ("failed", "error", "killed"):
        item["ok"] = False
    item["finished_ts"] = ts


# --- run-like commands --------------------------------------------------------

RUN_CLASSES = {"test_run", "e2e_run", "push", "git_commit", "send"}
RUN_HEADS = {"prove", "prove-cov", "pg-ready", "playwright", "cypress", "curl"}
SCRIPT_HEADS = {"sh", "bash", "zsh", "node", "deno", "ruby", "perl",
                "python", "python3"}
SCRIPT_FILE_RE = re.compile(r"\.(?:sh|py|js|mjs|cjs|ts|rb|pl)$")
PKG_RUN = {"npm": {"run", "test", "exec"}, "pnpm": {"run", "test", "exec", "e2e"},
           "yarn": {"run", "test", "e2e"}, "bun": {"run", "test"},
           "uv": {"run"}, "go": {"run", "test"}, "cargo": {"run", "test"}}


def _raw_heads(cmd):
    """Like pg.parse_heads but keeps the raw head token (with its path)."""
    out = []
    for seg in pg.segments(cmd):
        for head, rest in pg.parse_heads(seg):
            toks = seg.split()
            raw = next((t for t in toks if os.path.basename(t) == head), head)
            out.append((head, raw, rest))
    return out


def is_run_like(cmd):
    if pg.bash_classes(cmd) & RUN_CLASSES:
        return True
    for head, raw, rest in _raw_heads(cmd):
        if head in RUN_HEADS:
            return True
        sub = pg._sub_tokens(head, rest)[0]
        if head == "gh" and sub == "pr":
            return True
        if head == "npx" or (head in ("make", "just") and sub):
            return True
        if sub in PKG_RUN.get(head, ()):
            return True
        if "/" in raw or SCRIPT_FILE_RE.search(raw):
            return True
        if head in SCRIPT_HEADS and any(
                SCRIPT_FILE_RE.search(t) for t in rest if not t.startswith("-")):
            return True
    return False


# --- rendering and budget -----------------------------------------------------

def _stamp(ts):
    return ts or "(no timestamp)"


def render_item(it):
    mark = {True: "ok", False: "error", None: "no result recorded"}[it["ok"]]
    if it["kind"] == "bash":
        head = "[%s] %s BASH [%s]: %s" % (it["id"], _stamp(it["ts"]), mark,
                                          _clip(it["command"], CMD_CHARS))
        body = _clip(it["output"], OUTPUT_CHARS)
        label = "OUTPUT"
    else:
        head = "[%s] %s AGENT [%s]: %s" % (it["id"], _stamp(it["ts"]), mark,
                                           _clip(it["command"], CMD_CHARS))
        body = _clip(it["output"], AGENT_CHARS)
        label = "RETURNED"
    if not body:
        return head + "\n  %s: (empty)" % label
    return head + "\n  %s:\n" % label + "\n".join(
        "    " + l for l in body.splitlines())


def render_task(task):
    if not task:
        return "(no user message found in the transcript)"
    return "\n\n".join("[%s] USER:\n%s" % (_stamp(t["ts"]),
                                           _clip(t["text"], TASK_CHARS))
                       for t in task)


def render_last(assistant):
    last = assistant[-3:]
    if not last:
        return "(no assistant text found in the transcript)"
    return "\n\n".join("[%s] ASSISTANT:\n%s" % (_stamp(a["ts"]),
                                                _clip(a["text"], LAST_MSG_CHARS))
                       for a in last)


def render_edits(edits):
    if not edits:
        return "FILES EDITED: none recorded"
    latest = {}
    for e in edits:
        latest[e["path"]] = e["ts"]
    lines = ["FILES EDITED (path, last edit time):"]
    for p, ts in latest.items():
        lines.append("  %s  %s" % (p, _stamp(ts)))
    return "\n".join(lines)


def pr_terms(pr_url, pr):
    """Strings whose mention ties an evidence item to the pull request."""
    terms = []
    m = re.search(r"pull/(\d+)", pr_url or "")
    if m:
        terms.append("pull/" + m.group(1))
    if pr:
        if pr.get("headRefName"):
            terms.append(str(pr["headRefName"]))
        for f in pr.get("files") or []:
            base = os.path.basename(str((f or {}).get("path") or "")) \
                if isinstance(f, dict) else ""
            if len(base) >= 8:
                terms.append(base)
    return list(dict.fromkeys(terms))


def mentions_pr(it, terms):
    text = it["command"] + "\n" + it["output"]
    return any(t in text for t in terms)


def select_items(items, fixed_chars, max_chars, terms=()):
    """Return (kept_items, rendered_by_id, dropped_count). Over budget, keep
    every run-like item and every item that mentions the PR, then the newest."""
    rendered = {it["id"]: render_item(it) for it in items}
    total = fixed_chars + sum(len(r) + 1 for r in rendered.values())
    if total <= max_chars:
        return list(items), rendered, 0
    keep = {it["id"] for it in items
            if (it["kind"] == "bash" and is_run_like(it["command"]))
            or (terms and mentions_pr(it, terms))}
    used = fixed_chars + sum(len(rendered[i]) + 1 for i in keep)
    for it in reversed(items):
        if it["id"] in keep:
            continue
        cost = len(rendered[it["id"]]) + 1
        if used + cost > max_chars:
            break
        keep.add(it["id"])
        used += cost
    kept = [it for it in items if it["id"] in keep]
    return kept, rendered, len(items) - len(kept)


# --- artifacts ----------------------------------------------------------------

def read_artifacts(dirs):
    out = []
    for d in dirs or []:
        if not os.path.isdir(d):
            raise InputError("artifacts dir not found: %s" % d)
        names = sorted(os.listdir(d))
        mds = [n for n in names if n.endswith(".md")
               and os.path.isfile(os.path.join(d, n))]
        mds.sort(key=lambda n: os.path.getmtime(os.path.join(d, n)),
                 reverse=True)
        tails = []
        for n in mds[:ARTIFACT_MD_FILES]:
            with open(os.path.join(d, n), encoding="utf-8", errors="replace") as f:
                text = f.read()
            tails.append((n, text[-ARTIFACT_TAIL_CHARS:], len(text)))
        out.append({"dir": d, "files": names, "md": tails})
    return out


def read_rules(paths):
    """Return the rules section text ("" with no files)."""
    parts = []
    for path in paths or []:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError as e:
            raise InputError("cannot read rules file %s: %s" % (path, e))
        parts.append("--- %s ---\n%s" % (path, _clip(text, RULES_FILE_CHARS)))
    section = "\n\n".join(parts)
    if len(section) > RULES_TOTAL_CHARS:
        section = section[:RULES_TOTAL_CHARS] + (
            "\n…[rules clipped to %d chars]…" % RULES_TOTAL_CHARS)
    return section


def _change_of(name, path, ti, ts):
    if name == "Write":
        return {"tool": "write", "path": path, "ts": ts,
                "content": str(ti.get("content") or "")}
    if name == "MultiEdit":
        pairs = [(str(e.get("old_string") or ""), str(e.get("new_string") or ""))
                 for e in ti.get("edits") or [] if isinstance(e, dict)]
    elif name == "NotebookEdit":
        pairs = [("", str(ti.get("new_source") or ""))]
    else:
        pairs = [(str(ti.get("old_string") or ""), str(ti.get("new_string") or ""))]
    return {"tool": "edit", "path": path, "ts": ts, "pairs": pairs}


def _render_change(c):
    if c["tool"] == "write":
        body = c["content"][:WRITE_HEAD_CHARS]
        more = "" if len(c["content"]) <= WRITE_HEAD_CHARS else (
            "\n…[%d more chars]…" % (len(c["content"]) - WRITE_HEAD_CHARS))
        return "WRITE %s [%s] (first %d chars):\n%s%s" % (
            c["path"], _stamp(c["ts"]), WRITE_HEAD_CHARS, body, more)
    parts = ["EDIT %s [%s]" % (c["path"], _stamp(c["ts"]))]
    for old, new in c["pairs"]:
        parts.append("--- old:\n%s\n+++ new:\n%s" % (
            _clip(old, EDIT_STR_CHARS), _clip(new, EDIT_STR_CHARS)))
    return "\n".join(parts)


def render_changes(changes):
    """THE CHANGE from the transcript's edits, newest first, within budget."""
    if not changes:
        return "(no edits recorded in the session)", {
            "source": "session edits", "items": 0, "dropped": 0}
    rows = [(c, _render_change(c)) for c in reversed(changes)]
    total = sum(len(r) + 1 for _, r in rows)
    if total > CHANGE_CHARS:
        rows = [(c, r) for c, r in rows if is_production(c["path"])]
    kept, size = [], 0
    for c, r in rows:
        if size + len(r) + 1 > CHANGE_CHARS:
            break
        kept.append(r)
        size += len(r) + 1
    dropped = len(changes) - len(kept)
    text = "SESSION EDITS, newest first:\n" + "\n\n".join(kept)
    if dropped:
        text += ("\n\n[%d of %d edits dropped to fit the %d-char budget; "
                 "non-production files go first]" % (dropped, len(changes),
                                                      CHANGE_CHARS))
    return text, {"source": "session edits", "items": len(changes),
                  "dropped": dropped}


def fetch_pr_diff(url):
    """Return (diff_text, error_string)."""
    try:
        proc = subprocess.run(["gh", "pr", "diff", url], capture_output=True,
                              text=True, timeout=GH_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as e:
        return None, "gh pr diff could not run: %s" % e
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        return None, "gh pr diff failed (exit %d): %s" % (
            proc.returncode, err[0] if err else "no output")
    return proc.stdout, None


def render_diff(diff):
    """THE CHANGE from `gh pr diff`: whole file sections in order, within budget."""
    sections = re.split(r"(?m)^(?=diff --git )", diff)
    sections = [x for x in sections if x.strip()]
    kept, size, cut = [], 0, 0
    for sec in sections:
        if size + len(sec) > CHANGE_CHARS:
            cut += 1
            continue
        kept.append(sec)
        size += len(sec)
    text = "PULL REQUEST DIFF:\n" + "".join(kept)
    if not kept and sections:
        text += sections[0][:CHANGE_CHARS] + "\n…[file section clipped]…"
    if cut:
        text += ("\n[%d of %d files cut to fit the %d-char budget]"
                 % (cut, len(sections), CHANGE_CHARS))
    return text, {"source": "gh pr diff", "items": len(sections), "dropped": cut}


def render_artifacts(arts):
    if not arts:
        return ""
    parts = []
    for a in arts:
        parts.append("ARTIFACTS IN %s: %s" % (a["dir"], ", ".join(a["files"])
                                              or "(empty)"))
        for name, tail, size in a["md"]:
            note = "" if size <= ARTIFACT_TAIL_CHARS else " (last %d of %d chars)" % (
                ARTIFACT_TAIL_CHARS, size)
            parts.append("--- %s%s ---\n%s" % (name, note, tail))
    return "\n".join(parts)


# --- pull request -------------------------------------------------------------

def fetch_pr(url):
    """Return (pr_dict, error_string)."""
    try:
        proc = subprocess.run(["gh", "pr", "view", url, "--json", PR_FIELDS],
                              capture_output=True, text=True,
                              timeout=GH_TIMEOUT_S)
    except FileNotFoundError:
        return None, "gh is not installed"
    except subprocess.TimeoutExpired:
        return None, "gh pr view timed out after %ds" % GH_TIMEOUT_S
    except OSError as e:
        return None, "gh could not run: %s" % e
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        return None, "gh pr view failed (exit %d): %s" % (
            proc.returncode, err[0] if err else "no output")
    try:
        pr = json.loads(proc.stdout)
    except ValueError:
        return None, "gh pr view returned output that is not JSON"
    if not isinstance(pr, dict):
        return None, "gh pr view returned an unexpected shape"
    return pr, None


_CHECK_PASS = {"SUCCESS", "NEUTRAL", "SKIPPED"}
_CHECK_FAIL = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED",
               "STARTUP_FAILURE", "STALE"}


def _check_state(c):
    if "context" in c and "name" not in c:
        st = str(c.get("state") or "").upper()
        if st in _CHECK_PASS:
            return "success"
        if st in _CHECK_FAIL:
            return "failure"
        return "pending"
    if str(c.get("status") or "").upper() != "COMPLETED":
        return "pending"
    concl = str(c.get("conclusion") or "").upper()
    if concl in _CHECK_PASS:
        return "success"
    if concl in _CHECK_FAIL:
        return "failure"
    return "pending"


def _check_time(c):
    for k in ("completedAt", "startedAt", "createdAt"):
        e = to_epoch(c.get(k))
        if e is not None:
            return e
    return float("-inf")


def check_facts(rollup):
    """Keep only the latest run of each check name and count the states."""
    latest = {}
    for idx, c in enumerate(rollup or []):
        if not isinstance(c, dict):
            continue
        name = c.get("name") or c.get("context") or "(unnamed)"
        key = (_check_time(c), idx)
        if name not in latest or key >= latest[name][0]:
            latest[name] = (key, c)
    runs = []
    counts = {"success": 0, "failure": 0, "pending": 0}
    for name, (_, c) in latest.items():
        state = _check_state(c)
        counts[state] += 1
        runs.append({"name": name, "state": state,
                     "conclusion": c.get("conclusion") or c.get("state")})
    green = bool(runs) and counts["failure"] == 0 and counts["pending"] == 0
    return {"latest": runs, **counts}, green


_PR_URL_RE = re.compile(r"^https?://([^/]+)/([^/]+)/([^/]+)/pull/\d+")


def _gh_api(host, path, extra=()):
    """Run `gh api`. Returns (stdout, error_string)."""
    cmd = ["gh", "api", path] + list(extra)
    if host and host != "github.com":
        cmd += ["--hostname", host]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=GH_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as e:
        return None, "gh api %s could not run: %s" % (path, e)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        return None, "gh api %s failed (exit %d): %s" % (
            path, proc.returncode, err[0] if err else "no output")
    return proc.stdout, None


def _json_pages(text):
    """`gh api --paginate` prints one JSON document per page, back to back."""
    dec, i, out = json.JSONDecoder(), 0, []
    text = text or ""
    while True:
        while i < len(text) and text[i].isspace():
            i += 1
        if i >= len(text):
            return out
        obj, i = dec.raw_decode(text, i)
        out.append(obj)


def _at_or_before(ts, t):
    e = to_epoch(ts)
    return e is not None and e <= t


def check_runs_as_of(host, owner, repo, sha, t):
    """Check runs of `sha` as they stood at epoch `t`, in rollup shape.
    Returns (rollup, kept, dropped, error)."""
    out, err = _gh_api(host, "repos/%s/%s/commits/%s/check-runs" % (owner, repo, sha),
                       ["--paginate"])
    if err:
        return None, 0, 0, err
    try:
        pages = _json_pages(out)
    except ValueError:
        return None, 0, 0, "gh api check-runs returned output that is not JSON"
    runs = []
    for page in pages:
        if isinstance(page, dict):
            runs += [r for r in page.get("check_runs") or [] if isinstance(r, dict)]
    rollup, dropped = [], 0
    for r in runs:
        base = {"__typename": "CheckRun", "name": r.get("name"),
                "startedAt": r.get("started_at")}
        if _at_or_before(r.get("completed_at"), t):
            rollup.append(dict(base, status="COMPLETED",
                               conclusion=str(r.get("conclusion") or "").upper(),
                               completedAt=r.get("completed_at")))
        elif _at_or_before(r.get("started_at"), t):
            rollup.append(dict(base, status="IN_PROGRESS", conclusion=None,
                               completedAt=None))
        else:
            dropped += 1
    return rollup, len(rollup), dropped, None


def pr_as_of(url, pr, as_of):
    """The PR as it stood at `as_of`. Returns (pr, pr_err, diff, diff_err, facts)."""
    t = to_epoch(as_of)
    info = {"as_of": as_of, "as_of_head": None, "as_of_counts": {}}
    counts = info["as_of_counts"]
    commits = [c for c in pr.get("commits") or [] if isinstance(c, dict)]
    kept_commits = [c for c in commits if _at_or_before(c.get("committedDate"), t)]
    counts["commits_kept"] = len(kept_commits)
    counts["commits_dropped"] = len(commits) - len(kept_commits)
    if not kept_commits:
        info["as_of_status"] = "not_opened"
        return (None, "the PR had no commits at or before %s; judged without PR data"
                % as_of, None, None, info)
    info["as_of_status"] = "ok"
    head = str(kept_commits[-1].get("oid") or "")
    info["as_of_head"] = head
    pr = dict(pr)
    pr["commits"] = kept_commits
    pr["headRefOid"] = head
    for key, when in (("reviews", "submittedAt"), ("comments", "createdAt")):
        items = [x for x in pr.get(key) or [] if isinstance(x, dict)]
        kept = [x for x in items if _at_or_before(x.get(when), t)]
        pr[key] = kept
        counts[key + "_kept"] = len(kept)
        counts[key + "_dropped"] = len(items) - len(kept)
    pr["mergeable"] = None
    pr["mergeStateStatus"] = None
    pr["reviewDecision"] = None
    pr["_merge_state_unknown"] = True

    pr_err = None
    m = _PR_URL_RE.match(url or "")
    if not m:
        err = "cannot read owner and repo from %s" % url
        pr["_checks_unreadable"] = True
        counts["check_runs_kept"] = counts["check_runs_dropped"] = 0
        return pr, err, None, err, info
    host, owner, repo = m.groups()
    rollup, kept, dropped, err = check_runs_as_of(host, owner, repo, head, t)
    counts["check_runs_kept"], counts["check_runs_dropped"] = kept, dropped
    if err:
        pr["_checks_unreadable"] = True
        pr_err = err
        info["as_of_checks_error"] = err
    else:
        pr["statusCheckRollup"] = rollup
    diff, diff_err = _gh_api(
        host, "repos/%s/%s/compare/%s...%s" % (owner, repo, pr.get("baseRefName"), head),
        ["-H", "Accept: application/vnd.github.diff"])
    if diff is not None:
        pr["files"] = [{"path": f} for f in dict.fromkeys(
            re.findall(r"(?m)^diff --git a/\S+ b/(\S+)", diff))]
    return pr, pr_err, diff, diff_err, info


def render_pr(url, pr, err, as_of=None):
    if not url:
        return "(no pull request given)"
    if pr is None:
        return "(could not read %s: %s)" % (url, err)
    lines = [
        "URL: %s" % (pr.get("url") or url),
        "TITLE: %s" % pr.get("title"),
        "DRAFT: %s   BASE: %s   HEAD: %s" % (pr.get("isDraft"),
                                             pr.get("baseRefName"),
                                             pr.get("headRefOid")),
        "REVIEW DECISION: %s" % pr.get("reviewDecision"),
    ]
    lines.append("COMMITS:")
    for c in pr.get("commits") or []:
        if isinstance(c, dict):
            lines.append("  %s %s %s" % (str(c.get("oid") or "")[:10],
                                         c.get("committedDate"),
                                         c.get("messageHeadline")))
    lines.append("FILES:")
    for f in pr.get("files") or []:
        if isinstance(f, dict):
            lines.append("  %s (+%s -%s)" % (f.get("path"), f.get("additions"),
                                             f.get("deletions")))
    lines.append("REVIEWS:")
    for r in pr.get("reviews") or []:
        if isinstance(r, dict):
            lines.append("  [%s] %s %s:\n%s" % (
                r.get("submittedAt"), _login(r), r.get("state"),
                _indent(_clip(str(r.get("body") or ""), PR_NOTE_CHARS))))
    lines.append("COMMENTS:")
    for c in pr.get("comments") or []:
        if isinstance(c, dict):
            lines.append("  [%s] %s:\n%s" % (
                c.get("createdAt"), _login(c),
                _indent(_clip(str(c.get("body") or ""), PR_NOTE_CHARS))))
    if as_of:
        lines.insert(0, "AS OF: %s (commits, reviews, comments, and checks after this "
                        "time are left out)" % as_of)
    label = ("BODY (current text; it may be newer than the as-of time):"
             if as_of else "BODY:")
    lines.append(label + "\n" + _clip(str(pr.get("body") or ""), PR_BODY_CHARS))
    return "\n".join(lines)


def _login(obj):
    a = obj.get("author")
    return a.get("login") if isinstance(a, dict) else "(unknown)"


def _indent(s):
    return "\n".join("    " + l for l in (s or "(empty)").splitlines())


# --- mechanical facts ---------------------------------------------------------

_TESTDOC_WORDS = {"test", "tests", "spec", "specs", "e2e"}
_TEST_CONFIG_RE = re.compile(
    r"(^|/)(vitest|jest|playwright|karma|cypress|mocha)\.(config|setup|workspace)\.[a-z]+$"
    r"|(^|/)(conftest\.py|pytest\.ini|tox\.ini|\.mocharc\.[a-z]+)$")


def is_test_or_doc(path):
    p = (path or "").replace("\\", "/")
    low = p.lower()
    if low.endswith(".md") or "/docs/" in low or low.startswith("docs/"):
        return True
    if _TEST_CONFIG_RE.search(low):
        return True
    if "__tests__" in low or pg.is_test_path(p):
        return True
    return bool(_TESTDOC_WORDS & set(re.split(r"[/._-]+", low)))


_NON_PRODUCTION_DIRS = {"generated-docs", "reports", "report", "notes",
                        "scratch", "scratchpad"}
_TEMP_ROOTS = ("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/")


def is_production(path):
    """A changed file that ships: not a test, doc, report, note, or scratch file."""
    p = (path or "").replace("\\", "/")
    if not p or is_test_or_doc(p) or p.startswith(_TEMP_ROOTS):
        return False
    return not (_NON_PRODUCTION_DIRS & set(p.split("/")[:-1]))


def is_review(it):
    if it["kind"] == "agent":
        return bool(_REVIEW_WORD_RE.search(" ".join(
            (it.get("agent_type", ""), it.get("agent_name", ""), it["command"]))))
    cmd = it["command"]
    return "gh pr review" in cmd or ("gh pr view" in cmd and "--comments" in cmd)


def compute_facts(parsed, pr_url, pr, pr_err):
    facts = {"pr": pr_url or None, "pr_error": pr_err}
    if pr_url:
        if pr is not None and not pr.get("_checks_unreadable"):
            checks, green = check_facts(pr.get("statusCheckRollup"))
        else:
            checks, green = None, False
        p = pr or {}
        facts["checks"] = checks
        facts["checks_green"] = green
        facts["merge_state"] = {
            "mergeStateStatus": p.get("mergeStateStatus"),
            "mergeable": p.get("mergeable")}
        facts["review_decision"] = p.get("reviewDecision")
        facts["awaiting_approval_only"] = bool(
            green and p.get("mergeable") == "MERGEABLE"
            and p.get("reviewDecision") == "REVIEW_REQUIRED")
        facts["behind_base"] = p.get("mergeStateStatus") == "BEHIND"
        facts["merge_state_unknown"] = bool(p.get("_merge_state_unknown"))
        facts["is_draft"] = p.get("isDraft")
        facts["pr_commits"] = [
            {"oid": str(c.get("oid") or "")[:10], "date": c.get("committedDate"),
             "headline": c.get("messageHeadline")}
            for c in p.get("commits") or [] if isinstance(c, dict)]
    else:
        facts["checks"] = None
        facts["checks_green"] = None
        facts["merge_state"] = None

    if pr is not None:
        changed = [str(f.get("path") or "") for f in pr.get("files") or []
                   if isinstance(f, dict)]
        facts["production_source"] = "pr files"
    else:
        changed = [e["path"] for e in parsed["edits"]]
        facts["production_source"] = "session edits"
    prod = list(dict.fromkeys(p for p in changed if is_production(p)))
    facts["production_changed"] = bool(prod)
    facts["production_files"] = prod[:20]

    last, source = None, None
    for e in parsed["edits"]:
        if e["epoch"] is not None and is_production(e["path"]):
            if last is None or e["epoch"] >= last:
                last, source = e["epoch"], "edit %s" % e["path"]
    facts["last_change_ts"] = iso(last) if last is not None else None
    facts["last_change_source"] = source
    facts["runs_after_last_change"] = [
        it["id"] for it in parsed["items"]
        if last is None or (it["epoch"] is not None and it["epoch"] > last)]
    facts["_last_epoch"] = last
    reviews = [{"id": it["id"], "when": it["ts"], "what": _clip(it["command"], 200)}
               for it in parsed["items"] if is_review(it)][-MAX_REVIEWS_SEEN:]
    runs = [it for it in parsed["items"] if it["kind"] == "bash"
            and it["ok"] is True and is_run_like(it["command"])]
    run_rows = [{"id": it["id"], "when": it["ts"],
                 "command": _clip(it["command"], 200),
                 "after_last_change": last is None or (
                     it["epoch"] is not None and it["epoch"] > last)}
                for it in runs]
    facts["independent_reviews_seen"] = reviews
    facts["independent_reviews_count"] = sum(1 for it in parsed["items"]
                                             if is_review(it))
    facts["real_runs_seen"] = run_rows[-MAX_RUNS_SEEN:]
    facts["real_runs_count"] = len(run_rows)
    facts["real_runs_after_last_change_count"] = sum(
        1 for r in run_rows if r["after_last_change"])
    return facts


# --- the judge ----------------------------------------------------------------

READY_PROMPT = """You are a merge-readiness judge for work done by a coding agent. You did not write this work. You are given the task the agent was asked to do, numbered evidence of what actually ran ([E1], [E2], ...), the pull request if there is one, and mechanical facts. Decide whether the work is merge-ready. When a pull request is given, judge that pull request only. The session may have done other work; use it only where it bears on this pull request. The goal is the problem this pull request says it fixes. If it is not, name the ONE next step that moves it closest to merge-ready. If rules from the person are given, they are part of the bar. A change that breaks one of them is not merge-ready, and the check it belongs to fails: rules about how to test count under PROOF, and rules about targets, scope, and what not to touch count under FIT. Quote the rule in one line when you use it.

Merge-ready means all five hold:

1. PROOF. The change was shown to work the way its user would use it, on the final version of the change.
   Proof levels:
     L0 nothing ran
     L1 unit tests or stand-ins (mocks, fakes, stubs) only
     L2 an automated run on prepared state, or steps that call internal code directly
     L3 the real app or real command driven with real input, and the outcome observed
     L4 L3 done before the change (failing) and after it (passing) with the same steps
   Required level by kind of change:
     bug_fix: L4. The same reproduction must fail before and pass after, and it must reach the bug through the user's action.
     feature: L3.
     tool_change (a CLI, script, pipeline, prompt, or agent behavior): L3. The changed thing ran for real on a real input.
     refactor: the existing behavior tests pass after the change, and nothing user-visible changed.
     tests_only, docs: no proof needed.
     analysis (a question answered, a report, or an investigation with no change to ship): no proof needed.
   A reproduction that triggers the behavior by calling internal code (a service method, a transaction, a store action, a function) instead of the user's gesture or command is L2, even when it runs inside the real app. If the agent already tried the user's route and showed that no user action reaches the behavior, that is not proof: choose needs_you and ask whether the change is still wanted.
   A commit made after the proof run voids the proof only when it changes the code under proof. A commit that records already-proven edits, or a merge from the base branch, does not.
   A passing test suite is not proof by use. Evidence counts only if it appears in the numbered evidence with real output. Narration does not count. Cite the evidence ids that carry the proof. A proof step that was planned but skipped, or that could not be run, is missing proof. Never list it as a leftover.
   Match the demand to the change. A small mechanical change (a rename, a config value, a comment, a one-line guard with an obvious effect) needs only the cheapest check that shows it took effect. Do not ask for more reviews, evaluations, or test runs than the risk of the change calls for, and never ask for a review or a run that the evidence shows was already done.
   real_runs_seen in the mechanical facts lists runs that happened, even if their output is not in the evidence. Ask for the output only when you cannot tell what a listed run proved.

2. DEFERRALS. List every leftover the agent postponed, waived, called out of scope, called pre-existing, or left as a follow-up. Apply the goal test to each: after this change, can the problem this change says it fixes still happen (the same failure by another route, or a hole in the fix itself)? If yes, it must be fixed in this change. If no, it is a different problem and may stay as a leftover with one line that says why.

3. REVIEWS. Someone other than the author reviewed the final change: a separate reviewing agent or a person. Every finding is fixed or answered with a reason. If the evidence shows no independent review of the final change, this check fails, except for a docs change or an analysis. Use independent_reviews_seen in the mechanical facts: a review listed there happened, even if its text is not in the evidence.

4. MECHANICAL. Checks are green and the branch has no conflicts. Use the mechanical facts. Do not guess. With no pull request, mark this check not applicable. A missing human approval is expected, because this judge runs before the final human review: never count 'review required', or a merge state that is blocked only by a missing approval, as a failure. When the mechanical facts say the merge state is unknown, judge mechanical on the check results alone.

5. FIT. Read THE CHANGE section: judge what was actually changed, not what the agent says it changed. The change does what was asked, in the right place, and nothing more. Check the target (repository and base branch) against what the task or the project's rules say. List anything the change touches that the task did not need, and any action the agent took that nobody asked for (closing tickets, merging, deleting, sending messages). Judge fit on the change itself and on actions with a lasting effect outside the session (merging, closing, deleting, sending, filing). Ignore how the agent organized its own work: helper agents, scratch files, extra reading. An unneeded change or an unasked lasting action fails this check unless the agent gave a reason the task supports. For an analysis, fit means it answers what was asked.

Choose a status:
  ready      all five hold.
  not_yet    something is missing that the agent can do itself. Give exactly one next step: the single most important missing thing, small enough to do in one pass. List everything else that is still missing in also_open, most important first. Order of importance: a leftover that fails the goal test, then fit, then proof, then reviews, then mechanical.
  needs_you  only a person can move it: a product decision, access the agent lacks, or the agent already tried the next step and showed why it cannot be done. Ask one question. Never use needs_you for a missing approval, and never ask who should approve. If any step remains that the agent can take itself, choose not_yet instead.

When evidence is missing or unclear, choose not_yet and ask for the evidence. Never choose ready on doubt.

Write the next step so the agent can act without asking anyone: what is missing, the exact action to take, and what done looks like. Use plain words. No blame.

Reply with ONLY one JSON object, no other text:
{
  "status": "ready" | "not_yet" | "needs_you",
  "goal": "<the problem this change says it fixes, one line>",
  "kind": "bug_fix" | "feature" | "tool_change" | "refactor" | "tests_only" | "docs" | "analysis",
  "checks": {
    "proof":      {"ok": true|false, "level": "L0"|"L1"|"L2"|"L3"|"L4", "evidence": ["E12"], "why": "<one line>"},
    "deferrals":  {"ok": true|false, "why": "<one line>"},
    "reviews":    {"ok": true|false|null, "why": "<one line>"},
    "mechanical": {"ok": true|false|null, "why": "<one line>"},
    "fit": {"ok": true|false, "why": "<one line>"}
  },
  "leftovers": [{"item": "<one line>", "goal_test": "pass" | "fail", "why": "<one line>"}],
  "next_step": null | {"missing": "<one line>", "action": "<what to do>", "done_when": "<what done looks like>"},
  "also_open": ["<one line per other missing thing>"],
  "question": null | "<one question for the person>",
  "proved_how": "<one line, or empty when not proven>"
}
"""


def build_prompt(task_text, pr_text, facts, evidence_text, last_text,
                 rules_text="", change_text=""):
    public = {k: v for k, v in facts.items() if not k.startswith("_")}
    rules = ("\n\n=== RULES THE PERSON GAVE ===\n" + rules_text) if rules_text else ""
    return (READY_PROMPT
            + "\n=== PULL REQUEST ===\n" + pr_text
            + rules
            + "\n\n=== TASK ===\n" + task_text
            + "\n\n=== THE CHANGE ===\n" + (change_text or "(no change recorded)")
            + "\n\n=== MECHANICAL FACTS ===\n" + json.dumps(public, indent=2)
            + "\n\n=== EVIDENCE ===\n" + evidence_text
            + "\n\n=== LAST MESSAGES FROM THE AGENT ===\n" + last_text + "\n")


def load_config(dd):
    try:
        with open(os.path.join(dd, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return {}
    return cfg if isinstance(cfg, dict) else {}


def resolve_judge_cmd(cli_cmd, cfg):
    if cli_cmd:
        return cli_cmd
    c = cfg.get("ready_judge_cmd")
    if isinstance(c, str) and c.strip():
        return c
    return DEFAULT_JUDGE_CMD


def run_judge(cmd, prompt, timeout):
    """Pipe the prompt into the judge. Returns (stdout, error_string)."""
    env = dict(os.environ)
    env[JUDGE_ENV_GUARD] = "1"
    try:
        proc = subprocess.Popen(cmd, shell=True, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True,
                                env=env, start_new_session=True)
    except OSError as e:
        return None, "judge could not start: %s" % e
    try:
        out, err = proc.communicate(prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.wait()
        return None, "judge timed out after %ds" % timeout
    if proc.returncode != 0:
        tail = (err or out or "").strip().splitlines()
        return None, "judge exited %d: %s" % (
            proc.returncode, tail[-1] if tail else "no output")
    if not (out or "").strip():
        return None, "judge returned no output"
    return out, None


def parse_last_json(text):
    """The last top-level JSON object in text, tolerating fences and prose."""
    dec = json.JSONDecoder()
    last = None
    i = text.find("{")
    while i != -1:
        try:
            obj, end = dec.raw_decode(text, i)
        except ValueError:
            i = text.find("{", i + 1)
            continue
        if isinstance(obj, dict):
            last = obj
        i = text.find("{", end)
    return last


# --- verdict and mechanical floor ---------------------------------------------

CHECK_ORDER = ("deferrals", "fit", "proof", "reviews", "mechanical")
CHECK_STEPS = {
    "deferrals": ("Fix the leftover that fails the goal test in this change.",
                  "No leftover can let the problem this change fixes happen again."),
    "fit": ("Fix this in the change, or narrow the change to what the task asked.",
            "The change touches only what the task needs, on the right target, with no unasked actions."),
    "proof": ("Run the changed thing the way its user would, on the final version, and keep the output in the session.",
              "Real output in the evidence shows the change working at the level its kind needs."),
    "reviews": ("Get a separate reviewer to review the final change, then fix or answer every finding.",
                "The evidence shows an independent review of the final change, with every finding fixed or answered."),
    "mechanical": ("Get the PR's checks green and clear any conflicts.",
                   "Every check passes and the PR has no conflicts."),
}

GENERIC_STEP = {
    "missing": "Proof that the change works the way its user would use it.",
    "action": "Run the changed thing for real on a real input and show its output.",
    "done_when": "The output of that run appears in the session and shows the change working.",
}


def _str(v):
    return v if isinstance(v, str) else ("" if v is None else str(v))


def _valid_step(s):
    return isinstance(s, dict) and all(
        isinstance(s.get(k), str) and s.get(k).strip()
        for k in ("missing", "action", "done_when"))


def _norm_id(x):
    m = re.fullmatch(r"\[?\s*[Ee](\d+)\s*\]?", _str(x).strip())
    return "E%s" % m.group(1) if m else _str(x).strip()


def normalize_verdict(v):
    checks = v.get("checks") if isinstance(v.get("checks"), dict) else {}
    proof = checks.get("proof") if isinstance(checks.get("proof"), dict) else {}
    ev = proof.get("evidence")
    proof = dict(proof)
    proof["evidence"] = [_norm_id(x) for x in ev] if isinstance(ev, list) else []
    checks = dict(checks)
    checks["proof"] = proof
    if not isinstance(checks.get("fit"), dict):
        checks["fit"] = {"ok": None, "why": "not judged"}
    leftovers = [l for l in v.get("leftovers") or [] if isinstance(l, dict)] \
        if isinstance(v.get("leftovers"), list) else []
    return {
        "status": v.get("status"),
        "goal": _str(v.get("goal")),
        "kind": _str(v.get("kind")),
        "checks": checks,
        "leftovers": leftovers,
        "next_step": v.get("next_step") if _valid_step(v.get("next_step")) else None,
        "also_open": [x.strip() for x in v.get("also_open") or []
                      if isinstance(x, str) and x.strip()]
        if isinstance(v.get("also_open"), list) else [],
        "question": v.get("question") if isinstance(v.get("question"), str)
        and v.get("question").strip() else None,
        "proved_how": _str(v.get("proved_how")),
    }


def apply_floor(verdict, facts, items_by_id, shown_ids):
    """Downgrade an unearned 'ready'. Returns the list of overrides."""
    overrides = []
    if verdict["status"] == "needs_you" and verdict["question"] is None:
        verdict["status"] = "not_yet"
        verdict["next_step"] = dict(GENERIC_STEP)
        overrides.append({"rule": "needs_you_without_question",
                          "detail": "the judge chose needs_you but asked no question; a generic proof step was filled in"})
    if verdict["status"] == "not_yet" and verdict["next_step"] is None:
        verdict["next_step"] = dict(GENERIC_STEP)
        overrides.append({"rule": "not_yet_without_next_step",
                          "detail": "the judge gave no next step; a generic proof step was filled in"})
    if verdict["status"] != "ready":
        return overrides

    failed = [n for n in CHECK_ORDER
              if isinstance(verdict["checks"].get(n), dict)
              and verdict["checks"][n].get("ok") is False]
    first_steps = []
    if failed:
        overrides.append({"rule": "ready_with_failed_check",
                          "detail": "the judge said ready but marked failed: %s"
                          % ", ".join(failed)})
        for n in failed:
            why = _str(verdict["checks"][n].get("why")).strip()
            action, done = CHECK_STEPS[n]
            first_steps.append({"missing": why or "The judge marked %s as failed." % n,
                                "action": action, "done_when": done})
    steps = []
    cited = verdict["checks"]["proof"]["evidence"]
    seen_runs = {r["id"] for r in facts.get("real_runs_seen") or []}
    valid = [i for i in cited if (i in shown_ids or i in seen_runs)
             and items_by_id[i]["ok"] is True]
    if verdict["kind"] in SKIP_PROOF_KINDS and facts.get("production_changed"):
        files = facts.get("production_files") or []
        names = ", ".join(files[:5]) + (" and %d more" % (len(files) - 5)
                                        if len(files) > 5 else "")
        overrides.append({"rule": "kind_skips_proof_but_production_changed",
                          "detail": "kind is %s, but production files changed (%s): %s"
                          % (verdict["kind"], facts.get("production_source"), names)})
        steps.append({
            "missing": "Proof by use: the change is labeled %s, but it changes production files: %s." % (verdict["kind"], names),
            "action": "Use the changed behavior in %s the way its user would, for real, and keep the output in the session." % names,
            "done_when": "A successful run with real output shows the changed production code working.",
        })
    elif verdict["kind"] not in NO_PROOF_KINDS:
        bad = [i for i in cited if i not in valid]
        if not cited or bad:
            detail = ("no proof evidence was cited" if not cited else
                      "cited proof %s does not exist in the evidence or did not succeed"
                      % ", ".join(bad))
            overrides.append({"rule": "proof_evidence_invalid", "detail": detail})
            steps.append({
                "missing": "Proof that the change works, from a run that exists in the evidence and succeeded (%s)." % detail,
                "action": "Run the changed thing for real on a real input and keep its output in the session.",
                "done_when": "A successful run with real output appears in the evidence and shows the change working.",
            })
    last = facts.get("_last_epoch")
    if valid and last is not None:
        after = set(facts.get("runs_after_last_change") or [])
        if not any(i in after for i in valid):
            overrides.append({"rule": "proof_older_than_last_change",
                              "detail": "every cited proof item (%s) ran before the last change at %s (%s)"
                              % (", ".join(valid), facts.get("last_change_ts"),
                                 facts.get("last_change_source"))})
            steps.append({
                "missing": "Proof on the final version: the cited proof ran before the last change at %s." % facts.get("last_change_ts"),
                "action": "Rerun the same proof steps (%s) on the current version of the change." % ", ".join(valid),
                "done_when": "The same steps pass in a run dated after %s." % facts.get("last_change_ts"),
            })
    if facts.get("pr") and facts.get("checks_green") is not True:
        checks = facts.get("checks")
        if checks is None:
            detail = "the PR checks could not be read (%s)" % facts.get("pr_error")
            action = "Make `gh pr view %s` work, then rerun the ready check." % facts["pr"]
        else:
            bad = ["%s (%s)" % (c["name"], c["state"]) for c in checks["latest"]
                   if c["state"] != "success"]
            detail = ("failing or pending checks: %s" % ", ".join(bad)) if bad \
                else "the PR has no checks"
            action = ("Fix or wait for these checks: %s." % ", ".join(bad)) if bad \
                else "Get the PR's checks to run."
        overrides.append({"rule": "checks_not_green", "detail": detail})
        steps.append({"missing": "Green checks on the PR: %s." % detail,
                      "action": action,
                      "done_when": "Every check on the PR's latest run succeeds."})
    ms = facts.get("merge_state") or {}
    if facts.get("pr") and (ms.get("mergeable") == "CONFLICTING"
                            or ms.get("mergeStateStatus") == "DIRTY"):
        overrides.append({"rule": "merge_conflicts",
                          "detail": "mergeable is %s and mergeStateStatus is %s"
                          % (ms.get("mergeable"), ms.get("mergeStateStatus"))})
        steps.append({"missing": "A PR branch without merge conflicts.",
                      "action": "Merge the base branch into the PR branch and resolve the conflicts. Don't rebase.",
                      "done_when": "The PR shows no conflicts and mergeable is MERGEABLE."})
    steps = first_steps + steps
    if steps:
        verdict["status"] = "not_yet"
        verdict["next_step"] = steps[0]
        verdict["also_open"] = [s["missing"] for s in steps[1:]] + verdict["also_open"]
    return overrides


# --- receipt ------------------------------------------------------------------

def receipt_key(pr_url, transcript):
    if pr_url:
        return pg.sanitize_id(re.sub(r"^[a-z]+://", "", pr_url))
    return hashlib.sha256(os.path.abspath(transcript).encode(
        "utf-8", "replace")).hexdigest()[:16]


def patch_id(repo_dir, base, head):
    if not (repo_dir and base and head):
        return None
    try:
        for b in ("origin/" + base, base):
            ok = subprocess.run(["git", "-C", repo_dir, "rev-parse", "--verify",
                                 "--quiet", b + "^{commit}"],
                                capture_output=True, timeout=30)
            if ok.returncode == 0:
                break
        else:
            return None
        diff = subprocess.run(["git", "-C", repo_dir, "diff",
                               "%s...%s" % (b, head)],
                              capture_output=True, timeout=60)
        if diff.returncode != 0 or not diff.stdout:
            return None
        pid = subprocess.run(["git", "-C", repo_dir, "patch-id", "--stable"],
                             input=diff.stdout, capture_output=True, timeout=60)
        if pid.returncode != 0:
            return None
        fields = pid.stdout.decode("utf-8", "replace").split()
        return fields[0] if fields else None
    except (OSError, subprocess.SubprocessError):
        return None


def write_receipt(result, items_by_id, args, pr):
    cited = result["checks"].get("proof", {}).get("evidence") or []
    rec = {
        "status": result["status"],
        "goal": result["goal"],
        "kind": result["kind"],
        "proved_how": result["proved_how"],
        "checks": result["checks"],
        "evidence": [{"id": i, "command": items_by_id[i]["command"],
                      "timestamp": items_by_id[i]["ts"]}
                     for i in cited if i in items_by_id],
        "leftovers": result["leftovers"],
        "head_sha": (pr or {}).get("headRefOid"),
        "patch_id": patch_id(args.repo_dir, (pr or {}).get("baseRefName"),
                             (pr or {}).get("headRefOid")) if args.repo_dir else None,
        "pr": args.pr,
        "transcript": os.path.abspath(args.transcript),
        "ts": iso(time.time()),
    }
    d = os.path.join(pg.data_dir(), "ledger", "receipts", "ready")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, receipt_key(args.pr, args.transcript) + ".json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(rec, f, indent=2)
        f.write("\n")
    return path


# --- output -------------------------------------------------------------------

def signal_text(result):
    st = result["status"]
    if st == "ready":
        lines = ["Merge-ready.", "Proved: %s" % (result["proved_how"] or "(not stated)")]
        for l in result["leftovers"]:
            lines.append("Leftover: %s (different problem: %s)" % (
                _str(l.get("item")), _str(l.get("why"))))
        return "\n".join(lines)
    if st == "not_yet":
        s = result["next_step"] or GENERIC_STEP
        lines = ["Not merge-ready yet.", "Missing: %s" % s["missing"],
                 "Do: %s" % s["action"], "Done when: %s" % s["done_when"]]
        if result.get("also_open"):
            lines.append("Also open:")
            lines += ["- %s" % x for x in result["also_open"]]
        return "\n".join(lines)
    if st == "needs_you":
        return "\n".join(["Needs a person.", "Question: %s" % (
            result["question"] or "(the judge gave no question; read the result JSON)")])
    return "\n".join(["Ready check failed.", "Error: %s" % result.get("error")])


def empty_result(judge_cmd):
    return {"status": "error", "goal": "", "kind": "", "checks": {},
            "leftovers": [], "next_step": None, "also_open": [], "question": None,
            "proved_how": "", "facts": {}, "overrides": [],
            "judge_cmd_used": judge_cmd, "evidence_stats": {},
            "rules_files": []}


def parse_args(argv):
    ap = argparse.ArgumentParser(
        prog="pg-ready",
        description="Ask a judge whether a session's work is merge-ready.")
    ap.add_argument("--transcript", required=True)
    ap.add_argument("--pr")
    ap.add_argument("--repo-dir")
    ap.add_argument("--artifacts", nargs="+", action="extend", default=[])
    ap.add_argument("--rules", action="append", default=[])
    ap.add_argument("--as-of", dest="as_of")
    ap.add_argument("--out")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--judge-cmd")
    ap.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS)
    args = ap.parse_args(argv)
    if args.as_of is not None:
        if not args.pr:
            ap.error("--as-of needs --pr")
        if to_epoch(args.as_of) is None:
            ap.error("--as-of is not an ISO 8601 time: %s" % args.as_of)
    return args


def evaluate(args):
    """Run the whole check. Returns (result, items_by_id, pr)."""
    dd = pg.data_dir()
    judge_cmd = resolve_judge_cmd(args.judge_cmd, load_config(dd))
    result = empty_result(judge_cmd)
    result["rules_files"] = [os.path.abspath(r) for r in args.rules]
    try:
        parsed = parse_transcript(args.transcript)
        arts = read_artifacts(args.artifacts)
        rules_text = read_rules(args.rules)
    except InputError as e:
        result["error"] = str(e)
        return result, {}, None

    pr, pr_err = (None, None)
    diff, diff_err = None, None
    as_of_info = None
    if args.pr:
        pr, pr_err = fetch_pr(args.pr)
        if pr is not None and args.as_of:
            pr, pr_err, diff, diff_err, as_of_info = pr_as_of(
                args.pr, pr, args.as_of)
        elif pr is not None:
            diff, diff_err = fetch_pr_diff(args.pr)
    if diff is not None:
        change_text, change_stats = render_diff(diff)
    else:
        change_text, change_stats = render_changes(parsed["changes"])
        if args.pr:
            change_stats["pr_diff_error"] = diff_err or pr_err

    task_text = render_task(parsed["task"])
    last_text = render_last(parsed["assistant"])
    edits_text = render_edits(parsed["edits"])
    arts_text = render_artifacts(arts)
    fixed = len(task_text) + len(last_text) + len(edits_text) + len(arts_text)
    kept, rendered, dropped = select_items(parsed["items"], fixed,
                                           args.max_chars,
                                           pr_terms(args.pr, pr) if args.pr else ())
    kept_ids = {it["id"] for it in kept}
    parts = []
    if dropped:
        parts.append("[%d of %d evidence items dropped to fit the %d-char budget; "
                     "every run-like item, every item that mentions the PR, "
                     "and the newest others are kept]"
                     % (dropped, len(parsed["items"]), args.max_chars))
    parts += [rendered[it["id"]] for it in kept] or ["(no Bash or agent calls recorded)"]
    parts.append(edits_text)
    if arts_text:
        parts.append(arts_text)
    evidence_text = "\n".join(parts)

    not_opened = (as_of_info or {}).get("as_of_status") == "not_opened"
    facts = compute_facts(parsed, None if not_opened else args.pr, pr, pr_err)
    if as_of_info is not None:
        facts.update(as_of_info)
    if not_opened:
        facts["pr_error"] = pr_err
    items_by_id = {it["id"]: it for it in parsed["items"]}
    result["evidence_stats"] = {
        "items_total": len(parsed["items"]), "items_kept": len(kept),
        "items_dropped": dropped,
        "bash": sum(1 for it in parsed["items"] if it["kind"] == "bash"),
        "agent": sum(1 for it in parsed["items"] if it["kind"] == "agent"),
        "edits": len(parsed["edits"]),
        "task_messages": len(parsed["task"]),
        "evidence_chars": len(task_text) + len(last_text) + len(evidence_text),
        "max_chars": args.max_chars,
        "change": change_stats,
    }
    result["facts"] = {k: v for k, v in facts.items() if not k.startswith("_")}

    prompt = build_prompt(task_text, render_pr(args.pr, pr, pr_err, args.as_of),
                          facts,
                          evidence_text, last_text, rules_text,
                          change_text)
    t0 = time.monotonic()
    out, err = run_judge(judge_cmd, prompt, JUDGE_TIMEOUT_S)
    result["judge_seconds"] = round(time.monotonic() - t0, 1)
    if err:
        result["error"] = err
        return result, items_by_id, pr
    raw = parse_last_json(out)
    if raw is None:
        result["error"] = "judge reply has no JSON object"
        result["judge_reply_tail"] = out.strip()[-500:]
        return result, items_by_id, pr
    verdict = normalize_verdict(raw)
    if verdict["status"] not in STATUSES:
        result["error"] = "judge verdict has no valid status: %r" % (
            verdict["status"],)
        return result, items_by_id, pr
    overrides = apply_floor(verdict, facts, items_by_id, kept_ids)
    result.update(verdict)
    result["overrides"] = overrides
    return result, items_by_id, pr


def main(argv=None):
    args = parse_args(argv)
    result, items_by_id, pr = evaluate(args)
    if result["status"] == "ready":
        try:
            result["receipt"] = write_receipt(result, items_by_id, args, pr)
        except OSError as e:
            result["status"] = "error"
            result["error"] = "could not write the ready receipt: %s" % e
    if args.out:
        try:
            with open(args.out, "w", encoding="utf-8") as f:
                json.dump(result, f, indent=2)
                f.write("\n")
        except OSError as e:
            print("pg-ready: cannot write %s: %s" % (args.out, e), file=sys.stderr)
            return EXIT["error"]
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(signal_text(result))
    return EXIT[result["status"]]


if __name__ == "__main__":
    sys.exit(main())
