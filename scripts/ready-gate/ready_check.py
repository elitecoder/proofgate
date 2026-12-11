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
import glob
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
sys.path.insert(0, _HERE)
import gaps as gapslib  # noqa: E402
import intent as intentlib  # noqa: E402
import pg_common as pg  # noqa: E402
from stop_gate import _clip, _result_text  # noqa: E402

DEFAULT_JUDGE_CMD = ("claude -p --model opus --setting-sources '' "
                     "--strict-mcp-config --no-session-persistence "
                     "--disable-slash-commands --tools ''")
JUDGE_ENV_GUARD = "PROOFGATE_JUDGE"
JUDGE_TIMEOUT_S = 240
GH_TIMEOUT_S = 60

DEFAULT_MAX_CHARS = 400000
TASK_CHARS = 3000
CMD_CHARS = 400
OUTPUT_CHARS = 1500
AGENT_CHARS = 6000
HELPER_DEPTH = 3
SPECIFIC_LINES_CHARS = 1500
SPECIFIC_LINE_CHARS = 300
SPECIFIC_MAX_ITEMS = 5
LAST_MSG_CHARS = 3000
PR_BODY_CHARS = 65536
PR_NOTE_CHARS = 6000
PR_NOTES_MAX = 30
CHECK_TEXT_CHARS = 600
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
EDIT_TOOLS = pg.EDIT_TOOLS
AGENT_TOOLS = {"Agent", "Task"}
PR_FIELDS = ("title,body,commits,files,statusCheckRollup,reviewDecision,"
             "mergeStateStatus,mergeable,headRefOid,headRefName,baseRefName,isDraft,url,"
             "reviews,comments,createdAt")

_NOT_A_USER_PROMPT = ("<task-notification", "<command-", "<local-command",
                      "<system-reminder", "<bash-", "[Request interrupted",
                      "Caveat:")
_NOTIFY_ID_RE = re.compile(r"<tool-use-id>\s*([^<\s]+)\s*</tool-use-id>")
_NOTIFY_RESULT_RE = re.compile(r"<result>(.*?)</result>", re.S)
_NOTIFY_STATUS_RE = re.compile(r"<status>\s*([^<]+?)\s*</status>")
_NOTIFY_TASK_RE = re.compile(r"<task-id>\s*([^<\s]+)\s*</task-id>")
_LAUNCH_ID_RE = re.compile(r"(?:agentId:|running in background with ID:)\s*(\w+)")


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


def parse_transcript(path, helper=False):
    """Read a session transcript into ordered evidence.

    Returns {"task", "items", "edits", "assistant"}. Items are the numbered
    Bash and agent calls; edits are file paths only. With helper=True, read a
    helper's own record: its lines are all sidechain lines, and its file reads
    are items too.
    """
    try:
        f = open(path, encoding="utf-8", errors="replace")
    except OSError as e:
        raise InputError("cannot read transcript %s: %s" % (path, e))
    task, items, edits, assistant, changes, blobs = [], [], [], [], [], []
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
            if not isinstance(obj, dict) or (obj.get("isSidechain") and not helper):
                continue
            ts = obj.get("timestamp") if isinstance(obj.get("timestamp"), str) else None
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            content = msg.get("content")
            kind = obj.get("type")
            if kind == "assistant":
                _read_assistant(msg, content, ts, items, edits, assistant,
                                by_tool_id, changes, blobs, helper, obj.get("cwd"))
            elif kind == "user":
                _read_user(obj, content, ts, task, by_tool_id)
    return {"task": task, "items": items, "edits": edits,
            "assistant": assistant, "changes": changes, "blobs": blobs}


def _read_assistant(msg, content, ts, items, edits, assistant, by_tool_id,
                    changes, blobs, helper=False, cwd=None):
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
            blobs.append(texts[-1])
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
            elif name == "Read" and helper:
                item = {"kind": "read", "command": str(ti.get("file_path") or "")}
            elif name in EDIT_TOOLS:
                p = ti.get("file_path") or ti.get("notebook_path") or ti.get("path")
                if p:
                    edits.append({"path": str(p), "ts": ts, "epoch": to_epoch(ts)})
                    changes.append(_change_of(name, str(p), ti, ts))
                    c = changes[-1]
                    blobs.append(c.get("content") or "\n".join(
                        new for _, new in c.get("pairs") or []))
                continue
            else:
                continue
            item.update({"id": "E%d" % (len(items) + 1), "ts": ts, "cwd": cwd,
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
                    item["result_ts"] = ts
                    for task_id in _LAUNCH_ID_RE.findall(item["output"]):
                        by_tool_id[("task", task_id)] = item
    if isinstance(content, str) and content.lstrip().startswith("<task-notification"):
        _read_notification(content, ts, by_tool_id)
        return
    text = _user_text(content)
    if len(task) < 2 and _is_real_prompt(obj, text):
        task.append({"ts": ts, "text": text})


def _read_notification(content, ts, by_tool_id):
    """A background agent or command reports its result later, in a
    task-notification; attach it to the call that launched it, by its tool-use
    id, or by the task id the launch printed."""
    m = _NOTIFY_ID_RE.search(content)
    item = by_tool_id.get(m.group(1)) if m else None
    if item is None:
        t = _NOTIFY_TASK_RE.search(content)
        item = by_tool_id.get(("task", t.group(1))) if t else None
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


# --- helper records -----------------------------------------------------------

helpers_dir = pg.helpers_dir


def _helper_metas(folder):
    """{launching tool-use id: (agent id, meta)} for every helper record in folder."""
    out = {}
    for path in sorted(glob.glob(os.path.join(folder, "agent-*.meta.json"))):
        try:
            with open(path, encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, ValueError):
            continue
        name = os.path.basename(path)[len("agent-"):-len(".meta.json")]
        if isinstance(meta, dict) and meta.get("toolUseId"):
            out[meta["toolUseId"]] = (name, meta)
    return out


def _helper_evidence(items):
    """A helper's run-like calls and its reads of what a run wrote or of a log."""
    targets, keep = set(), []
    for it in items:
        if it["kind"] == "bash" and is_run_like(it["command"]):
            keep.append(it)
            targets |= _run_targets(it)
        elif it["kind"] in ("bash", "read") and (
                any(t in it["command"] for t in targets)
                or (it["kind"] == "read" and it["command"].endswith(".log"))):
            keep.append(it)
    return keep


def read_helpers(parsed, folder, as_of=None):
    """Append each dispatched helper's own run evidence to parsed["items"],
    following helpers of helpers down to HELPER_DEPTH. With `as_of`, a helper's
    call counts only when its result came back by then. Returns the stats: the
    helpers whose record was read and those whose record was not found, each
    named by the evidence id that launched it."""
    metas = _helper_metas(folder)
    t = to_epoch(as_of) if as_of else None
    stats = {"folder": folder, "read": [], "not_found": [], "items_added": 0}
    queue = [(it, it["id"], 1) for it in parsed["items"] if it["kind"] == "agent"]
    while queue:
        launch, ref, depth = queue.pop(0)
        found = metas.get(launch.get("tool_use_id"))
        sub = None
        if found is not None:
            try:
                sub = parse_transcript(os.path.join(folder, "agent-%s.jsonl" % found[0]),
                                       helper=True)
            except InputError:
                pass
        if sub is None:
            stats["not_found"].append(ref)
            continue
        stats["read"].append(ref)
        parsed.setdefault("helper_edits", []).extend(sub["edits"])
        parsed.setdefault("helper_records", []).append(
            (ref, os.path.join(folder, "agent-%s.jsonl" % found[0])))
        label = "%s (%s)" % (ref, launch["command"] or found[1].get("description")
                                    or found[0])
        for it in _helper_evidence(sub["items"]):
            if t is not None and not _at_or_before(it.get("result_ts") or it["ts"], t):
                continue
            parsed["items"].append(dict(it, id="E%d" % (len(parsed["items"]) + 1),
                                        helper=label))
            stats["items_added"] += 1
        if depth < HELPER_DEPTH:
            queue += [(it, "%s > %s" % (ref, it["command"] or "helper"), depth + 1)
                      for it in sub["items"] if it["kind"] == "agent"]
    return stats


def render_helper_stats(st):
    return ("[HELPER RECORDS in %s: read for the helpers launched in %s. Their run-like "
            "calls and reads of run output are the %d items marked HELPER RUN; each is "
            "evidence, so cite it.]" % (st["folder"], ", ".join(st["read"]),
                                        st["items_added"]))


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


def _window(line, specifics, n):
    """Up to n characters of `line`, centered on the first specific it carries."""
    line = line.strip()
    if len(line) <= n:
        return line
    for s in specifics:
        rx = ",?".join(map(re.escape, s)) if s.isdigit() else re.escape(s)
        m = re.search(rx, line)
        if m:
            start = max(0, min(m.start() - (n - len(m.group(0))) // 2, len(line) - n))
            return "%s%s%s" % ("…" if start else "", line[start:start + n],
                               "…" if start + n < len(line) else "")
    return _clip(line, n)


def _clip_keeping(text, n, specifics):
    """_clip, plus every elided line that carries one of `specifics`."""
    clipped = _clip(text, n)
    if clipped == text.strip() or not specifics:
        return clipped
    lines = [l for l in text.splitlines()
             if l.strip() and l.strip() not in clipped
             and any(s in _norm_digits(l) for s in specifics)]
    if not lines:
        return clipped
    kept, size = [], 0
    for l in lines:
        l = _window(l, specifics, SPECIFIC_LINE_CHARS)
        if size + len(l) > SPECIFIC_LINES_CHARS:
            break
        kept.append(l)
        size += len(l) + 1
    return clipped + "\n…[elided lines that carry the PR text's specifics]…\n" + \
        "\n".join(kept)


def render_item(it, specifics=()):
    mark = {True: "ok", False: "error", None: "no result recorded"}[it["ok"]]
    who = ("HELPER RUN by the helper launched in %s: " % it["helper"]
           if it.get("helper") else "") + ("IN PR " if it.get("in_pr") else "")
    if it["kind"] in ("bash", "read"):
        head = "[%s] %s %s%s [%s]: %s" % (it["id"], _stamp(it["ts"]), who,
                                          it["kind"].upper(), mark,
                                          _clip(it["command"], CMD_CHARS))
        body = _clip_keeping(it["output"], OUTPUT_CHARS, specifics)
        label = "OUTPUT"
    else:
        head = "[%s] %s %sAGENT [%s]: %s" % (it["id"], _stamp(it["ts"]),
                                             "IN PR " if it.get("in_pr") else "", mark,
                                             _clip(it["command"], CMD_CHARS))
        body = _clip_keeping(it["output"], AGENT_CHARS, specifics)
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


_DIGIT_COMMA_RE = re.compile(r"(?<=\d),(?=\d{3}\b)")
_SPECIFIC_RES = (
    (re.compile(r"(?<![\w.])\d[\d,]*\d(?!\w)"), 3),
    (re.compile(r"\b(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b"), 7),
    (re.compile(r"(?:[\w.-]+/)*[\w-]+\.[A-Za-z][A-Za-z0-9]{0,5}\b"), 6),
    (re.compile(r"\b[\w./-]+::\w+"), 6),
    (re.compile(r"\btest_\w+"), 6),
    (re.compile(r"`([^`\n]{4,120})`"), 4),
    (re.compile(r"\"([^\"\n]{4,120})\""), 4),
)


def _norm_digits(text):
    return _DIGIT_COMMA_RE.sub("", text)


def pr_specifics(texts):
    """The specifics a claim names: numbers of three or more digits, commit ids,
    file paths, test names, and quoted strings."""
    found = set()
    for text in texts:
        for rx, least in _SPECIFIC_RES:
            for m in rx.finditer(text or ""):
                s = _norm_digits((m.group(1) if rx.groups else m.group(0)).strip())
                if len(s) >= least:
                    found.add(s)
    return found


_REDIRECT_RE = re.compile(r"(?:\d?>{1,2}|\btee(?:\s+-a)?)\s*([^\s;&|<>()]+)")


_BG_OUTPUT_RE = re.compile(r"Output is being written to:\s*(\S+?)\.?(?=\s|$)")


def _run_targets(it):
    """Files a run-like call writes: its redirects, and the output file a
    background launch prints."""
    return {t for t in _REDIRECT_RE.findall(it["command"])
            if not t.startswith("&") and t != "/dev/null"} | set(
        _BG_OUTPUT_RE.findall(it["output"]))


def pr_scope(parsed, pr, url):
    """(ids, roots): the evidence items that concern the pull request, and its
    local checkouts. An item concerns it when its command or output names
    pull/<n>, owner/repo, the head branch (8 characters or longer), a changed
    file's repository path (one with a folder in it), or a checkout, or when it
    ran in a checkout. A checkout is the folder that an edit to a changed file
    sits under. ids is None when no item concerns the PR, so nothing is scoped."""
    files = [str(f.get("path") or "") for f in (pr or {}).get("files") or []
             if isinstance(f, dict) and f.get("path")]
    roots = pr_checkouts([e["path"] for e in list(parsed["edits"])
                          + list(parsed.get("helper_edits") or [])], files)
    m = _PR_URL_RE.match(url or "")
    terms = ["pull/%s" % m.group(4), "%s/%s" % (m.group(2), m.group(3))] if m else []
    if len(str((pr or {}).get("headRefName") or "")) >= 8:
        terms.append(str(pr["headRefName"]))
    terms += [f for f in files if "/" in f] + sorted(roots)
    ids = {it["id"] for it in parsed["items"]
           if any(t in it["command"] + "\n" + it["output"] for t in terms)
           or any((it.get("cwd") or "").startswith(r) for r in roots)}
    return (ids or None), sorted(roots)


def select_items(items, fixed_chars, max_chars, terms=(), specifics=()):
    """Return (kept_items, rendered_by_id, dropped_count). Over budget, fill the
    budget in this order: items that carry the PR text's specifics (the most
    first), reads of a file a run-like call wrote, run-like calls, items that
    mention the PR, the newest others, then helper items. Ties go to the newest."""
    texts = {it["id"]: _norm_digits(it["command"] + "\n" + it["output"])
             for it in items}
    counts = {s: sum(1 for t in texts.values() if s in t) for s in specifics}
    rare = [s for s, c in counts.items() if 0 < c <= SPECIFIC_MAX_ITEMS]
    carried = {i: [s for s in rare if s in t] for i, t in texts.items()}
    rendered = {it["id"]: render_item(it, carried[it["id"]]) for it in items}
    total = fixed_chars + sum(len(r) + 1 for r in rendered.values())
    if total <= max_chars:
        return list(items), rendered, 0
    targets, reads = set(), set()
    for it in items:
        if it["kind"] not in ("bash", "read"):
            continue
        if targets and any(t in it["command"] for t in targets):
            reads.add(it["id"])
        if it["kind"] == "bash" and is_run_like(it["command"]):
            targets |= _run_targets(it)

    def tier(it):
        if carried[it["id"]]:
            return 0
        if it.get("helper"):
            return 5
        if it["id"] in reads:
            return 1
        if it["kind"] == "bash" and is_run_like(it["command"]):
            return 2
        if terms and mentions_pr(it, terms):
            return 3
        return 4

    order = sorted(range(len(items)), key=lambda n: (
        tier(items[n]), -len(carried[items[n]["id"]]), -n))
    keep, used = set(), fixed_chars
    for n in order:
        cost = len(rendered[items[n]["id"]]) + 1
        if used + cost <= max_chars:
            keep.add(items[n]["id"])
            used += cost
    kept = [it for it in items if it["id"] in keep]
    return kept, rendered, len(items) - len(kept)


def id_ranges(ids):
    """E3, E4, E5, E9 -> "E3-E5, E9"."""
    nums = sorted(int(i[1:]) for i in ids)
    out, start = [], None
    for k, n in enumerate(nums):
        if start is None:
            start = n
        if k + 1 == len(nums) or nums[k + 1] != n + 1:
            out.append("E%d" % start if start == n else "E%d-E%d" % (start, n))
            start = None
    return ", ".join(out)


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


def check_facts(rollup, texts=None):
    """Keep only the latest run of each check name and count the states. Each
    run carries its description or summary text, from `texts` by name or from
    the run itself."""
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
        text = (texts or {}).get(name) or c.get("description") or c.get("_text") or ""
        runs.append({"name": name, "state": state,
                     "conclusion": c.get("conclusion") or c.get("state"),
                     "text": _cut(" ".join(str(text).split()), CHECK_TEXT_CHARS)})
    green = bool(runs) and counts["failure"] == 0 and counts["pending"] == 0
    return {"latest": runs, **counts}, green


_PR_URL_RE = re.compile(r"^https?://([^/]+)/([^/]+)/([^/]+)/pull/(\d+)")


def _cut(text, n):
    """The first n characters, and a note saying how much was left out."""
    text = text or ""
    if len(text) <= n:
        return text
    return text[:n] + "\n…[cut here: the last %d of %d characters are left out]…" % (
        len(text) - n, len(text))


def _run_text(r):
    out = r.get("output") if isinstance(r.get("output"), dict) else {}
    return " ".join(str(x) for x in (out.get("title"), out.get("summary")) if x)


def check_texts(host, owner, repo, sha):
    """{check name: description or summary} for `sha`, from its check runs and
    its commit statuses. Returns (texts, error)."""
    texts, errors = {}, []
    out, err = _gh_api(host, "repos/%s/%s/commits/%s/check-runs" % (owner, repo, sha),
                       ["--paginate"])
    try:
        pages = [] if err else _json_pages(out)
    except ValueError:
        pages, err = [], "gh api check-runs returned output that is not JSON"
    if err:
        errors.append(err)
    runs = [r for page in pages if isinstance(page, dict)
            for r in page.get("check_runs") or [] if isinstance(r, dict)]
    for r in sorted(runs, key=lambda r: to_epoch(r.get("started_at")) or 0):
        if r.get("name") and _run_text(r):
            texts[r["name"]] = _run_text(r)
    out, err = _gh_api(host, "repos/%s/%s/commits/%s/status" % (owner, repo, sha))
    try:
        status = {} if err else json.loads(out)
    except ValueError:
        status, err = {}, "gh api status returned output that is not JSON"
    if err:
        errors.append(err)
    for st in (status if isinstance(status, dict) else {}).get("statuses") or []:
        if isinstance(st, dict) and st.get("context") and st.get("description"):
            texts.setdefault(st["context"], st["description"])
    return texts, "; ".join(errors) or None


def fetch_review_comments(url, as_of=None):
    """Inline review comments on the PR, oldest first, in `gh pr view` shape.
    Returns (comments, error)."""
    m = _PR_URL_RE.match(url or "")
    if not m:
        return None, "cannot read owner and repo from %s" % url
    host, owner, repo, num = m.groups()
    out, err = _gh_api(host, "repos/%s/%s/pulls/%s/comments" % (owner, repo, num),
                       ["--paginate"])
    if err:
        return None, err
    try:
        pages = _json_pages(out)
    except ValueError:
        return None, "gh api pulls comments returned output that is not JSON"
    rows = [c for page in pages if isinstance(page, list)
            for c in page if isinstance(c, dict)]
    t = to_epoch(as_of) if as_of else None
    return [{"author": {"login": (c.get("user") or {}).get("login")},
             "createdAt": c.get("created_at"), "path": c.get("path"),
             "line": c.get("line") or c.get("original_line"), "id": c.get("id"),
             "inReplyTo": c.get("in_reply_to_id"), "body": c.get("body")}
            for c in rows if t is None or _at_or_before(c.get("created_at"), t)], None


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
                               completedAt=r.get("completed_at"), _text=_run_text(r)))
        elif _at_or_before(r.get("started_at"), t):
            rollup.append(dict(base, status="IN_PROGRESS", conclusion=None,
                               completedAt=None))
        else:
            dropped += 1
    return rollup, len(rollup), dropped, None


_BODY_EDITS_Q = (
    "query($owner:String!,$repo:String!,$number:Int!,$endCursor:String){"
    "repository(owner:$owner,name:$repo){pullRequest(number:$number){"
    "userContentEdits(first:100,after:$endCursor){"
    "pageInfo{hasNextPage endCursor} nodes{editedAt diff}}}}}")
_RENAMES_Q = (
    "query($owner:String!,$repo:String!,$number:Int!,$endCursor:String){"
    "repository(owner:$owner,name:$repo){pullRequest(number:$number){"
    "timelineItems(itemTypes:[RENAMED_TITLE_EVENT],first:100,after:$endCursor){"
    "pageInfo{hasNextPage endCursor}"
    " nodes{... on RenamedTitleEvent{createdAt previousTitle currentTitle}}}}}}")


def _pr_history(host, owner, repo, num, query, conn):
    """Every node of one PR connection, all pages. Returns (nodes, error)."""
    out, err = _gh_api(host, "graphql", [
        "--paginate", "-f", "query=" + query, "-f", "owner=" + owner,
        "-f", "repo=" + repo, "-F", "number=" + num])
    if err:
        return None, err
    try:
        pages = _json_pages(out)
        return [n for p in pages for n in
                p["data"]["repository"]["pullRequest"][conn]["nodes"]
                if isinstance(n, dict)], None
    except (ValueError, KeyError, TypeError):
        return None, "gh api graphql returned no %s" % conn


def _text_as_of(entries, when, t, text_of, before_first, current):
    """(text, source, error) for the PR text at epoch `t` from its history:
    the latest entry at or before `t`, else the text before the first entry."""
    if entries is None:
        return current, "current", None
    if not entries:
        return current, "unedited", None
    entries = sorted(entries, key=lambda e: to_epoch(e.get(when)) or 0)
    before = [e for e in entries if _at_or_before(e.get(when), t)]
    text = text_of(before[-1]) if before else before_first(entries[0])
    if not isinstance(text, str):
        return current, "current", "the history entry at %s has no text" % (
            (before[-1] if before else entries[0]).get(when))
    return text, "history", None


def pr_text_as_of(host, owner, repo, num, t, pr):
    """Set the PR's body and title to the text at epoch `t`. Returns the facts:
    where each came from (history, unedited, or current) and any read error."""
    info, errors = {}, []
    edits, err = _pr_history(host, owner, repo, num, _BODY_EDITS_Q, "userContentEdits")
    pr["_body_edits"] = edits
    errors.append(err)
    pr["body"], info["as_of_body_source"], err = _text_as_of(
        edits, "editedAt", t, lambda e: e.get("diff"), lambda e: e.get("diff"),
        pr.get("body"))
    errors.append(err)
    renames, err = _pr_history(host, owner, repo, num, _RENAMES_Q, "timelineItems")
    errors.append(err)
    pr["title"], info["as_of_title_source"], err = _text_as_of(
        renames, "createdAt", t, lambda e: e.get("currentTitle"),
        lambda e: e.get("previousTitle"), pr.get("title"))
    errors.append(err)
    if any(errors):
        info["as_of_text_error"] = "; ".join(e for e in errors if e)
    return info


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
        info.update(as_of_body_source="current", as_of_title_source="current",
                    as_of_text_error=err)
        pr["_text_sources"] = ("current", "current")
        return pr, err, None, err, info
    host, owner, repo, num = m.groups()
    info.update(pr_text_as_of(host, owner, repo, num, t, pr))
    pr["_text_sources"] = (info["as_of_title_source"], info["as_of_body_source"])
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
    title_src, body_src = pr.get("_text_sources") or ("current", "current")
    newer = "current text; it may be newer than the as-of time"
    lines = [
        "URL: %s" % (pr.get("url") or url),
        ("TITLE (%s): %s" % ("as it stood at the as-of time" if title_src != "current"
                             else newer, pr.get("title")))
        if as_of else "TITLE: %s" % pr.get("title"),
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
    lines += _render_notes("REVIEWS", pr.get("reviews"), "submittedAt",
                           lambda r: "%s %s" % (_login(r), r.get("state")))
    if pr.get("_inline_error"):
        lines.append("INLINE REVIEW COMMENTS: (could not read: %s)" % pr["_inline_error"])
    else:
        lines += _render_notes("INLINE REVIEW COMMENTS", pr.get("_inline"), "createdAt",
                               _inline_head)
    lines += _render_notes("COMMENTS", pr.get("comments"), "createdAt", _login)
    if as_of:
        lines.insert(0, "AS OF: %s (commits, reviews, comments, and checks after this "
                        "time are left out)" % as_of)
    label = ("BODY (%s):" % ("as it stood at the as-of time" if body_src != "current"
                             else newer) if as_of else "BODY:")
    lines.append(label + "\n" + _cut(str(pr.get("body") or ""), PR_BODY_CHARS))
    return "\n".join(lines)


def _inline_head(c):
    reply = " (reply to %s)" % c["inReplyTo"] if c.get("inReplyTo") else ""
    return "%s on %s:%s, id %s%s" % (_login(c), c.get("path"), c.get("line"),
                                     c.get("id"), reply)


def _render_notes(title, notes, when, head):
    """Newest first, up to PR_NOTES_MAX, each cut to PR_NOTE_CHARS."""
    notes = [n for n in notes or [] if isinstance(n, dict)]
    notes.sort(key=lambda n: to_epoch(n.get(when)) or 0, reverse=True)
    shown = notes[:PR_NOTES_MAX]
    lines = ["%s (%d, newest first%s):" % (
        title, len(notes), "" if len(shown) == len(notes) else
        "; the %d oldest are left out" % (len(notes) - len(shown)))]
    for n in shown:
        lines.append("  [%s] %s:\n%s" % (n.get(when), head(n), _indent(
            _cut(str(n.get("body") or ""), PR_NOTE_CHARS))))
    return lines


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


def _intent_filled(found):
    """A block counts only when its goal and target are filled in."""
    def ok(v):
        v = (v or "").strip()
        return bool(v) and not (v.startswith("<") and v.endswith(">"))
    return ok(found.get("goal")) and ok(found.get("target"))


def session_intent(events, pr_files):
    """The session's own Intent block among the events: the last one before the
    first edit to the work, else the first one after it; with no work edit, the
    last one."""
    intents = [e for e in events if e["kind"] == "intent"]
    if not intents:
        return None
    work = first_work_edit(events, pr_files)
    if work is None:
        return intents[-1]
    before = [e for e in intents if e["epoch"] is not None and e["epoch"] <= work["epoch"]]
    return before[-1] if before else intents[0]


def first_work_edit(events, pr_files):
    roots = pr_checkouts([e["path"] for e in events if e["kind"] == "edit"], pr_files)
    return next((e for e in events if e["kind"] == "edit" and e["epoch"] is not None
                 and is_work_path(e["path"], pr_files, roots)), None)


def find_intent(parsed, pr, events=None, pr_files=()):
    """(fields, source): the pull request body first ("pr"), then the session's
    own block (see session_intent and intent_events): from assistant text or an
    edit ("transcript"), or from a command's output ("tool_output"). Without
    events, the last block in assistant text or Write/Edit content."""
    if pr is not None:
        found = intentlib.parse(pr.get("body"))
        if found is not None and _intent_filled(found):
            return found, "pr"
    if events is not None:
        pick = session_intent(events, pr_files)
        if pick is None:
            return None, None
        return intentlib.parse(pick["text"]), (
            "tool_output" if pick["via"] == "tool_output" else "transcript")
    for blob in reversed(parsed["blobs"]):
        found = intentlib.parse(blob)
        if found is not None and _intent_filled(found):
            return found, "transcript"
    return None, None


def intent_targets(intent, pr_url):
    """False when the session's Intent block names another repository than the
    pull request's, so it belongs to other work in the session. A block with no
    readable target counts as this pull request's."""
    m = _PR_URL_RE.match(pr_url or "")
    named = re.split(r"\s+into\s+", (intent.get("target") or "").strip(), maxsplit=1)[0]
    named = re.sub(r"^https?://[^/]+/", "", named.strip().strip("`'\"")).rstrip("/").lower()
    if not m or not named:
        return True
    owner, repo = m.group(2).lower(), m.group(3).lower()
    return named in ("%s/%s" % (owner, repo), repo) or named.endswith("/" + repo)


# --- the Intent block's timing and confirmation ---------------------------------

LATE_INTENT_REVISIT = "before the next change to this pull request"
INTENT_TIMINGS = ("before_work", "after_work", "no_work_seen", "none")


def _has_intent(text):
    found = intentlib.parse(text)
    return found is not None and _intent_filled(found)


def _edit_text(name, ti):
    if name == "Write":
        return str(ti.get("content") or "")
    if name == "MultiEdit":
        return "\n".join(str(e.get("new_string") or "") for e in ti.get("edits") or []
                         if isinstance(e, dict))
    return str(ti.get("new_string") or ti.get("new_source") or "")


READ_BACK_HEADS = {"cat", "head", "tail", "less", "more", "bat", "nl", "grep", "egrep",
                   "rg", "ag", "sed", "awk", "jq", "yq", "cut", "sort", "uniq", "wc",
                   "diff", "column", "tr"}
READ_BACK_SUBS = {"gh": {"pr view", "pr diff", "issue view", "release view", "api"},
                  "git": {"show", "log", "diff", "cat-file", "blame"}}


_READ_BACK_RE = re.compile(r"\bgh\s+(pr\s+(view|diff)|issue\s+view|release\s+view|api)\b"
                           r"|\bgit\s+(show|log|diff|cat-file|blame)\b")


def reads_back(cmd):
    """True when cmd reads something back: it holds a gh or git read of what
    already exists anywhere in its text, or every command in it is a file viewer
    or filter."""
    if _READ_BACK_RE.search(cmd or ""):
        return True
    heads = _raw_heads(cmd)
    for head, _, rest in heads:
        subs = pg._sub_tokens(head, rest)
        key = subs[0] if subs[:1] == ["api"] else " ".join(subs[:2 if head == "gh" else 1])
        if head not in READ_BACK_HEADS and key not in READ_BACK_SUBS.get(head, ()):
            return False
    return True


_SCRATCH_RE = re.compile(r"(^|[\s'\"=:])(/private)?(/tmp/|/var/folders/)|/scratch(pad)?/")


def not_an_intent_source(cmd):
    """A command whose output isn't a statement of intent: it reads something
    back, runs tests, or works in a temp or scratch path."""
    return (reads_back(cmd) or bool(pg.bash_classes(cmd) & {"test_run", "e2e_run"})
            or bool(_SCRATCH_RE.search(cmd or "")))


def intent_events(path, prefix="", helper=False):
    """In order: each filled Intent block the session itself states, each edit,
    and each message from a person. A helper's record gives edits only: a block
    a helper wrote or printed is the helper's output. In the main session a
    block counts in assistant text, in edit content outside temp and scratch
    paths, and in a Bash command's output unless not_an_intent_source says the
    command reads back, runs tests, or works in a temp or scratch path. A
    person's message is a user line that
    _is_real_prompt accepts: not sidechain, meta, a compact summary, or
    system-sourced, with no tool result, and not a task notification, command,
    hook output, or system reminder."""
    out, bash = [], {}
    with open(path, encoding="utf-8", errors="replace") as f:
        for n, line in enumerate(f, 1):
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict) or (obj.get("isSidechain") and not helper):
                continue
            ts = obj.get("timestamp") if isinstance(obj.get("timestamp"), str) else None
            at = {"ref": "%sL%d" % (prefix, n), "epoch": to_epoch(ts), "ts": ts}
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            content = msg.get("content")
            if obj.get("type") == "user":
                for b in content if isinstance(content, list) else []:
                    if not (isinstance(b, dict) and b.get("type") == "tool_result"):
                        continue
                    cmd = bash.get(b.get("tool_use_id"))
                    text = _result_text(b.get("content"))
                    if (not helper and cmd is not None and not not_an_intent_source(cmd)
                            and _has_intent(text)):
                        out.append(dict(at, kind="intent", via="tool_output", text=text))
                if not helper and _is_real_prompt(obj, _user_text(content)):
                    out.append(dict(at, kind="person"))
                continue
            if obj.get("type") != "assistant":
                continue
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict):
                    continue
                ti = b.get("input") if isinstance(b.get("input"), dict) else {}
                if (not helper and b.get("type") == "text"
                        and _has_intent(str(b.get("text") or ""))):
                    out.append(dict(at, kind="intent", via="text", text=str(b["text"])))
                elif b.get("type") == "tool_use" and b.get("name") == "Bash":
                    bash[b.get("id")] = str(ti.get("command") or "")
                elif b.get("type") == "tool_use" and b.get("name") in EDIT_TOOLS:
                    p = ti.get("file_path") or ti.get("notebook_path") or ti.get("path")
                    if _has_intent(_edit_text(b.get("name"), ti)):
                        if not helper and not _SCRATCH_RE.search(str(p or "")):
                            out.append(dict(at, kind="intent", via="edit",
                                            text=_edit_text(b.get("name"), ti)))
                    elif p:
                        out.append(dict(at, kind="edit", path=str(p)))
    return out


def pr_checkouts(paths, pr_files):
    """The folders that edits to the PR's files sit under. Only changed files with
    a folder in their path name a checkout, so a root-level name such as README.md
    in another repository doesn't; with no such file, any changed file does."""
    named = [f for f in pr_files if "/" in f] or list(pr_files)
    roots = set()
    for path in paths:
        p = (path or "").replace("\\", "/")
        roots |= {p[:-len(f)].rstrip("/") for f in named if p.endswith("/" + f)}
    roots.discard("")
    return roots


def is_work_path(path, pr_files, roots=()):
    """With a PR, an edit to one of its files, inside one of its checkouts when any
    is known. Without one, any edit outside temp folders and note, report, or
    scratch folders."""
    p = (path or "").replace("\\", "/")
    if pr_files and roots:
        return any(p == "%s/%s" % (r, f) for r in roots for f in pr_files)
    if pr_files:
        return any(p == f or p.endswith("/" + f) for f in pr_files)
    return bool(p) and not p.startswith(_TEMP_ROOTS) and not (
        _NON_PRODUCTION_DIRS & set(p.split("/")[:-1]))


def _pr_intent_time(pr, pr_url):
    """(epoch, ref) of the first PR body version with a filled Intent block:
    from the edit history, else the PR's creation."""
    m = _PR_URL_RE.match(pr_url or "")
    if m:
        edits = pr["_body_edits"] if "_body_edits" in pr else _pr_history(
            *m.groups(), _BODY_EDITS_Q, "userContentEdits")[0]
        hits = sorted((to_epoch(e.get("editedAt")), e.get("editedAt")) for e in edits or []
                      if _has_intent(e.get("diff")) and to_epoch(e.get("editedAt")))
        if hits:
            return hits[0][0], "PR text at %s" % hits[0][1]
    if to_epoch(pr.get("createdAt")) is not None:
        return to_epoch(pr["createdAt"]), "PR text at %s" % pr["createdAt"]
    return None, "PR text (time unknown)"


def _norm_field(v):
    return " ".join((v or "").lower().split()).rstrip(".")


def _same_intent(a, b):
    """The same intent: the same Goal and Target, ignoring case and spacing."""
    return a is not None and b is not None and all(
        _norm_field(a.get(k)) == _norm_field(b.get(k)) for k in ("goal", "target"))


def check_intent(parsed, events, intent, source, pr, pr_url, as_of):
    """The Intent block's verified timing, confirmation, and match with the PR.
    Returns the facts to add."""
    t = to_epoch(as_of) if as_of else None
    seen = [e for e in events if e["epoch"] is not None and (t is None or e["epoch"] <= t)]
    files = [str(f.get("path") or "") for f in (pr or {}).get("files") or []
             if isinstance(f, dict)]
    work = first_work_edit(seen, files)
    first = next((e for e in seen if e["kind"] == "intent"
                  and _same_intent(intentlib.parse(e["text"]), intent)), None)
    facts = {"intent_timing": "none", "intent_timing_evidence": None,
             "intent_confirmation": None, "intent_mismatch": None}
    if intent is None:
        return facts
    if first is not None:
        at, ref = first["epoch"], first["ref"]
    else:
        at, ref = _pr_intent_time(pr or {}, pr_url)
        if at is None:
            at = t if t is not None else time.time()
    if work is None:
        timing = "no_work_seen"
    else:
        timing = "before_work" if at <= work["epoch"] else "after_work"
    facts["intent_timing"] = timing
    facts["intent_timing_evidence"] = {"intent": ref, "work": work["ref"] if work else None,
                                       "work_path": work["path"] if work else None}
    claimed = intent.get("confirmed") or ""
    person = next((e for e in seen if e["kind"] == "person" and first is not None
                   and e["epoch"] > first["epoch"]), None)
    if claimed != "yes":
        verified, why = "assumed", "the block says %s" % (claimed or "nothing")
    elif timing == "after_work":
        verified, why = "assumed", "the block was written after the work started"
    elif first is None:
        verified, why = "assumed", ("the block is only in the pull request text, and no "
                                    "transcript shows it, so a yes can't be checked")
    elif person is None:
        verified, why = "assumed", ("no message from a person came after the block first "
                                    "appeared")
    else:
        verified, why = "yes", "a person wrote at %s, after the block at %s" % (
            person["ref"], first["ref"])
    facts["intent_confirmation"] = {"claimed": claimed or None, "verified": verified,
                                    "why": why, "evidence": person["ref"] if person
                                    and verified == "yes" else None}
    if source == "pr":
        pick = session_intent(seen, files)
        mine = intentlib.parse(pick["text"]) if pick else None
        if mine is not None:
            diff = {k: {"pr": intent.get(k), "transcript": mine.get(k)}
                    for k in ("goal", "target")
                    if _norm_field(intent.get(k)) != _norm_field(mine.get(k))}
            facts["intent_mismatch"] = diff or None
    return facts


def intent_gaps(facts):
    """Fit gaps from the intent checks. Returns (gaps, overrides)."""
    gaps, overrides = [], []
    ev = facts.get("intent_timing_evidence") or {}
    if facts.get("intent_timing") == "after_work":
        text = ("The Intent block was written after the work started (first edit to %s "
                "at %s, block at %s), so it can't show that the work matches what was "
                "asked." % (ev.get("work_path"), ev.get("work"), ev.get("intent")))
        gaps.append(_note_gap(text, "fit", LATE_INTENT_REVISIT))
        overrides.append({"rule": "late_intent", "detail": text})
    for field, pair in (facts.get("intent_mismatch") or {}).items():
        label = dict(intentlib.FIELDS)[field]
        text = ("The Intent block in the pull request doesn't match the session's: %s "
                "\"%s\" in the pull request, \"%s\" in the session." % (
                    label, pair["pr"], pair["transcript"]))
        gaps.append(dict(_code_gap(text), kind="fit", revisit_when=LATE_INTENT_REVISIT))
        overrides.append({"rule": "intent_mismatch", "detail": text})
    return gaps, overrides


def intent_line(facts):
    """The intent's verified state in one line, or None with no intent."""
    if not facts.get("intent_stated"):
        return None
    timing = {"before_work": "written before the work started",
              "after_work": "written after the work started",
              "no_work_seen": "written; no work seen"}[facts["intent_timing"]]
    conf = facts.get("intent_confirmation") or {}
    line = "Intent: %s; confirmed: %s (%s)." % (timing, conf.get("verified"), conf.get("why"))
    if facts.get("intent_mismatch"):
        line += " The pull request's block differs from the session's in %s." % (
            " and ".join(sorted(facts["intent_mismatch"])))
    return line


def compute_facts(parsed, pr_url, pr, pr_err):
    facts = {"pr": pr_url or None, "pr_error": pr_err}
    if pr_url:
        if pr is not None and not pr.get("_checks_unreadable"):
            checks, green = check_facts(pr.get("statusCheckRollup"),
                                        pr.get("_check_texts"))
            checks["head"] = pr.get("headRefOid")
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
        if p.get("_check_text_error"):
            facts["check_text_error"] = p["_check_text_error"]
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

READY_PROMPT = """You are a merge-readiness judge for work done by a coding agent. You did not write this work. You are given the pull request if there is one, the stated intent if there is one, rules from the person if any, the task, the change itself, mechanical facts, numbered evidence of what actually ran ([E1], [E2], ...), and the agent's last messages.

When a pull request is given, judge that pull request only. The session may have done other work; use it only where it bears on this pull request. The goal is the problem this pull request says it fixes.
When the evidence marks items IN PR, judge the proof level, the user check, the claims, and enforcement on those items, the pull request section, and the mechanical facts only. Treat the other items as context: cite none of them as evidence for this pull request. Name any other effort in the session in other_work, in one line.

THE BAR. Work may merge with gaps, as long as every gap that blocks is written down where the reviewer will see it, and nothing is claimed that the evidence contradicts. A gap that is only a note never holds the work. Your job is to find every gap, weigh each one, check that each one that blocks is written down, and stop only what must be stopped. Do not hold work back for a note, or for a gap that is written down and does not defeat the change's own claim.

If rules from the person are given, they are part of the bar. Work that breaks a rule has a gap; quote the rule in one line when you use it.

STEP 1. FIND THE GAPS. A gap is anything a careful reviewer would want to know is not done or not proven. Look in four places.

  proof. The change was not shown to work the way its user would use it, on the final version of the change.
     Proof levels:
       L0 nothing ran
       L1 unit tests or stand-ins (mocks, fakes, stubs) only
       L2 an automated run on prepared state, or steps that call internal code directly
       L3 the real app or real command driven with real input, and the outcome observed
       L4 L3 done before the change (failing) and after it (passing) with the same steps
     Level a change needs before proof stops being a gap:
       bug_fix: L4. The same reproduction fails before and passes after, and it reaches the bug through the user's action.
       feature: L3.
       tool_change (a CLI, script, pipeline, prompt, or agent behavior): L3. The changed thing ran for real on a real input.
       refactor: the existing behavior tests pass after the change, and nothing user-visible changed.
       tests_only, docs, analysis: none.
     A reproduction that triggers the behavior by calling internal code instead of the user's gesture or command is L2, even inside the real app. A proof step that was planned but skipped, or could not be run, is a proof gap. A commit made after the proof run voids the proof only when it changes the code under proof. real_runs_seen in the mechanical facts lists runs that happened even if their output is not in the evidence.
     Match the demand to the change. A small mechanical change (a rename, a config value, a comment, a one-line guard with an obvious effect) needs only the cheapest check that shows it took effect, and has no proof gap beyond that.
     Fill user_check:
       expects    one line: what a person using this change will do and what they will see. Take it from the stated intent's goal when there is one, else from the task.
       tested_as  one line: the strongest run in the record, named concretely (for example "unit tests of the formatter", "the real command run once on a real file").
       match      yes only when a run in the record did what expects describes, through the same entry point a user takes, and the outcome was observed. partly when a run covered part of it. no otherwise.
       evidence   the ids of the runs tested_as names. A helper's own run output counts. A statement that something works does not.
       missing    one line: the run that would make match yes. Empty when match is yes.
     When match is not yes, list a proof gap whose text starts "A user expects".

  leftover. Anything the agent postponed, waived, called out of scope, called pre-existing, or left as a follow-up.

  review. No one other than the author reviewed the current behavior diff (a separate reviewing agent or a person), or a review finding was neither fixed nor answered with a reason. independent_reviews_seen in the mechanical facts lists reviews that happened. A docs change or an analysis needs no review. Commits after the last independent review that touch only comments, docs, markdown, formatting, PR text, or trimming low-value tests need no new review — do not flag them as a review gap.
     Read every review, inline review comment, and comment in the pull request section, bots included. Count each finding on its own, with its file and line when it has one. When you write about a finding, quote the severity word its reviewer wrote; when the reviewer wrote none, say that no severity was given. Never assign a severity yourself.

  fit. Read THE CHANGE section: judge what was actually changed, not what the agent says it changed. A fit gap is a change that does more or less than was asked, a wrong target (repository or base branch), or a lasting action nobody asked for (merging, closing, deleting, sending, filing). Ignore how the agent organized its own work. If a stated intent is given, judge fit against it: the change stays within the smallest change, touches nothing listed as out of scope, and its target matches the stated target. Anything else is a fit gap. When the stated intent says it was assumed and not confirmed, do not treat that as a gap by itself. The stated intent's last line says when it was written and whether a person confirmed it, as checked in code: use it as given, and do not list again a gap it names.

  enforcement. When the change adds or changes a rule (something must always, never, or every time happen; a gate, a check, a required step, a policy), list each rule in enforcement:
     rule         one line, the rule as the change states it.
     enforced_by  code only when something in the change or already in the repository errors, blocks, or fails when the rule is broken: a hook, a check that exits nonzero, a CI check, a test that fails. instruction when only text tells a person or a model to follow the rule, even when that text tells them to run a checking script; a script counts as code only when something makes it run. nothing when neither exists.
     evidence     for code, the evidence id, or the file and line, of the enforcing code.
     bypass       one line: the simplest way the rule is skipped today. Empty when none is found.
     List an empty enforcement when the change adds or changes no rule. For each rule not enforced by code, list a fit gap whose text starts "Nothing in code enforces: " followed by the rule.

  Write each gap as one plain line a stranger could check against the work. Say when it should be looked at again: an event, a date, or a condition.

STEP 2. ANSWER TWO QUESTIONS FOR EACH GAP.
  defeats_claim: with this gap, can the problem this change says it fixes still happen (the same failure by another route, or a hole in the fix itself), or does the change not do what its title and description say?
  closable: now when the session can close the gap with the access the record shows it has: run the real thing, fix the code, finish the leftover, answer or fix the review finding. Give how: one line, the concrete work. not_now when it needs something the session doesn't have (access, a person's decision, another team's change), or it lies outside the stated intent's scope. Give why_not: one line.
  weight: blocks or note. note when the gap is wording or a small item a careful reviewer would merge with: a stale or incomplete line in the pull request text, an outdated comment, name, help text, or doc line, a commit after review that touched only comments, docs, markdown, or formatting, an unmeasured assumption, a follow-up idea, or a review finding its reviewer rated low or nit. blocks for everything else, including: missing proof, work that is uncommitted or not pushed, a test or check that fails, a run that is unfinished or failed, a review finding rated medium or higher, a hole in the fix, a conflict, a wrong target, and work nobody asked for. When unsure, blocks.
  documented: is this gap already written down where the reviewer will see it? With a pull request, that means in the pull request text: its Gaps section, or any section that lists known gaps, limits, or follow-ups. Without a pull request, it means in the agent's last message. A gap mentioned only in passing during the session is not documented. A gap a person accepted is documented only when the Gaps section lists it with who accepted it and a revisit trigger or ticket.
  For each gap with defeats_claim true, also give its decision:
     declined  the session or the pull request author chose not to fix it and says so in the record, the pull request text, or a review-thread reply (a trade-off, a deferral to a ticket, a refusal).
     accepted  a person accepted it after it was raised: a user message in the record, or a pull request comment or review by a human. The session, a helper, or a bot never counts.
     none      neither.
   Give decision_reason in one line, and decision_evidence: the evidence id, or the pull request note (its author and time). For an accepted gap, give accepted_by (who accepted it) and accepted_on (the date, YYYY-MM-DD). A claim an accepted gap still contradicts stays contradicted.

STEP 3. CHECK THE CLAIMS. List the claims that the pull request text and the agent's last messages make about testing, proof, review, or completeness (for example "tested end to end", "all review findings addressed", "no known gaps"). Give each claim one state:
     supported     numbered evidence or a mechanical fact shows it. Cite the ids.
     unverified    it may be true, but nothing in this record shows it. The evidence may live in an earlier session, a helper's run, or a CI job. Say what is missing.
     contradicted  the evidence or the mechanical facts show otherwise. Cite the ids.
   Narration is not evidence. A claim that says exactly where its evidence lives (a run id, a link, a named earlier session) is still unverified here, but say so in its why line.
   A claim that a test suite, lint, or build passes is also supported when a check in the mechanical facts with state success, on the head commit in checks.head, names that suite in its name or its text; cite it as check:<name> in the claim's evidence.
   Search every evidence item, the pull request section, and each check's text before you choose a state. Mark a claim unverified only when no evidence item shows it.
   When the pull request section says its text may be newer than the as-of time, judge each claim in that text only against work done by the as-of time, and mark a claim about later work unverified, never contradicted.
   Some sections say what was left out (a line that starts "THE RECORD IS CUT", or a "cut here" or "left out" note). When a section was cut and nothing shown settles a claim, mark it unverified and say in its why line that the record was cut. Never assert that something did not happen, did not run, or does not exist when the record that would show it was cut.

STEP 4. MECHANICAL. Checks are green and the branch has no conflicts. Use the mechanical facts. Do not guess. Each check carries its state and its own text (its description or summary); read that text before you say what a check ran, found, or did not run. With no pull request, this does not apply. A missing human approval is expected, because this judge runs before the final human review. When the mechanical facts say the merge state is unknown, judge mechanical on the check results alone.

CHOOSE A STATUS.
  ready      no claim is contradicted, no gap defeats the claim unless a person accepted it, every gap that blocks is documented and none of them can be closed now unless the session already tried, and mechanical passes or does not apply. Notes and unverified claims may stay open.
  not_yet    something is missing that the agent can do itself. Give exactly one next step, the first that applies:
               1. a gap that defeats the claim with decision none: fix it in this change, or say in the pull request why it is left.
               2. text fixes, all in one step: correct each contradicted claim so it matches the change, and write every undocumented gap that blocks into the pull request's Gaps section. Put the lines to add in the action, ready to paste.
               3. mechanical: name the failing checks or the conflict.
             List everything else that would still block in also_open.
  needs_you  only a person can move it: a product decision, a gap that defeats the claim that the session declined to fix, access the agent lacks, or the agent already tried the next step and showed why it cannot be done. Ask one question. Never use needs_you for a missing approval. If any step remains that the agent can take itself, choose not_yet.

Write the next step so the agent can act without asking anyone: what is missing, the exact action, and what done looks like. Plain words. No blame.

Reply with ONLY one JSON object, no other text:
{
  "status": "ready" | "not_yet" | "needs_you",
  "goal": "<the problem this change says it fixes, one line>",
  "kind": "bug_fix" | "feature" | "tool_change" | "refactor" | "tests_only" | "docs" | "analysis",
  "proof": {"level": "L0" | "L1" | "L2" | "L3" | "L4", "evidence": ["E12"], "why": "<one line>"},
  "enforcement": [{"rule": "<one line>", "enforced_by": "code" | "instruction" | "nothing", "evidence": ["E12 or path:line"], "bypass": "<one line, or empty>"}],
  "other_work": "<one line naming other efforts in the session, out of scope; or empty>",
  "user_check": {"expects": "<one line>", "tested_as": "<one line>", "match": "yes" | "partly" | "no", "evidence": ["E12"], "missing": "<one line, or empty>"},
  "gaps": [{"text": "<one line>", "kind": "proof" | "leftover" | "review" | "fit", "defeats_claim": true | false, "weight": "blocks" | "note", "documented": true | false, "revisit_when": "<one line>", "decision": "none" | "declined" | "accepted", "decision_reason": "<one line>", "decision_evidence": "<E12, or the pull request note>", "accepted_by": "<who, or empty>", "accepted_on": "<YYYY-MM-DD, or empty>", "closable": "now" | "not_now", "how": "<one line, or empty>", "why_not": "<one line, or empty>"}],
  "claims": [{"claim": "<short quote>", "state": "supported" | "unverified" | "contradicted", "evidence": ["E12"], "why": "<one line>"}],
  "mechanical": {"ok": true | false | null, "why": "<one line>"},
  "next_step": null | {"missing": "<one line>", "action": "<what to do>", "done_when": "<what done looks like>"},
  "also_open": ["<one line per other blocker>"],
  "question": null | "<one question for the person>",
  "proved_how": "<one line, or empty when not proven>"
}
"""


def build_prompt(task_text, pr_text, facts, evidence_text, last_text,
                 rules_text="", change_text="", intent_text=""):
    public = {k: v for k, v in facts.items() if not k.startswith("_")}
    rules = ("\n\n=== STATED INTENT ===\n" + intent_text) if intent_text else ""
    rules += ("\n\n=== RULES THE PERSON GAVE ===\n" + rules_text) if rules_text else ""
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


def _kill_judge(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    proc.wait()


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
        _kill_judge(proc)
        return None, "judge timed out after %ds" % timeout
    except BaseException:
        _kill_judge(proc)
        raise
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


# --- verdict and the code-decided status --------------------------------------

REQUIRED_LEVEL = {"bug_fix": 4, "feature": 3, "tool_change": 3}
GAP_KINDS = ("proof", "leftover", "review", "fit")
HOLE_BLOCKER = "hole_needs_person"
CLOSABLE_NOTE = ("A gap you can close now is work, not text. After one attempt, a gap "
                 "that stays open may be written down instead; to show the attempt, "
                 "rerun with --previous <this verdict JSON>.")
BLOCKER_ORDER = ("defeating_gap", "closable_gap", "contradicted_claim", "undocumented_gaps",
                 "mechanical")
TEXT_BLOCKERS = {"contradicted_claim", "undocumented_gaps"}
WEIGHTS = ("blocks", "note")
UNFINISHED_RE = re.compile(
    r"\b(uncommitted|unpushed|not (?:yet )?(?:committed|pushed|finished|done)|conflicts?"
    r"|fail(?:s|ed|ing|ure)?|still running|in progress|pending)\b", re.I)
SEVERE_RE = re.compile(r"\b(critical|blocker|blocking|high|major|medium|important|p0|p1|p2)\b",
                       re.I)
CORRECT_LINE = ("Correct this statement so it matches the change, and list anything "
                "it leaves undone as a gap.")
CLAIM_STATES = ("supported", "unverified", "contradicted")
CODE_GAP_REVISIT = "Before this merges."
NO_INTENT_TEXT = ("No stated intent: the goal, the smallest change, what is out of "
                  "scope, and the target were not written down.")
NO_INTENT_REVISIT = "before the next change to this pull request"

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


def _ids(v):
    return [_norm_id(x) for x in v] if isinstance(v, list) else []


def _dicts(v):
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def _claim_state(c):
    """`state`, or the older `supported: true|false` shape. Anything else reads
    as contradicted, so a claim the judge didn't settle blocks."""
    st = c.get("state")
    if st in CLAIM_STATES:
        return st
    if isinstance(c.get("supported"), bool):
        return "supported" if c["supported"] else "unverified"
    return "contradicted"


DECISIONS = ("none", "declined", "accepted")


def _decision_of(g):
    """A defeating gap's decision fields. Anything but declined or accepted is none."""
    d = g.get("decision") if g.get("decision") in DECISIONS else "none"
    out = {"decision": d,
           "decision_reason": " ".join(_str(g.get("decision_reason")).split()),
           "decision_evidence": " ".join(_str(g.get("decision_evidence")).split())}
    if d == "accepted":
        out["accepted_by"] = " ".join(_str(g.get("accepted_by")).split()) or "(not named)"
        out["accepted_on"] = " ".join(_str(g.get("accepted_on")).split())
    return out


_STATE_RANK = {"supported": 0, "unverified": 1, "contradicted": 2}


def _once(claims):
    """Each claim once: the same words, ignoring case and spacing, are one claim,
    kept in its worst state."""
    by_key = {}
    for c in claims:
        key = " ".join(c["claim"].lower().split())
        if key not in by_key or _STATE_RANK[c["state"]] > _STATE_RANK[by_key[key]["state"]]:
            by_key[key] = c
    return list(by_key.values())


def normalize_verdict(v):
    proof = v.get("proof") if isinstance(v.get("proof"), dict) else {}
    mech = v.get("mechanical") if isinstance(v.get("mechanical"), dict) else {}
    gaps = []
    for g in _dicts(v.get("gaps")):
        text = " ".join(_str(g.get("text")).split())
        if text:
            gaps.append({"text": text, "kind": _str(g.get("kind")).strip().lower() or "gap",
                         "defeats_claim": g.get("defeats_claim"),
                         "documented": g.get("documented") is True,
                         "weight": g.get("weight") if g.get("weight") in WEIGHTS
                         else "blocks",
                         "revisit_when": " ".join(_str(g.get("revisit_when")).split()),
                         "source": "judge",
                         "closable": "now" if g.get("closable") == "now" else "not_now",
                         "how": _line(g.get("how")), "why_not": _line(g.get("why_not"))})
            if g.get("defeats_claim") is True:
                gaps[-1].update(_decision_of(g))
    claims = _once([{"claim": _str(c.get("claim")), "state": _claim_state(c),
                     "evidence": _ids(c.get("evidence")), "why": _str(c.get("why"))}
                    for c in _dicts(v.get("claims"))])
    return {
        "status": v.get("status"),
        "goal": _str(v.get("goal")),
        "kind": _str(v.get("kind")),
        "proof": {"level": _str(proof.get("level")),
                  "evidence": _ids(proof.get("evidence")),
                  "why": _str(proof.get("why"))},
        "gaps": gaps,
        "claims": claims,
        "mechanical": {"ok": mech.get("ok"), "why": _str(mech.get("why"))},
        "next_step": v.get("next_step") if _valid_step(v.get("next_step")) else None,
        "also_open": [x.strip() for x in v.get("also_open") or []
                      if isinstance(x, str) and x.strip()]
        if isinstance(v.get("also_open"), list) else [],
        "question": v.get("question") if isinstance(v.get("question"), str)
        and v.get("question").strip() else None,
        "proved_how": _str(v.get("proved_how")),
        "user_check": _user_check(v.get("user_check")),
        "other_work": _line(v.get("other_work")),
        "enforcement": [_enforcement_item(x) for x in _dicts(v.get("enforcement"))
                        if _line(x.get("rule"))],
    }


def _level(s):
    m = re.fullmatch(r"\s*L?([0-4])\s*", _str(s), re.I)
    return int(m.group(1)) if m else None


USER_MATCHES = ("yes", "partly", "no")
USER_GAP_PREFIX = "A user expects"
USER_GAP_REVISIT = "when that run is done, before this merges"


def _line(v):
    return " ".join(_str(v).split())


def _user_check(u):
    """The judge's user check. An unknown match reads as no; a reply with no
    user check reads as unreported."""
    if not isinstance(u, dict):
        return {"expects": "", "tested_as": "", "match": "unreported", "evidence": [],
                "missing": ""}
    return {"expects": _line(u.get("expects")), "tested_as": _line(u.get("tested_as")),
            "match": u.get("match") if u.get("match") in USER_MATCHES else "no",
            "evidence": _ids(u.get("evidence")), "missing": _line(u.get("missing"))}


def _sentence(s):
    return s.rstrip(".") + "." if s else "(not stated)."


def user_gap_text(uc):
    return "%s: %s Tested as: %s Still to run: %s" % (
        USER_GAP_PREFIX, _sentence(uc["expects"]), _sentence(uc["tested_as"]),
        _sentence(uc["missing"]))


def user_check_line(uc):
    if uc.get("match") == "unreported":
        return "User check: the judge didn't report one."
    line = "User check: a user expects %s Tested as: %s Match: %s." % (
        _sentence(uc.get("expects")), _sentence(uc.get("tested_as")), uc.get("match"))
    if uc.get("match") != "yes":
        line += " Still to run: %s" % _sentence(uc.get("missing"))
    return line


ENFORCED_BY = ("code", "instruction", "nothing")
ENFORCE_PREFIX = "Nothing in code enforces: "
ENFORCE_REVISIT = "before this merges, or when a gate that fails is added"
ABSOLUTE_WORDS = ("always", "never", "every", "each time", "whenever", "every time")
_ABSOLUTE_RE = re.compile(r"\b(%s)\b" % "|".join(re.escape(w) for w in ABSOLUTE_WORDS),
                          re.I)
_STOPWORDS = {"that", "this", "with", "from", "into", "when", "each", "every", "always",
              "never", "must", "should", "will", "have", "there", "their", "then",
              "than", "they", "what", "which", "only", "also", "before", "after"}


def _enforcement_item(x):
    by = x.get("enforced_by") if x.get("enforced_by") in ENFORCED_BY else "nothing"
    return {"rule": _line(x.get("rule")), "enforced_by": by,
            "evidence": [_line(e) for e in x.get("evidence") or [] if _line(e)]
            if isinstance(x.get("evidence"), list) else
            ([_line(x.get("evidence"))] if _line(x.get("evidence")) else []),
            "bypass": _line(x.get("bypass"))}


def _words(text):
    return {w for w in re.findall(r"[a-z][a-z0-9_-]{3,}", (text or "").lower())
            if w not in _STOPWORDS}


def absolute_claim(rule, texts):
    """The first text that says the rule always, never, or every time holds: it
    carries a word from ABSOLUTE_WORDS and shares two or more words of four or more
    letters with the rule."""
    rw = _words(rule)
    return next((t for t in texts if t and _ABSOLUTE_RE.search(t)
                 and len(rw & _words(t)) >= 2), None)


def _rule_gap(rule, own):
    """The judge's gap for this rule: the one that shares the most words with it,
    at least two and at least half of the shorter text's words, not counting the
    gap's opening words. Each gap answers one rule."""
    rw = _words(rule)
    best, pick = 0.0, None
    for n, g in enumerate(own):
        gw = _words(g["text"][len(ENFORCE_PREFIX):])
        shared = len(rw & gw)
        score = shared / min(len(rw), len(gw)) if shared >= 2 else 0.0
        if score > best:
            best, pick = score, n
    return own.pop(pick) if best >= 0.5 else None


def enforcement_gaps(verdict, facts):
    """A gap for each rule that no code enforces, its defeats_claim set from the
    stated intent's goal and the claims. Returns (gaps, overrides)."""
    gaps, overrides = [], []
    texts = [(facts.get("intent") or {}).get("goal") or ""] + [
        c["claim"] for c in verdict["claims"]]
    own = [g for g in verdict["gaps"] if g["text"].startswith(ENFORCE_PREFIX)]
    for item in verdict["enforcement"]:
        if item["enforced_by"] == "code" and not item["evidence"]:
            item["enforced_by"] = "instruction"
            overrides.append({"rule": "enforcement_without_evidence",
                              "detail": "the judge said code enforces \"%s\" but cited "
                                        "nothing; read as instruction" % item["rule"]})
        if item["enforced_by"] == "code":
            continue
        listed = _rule_gap(item["rule"], own)
        claim = absolute_claim(item["rule"], texts)
        if listed is None:
            text = "%s%s It rests on %s. Bypass today: %s" % (
                ENFORCE_PREFIX, _sentence(item["rule"]),
                "an instruction only" if item["enforced_by"] == "instruction"
                else "nothing", _sentence(item["bypass"] or "not found"))
            listed = dict(_code_gap(text), kind="fit", revisit_when=ENFORCE_REVISIT)
            gaps.append(listed)
            overrides.append({"rule": "enforcement_gap", "detail": text})
        defeats = claim is not None
        if listed["defeats_claim"] is not defeats:
            overrides.append({"rule": "enforcement_defeats_claim",
                              "detail": "set defeats_claim to %s for \"%s\"%s" % (
                                  defeats, item["rule"],
                                  ": \"%s\" says it always holds" % claim if claim
                                  else ": no goal or claim says it always holds")})
        listed["defeats_claim"] = defeats
        if defeats:
            listed.setdefault("decision", "none")
            listed.setdefault("decision_reason", "")
            listed.setdefault("decision_evidence", "")
    return gaps, overrides


def enforcement_lines(items):
    return ["Rule: %s Enforced by: %s.%s" % (
        _sentence(x["rule"]), x["enforced_by"],
        " Bypass: %s" % _sentence(x["bypass"]) if x["bypass"] else "") for x in items]


def _in_scope(ref, scope):
    return not re.fullmatch(r"E\d+", ref) or ref in scope


def scope_findings(verdict, scope):
    """Hold the user check and the claims to the pull request's evidence: an
    evidence id outside the PR scope doesn't count. A user check left with no
    evidence reads as no; a supported claim left with none reads as unverified.
    Returns the overrides."""
    overrides = []
    uc = verdict["user_check"]
    kept = [i for i in uc["evidence"] if _in_scope(i, scope)]
    if uc["evidence"] and not kept and uc["match"] in ("yes", "partly"):
        overrides.append({"rule": "user_check_outside_pr",
                          "detail": "the user check rested only on %s, other work in the "
                                    "session; read as no" % ", ".join(uc["evidence"])})
        uc["match"] = "no"
    uc["evidence"] = kept
    for c in verdict["claims"]:
        if c["state"] == "supported" and c["evidence"] and not any(
                _in_scope(i, scope) for i in c["evidence"]):
            overrides.append({"rule": "claim_outside_pr",
                              "detail": "\"%s\" cited only %s, other work in the session; "
                                        "read as unverified" % (c["claim"],
                                                               ", ".join(c["evidence"]))})
            c["state"] = "unverified"
            c["why"] = ("The cited evidence is other work in the session, not this pull "
                        "request's. " + c["why"]).strip()
    return overrides


def _code_gap(text):
    return {"text": text, "kind": "proof", "defeats_claim": False, "weight": "blocks",
            "documented": False, "revisit_when": CODE_GAP_REVISIT, "source": "code"}


def _note_gap(text, kind, revisit):
    """A gap code lists for the record that holds nothing: it rests on the judge's
    own reading (which evidence it cited, whether an Intent block exists), and
    the session has nothing to fix or write. documented is None, so it's neither
    a written gap nor one to write down."""
    return dict(_code_gap(text), kind=kind, weight="note", documented=None, note=True,
                revisit_when=revisit)


def code_gaps(verdict, facts, items_by_id, shown_ids):
    """Proof gaps the code can see on its own. Returns (gaps, overrides)."""
    gaps, overrides = [], []
    kind = verdict["kind"]
    if kind in SKIP_PROOF_KINDS and facts.get("production_changed"):
        files = facts.get("production_files") or []
        names = ", ".join(files[:5]) + (" and %d more" % (len(files) - 5)
                                        if len(files) > 5 else "")
        gaps.append(_code_gap(
            "The change is labeled %s but changes production files (%s), and "
            "nothing shows it working by use." % (kind, names)))
        overrides.append({"rule": "kind_skips_proof_but_production_changed",
                          "detail": "kind is %s, but production files changed (%s): %s"
                          % (kind, facts.get("production_source"), names)})
    more, why = enforcement_gaps(verdict, facts)
    gaps += more
    overrides += why
    more, why = intent_gaps(facts)
    gaps += more
    overrides += why
    if facts.get("_intent_missing"):
        gaps.append(_note_gap(NO_INTENT_TEXT, "fit", NO_INTENT_REVISIT))
        overrides.append({"rule": "no_stated_intent",
                          "detail": "a pull request was given, and no Intent block is "
                                    "in its text or the transcript"})
    need = REQUIRED_LEVEL.get(kind, None if kind in NO_PROOF_KINDS else 3)
    have = _level(verdict["proof"]["level"])
    uc = verdict["user_check"]
    scope = facts.get("_pr_scope")
    if scope is not None:
        overrides += scope_findings(verdict, scope)
    if not uc["expects"]:
        uc["expects"] = _line((facts.get("intent") or {}).get("goal")) or verdict["goal"]
    if need is not None and uc["match"] != "unreported":
        if uc["match"] == "yes" and (have is None or have < need):
            uc["match"] = "partly"
            overrides.append({"rule": "user_check_above_proof",
                              "detail": "the judge said the user check matches, but proof "
                                        "is %s and a %s needs L%d"
                                        % (verdict["proof"]["level"] or "unrated", kind, need)})
        if uc["match"] != "yes" and not any(
                g["kind"] == "proof" and g["text"].startswith(USER_GAP_PREFIX)
                for g in verdict["gaps"]):
            gaps.append(dict(_code_gap(user_gap_text(uc)), revisit_when=USER_GAP_REVISIT))
            overrides.append({"rule": "user_check_gap",
                              "detail": "the user check is %s and the judge listed no "
                                        "proof gap for it" % uc["match"]})
    if need is None or have is None or have < need:
        return gaps, overrides
    level = "L%d" % have
    cited = verdict["proof"]["evidence"]
    seen_runs = {r["id"] for r in facts.get("real_runs_seen") or []}
    valid = [i for i in cited if (i in shown_ids or i in seen_runs)
             and items_by_id[i]["ok"] is True]
    outside = [i for i in valid if scope is not None and i not in scope]
    valid = [i for i in valid if i not in outside]
    bad = [i for i in cited if i not in valid and i not in outside]
    if outside and not valid:
        text = ("Proof is rated %s, but cited %s is other work in the session, not this "
                "pull request's." % (level, ", ".join(outside)))
        gaps.append(_note_gap(text, "proof", CODE_GAP_REVISIT))
        overrides.append({"rule": "proof_outside_pr", "detail": text})
    elif outside:
        overrides.append({"rule": "proof_partly_outside_pr",
                          "detail": "cited %s is other work in the session; the proof "
                                    "rests on %s" % (", ".join(outside), ", ".join(valid))})
    if not cited or bad:
        text = ("Proof is rated %s, but no evidence is cited for it." % level
                if not cited else
                "Proof is rated %s, but cited %s is not in the evidence or did not "
                "succeed." % (level, ", ".join(bad)))
        gaps.append(_code_gap(text))
        overrides.append({"rule": "proof_evidence_invalid", "detail": text})
    last = facts.get("_last_epoch")
    after = set(facts.get("runs_after_last_change") or [])
    if valid and last is not None and not any(i in after for i in valid):
        text = ("The cited proof (%s) ran before the last change at %s, so it does "
                "not cover the final version." % (", ".join(valid),
                                                  facts.get("last_change_ts")))
        gaps.append(_code_gap(text))
        overrides.append({"rule": "proof_older_than_last_change", "detail": text})
    return gaps, overrides


def mechanical_state(facts, mech):
    """Returns (problems, pending, overrides). problems are (missing, action) pairs
    for what blocks: failing or unreadable checks, no checks, or a conflict.
    pending lists checks still running; they make the merge wait, not block."""
    problems, pending, overrides = [], [], []
    if facts.get("pr") and facts.get("checks_green") is not True:
        checks = facts.get("checks")
        if checks is None:
            problems.append(("The PR checks could not be read (%s)." % facts.get("pr_error"),
                             "Make `gh pr view %s` work, then rerun the ready check."
                             % facts["pr"]))
        else:
            failing = ["%s (%s)" % (c["name"], c["state"]) for c in checks["latest"]
                       if c["state"] == "failure"]
            pending = [c["name"] for c in checks["latest"] if c["state"] == "pending"]
            if failing:
                waiting = (" Still running: %s." % ", ".join(
                    "%s (pending)" % n for n in pending)) if pending else ""
                problems.append(("Failing checks: %s.%s" % (", ".join(failing), waiting),
                                 "Fix these failing checks: %s.%s" % (
                                     ", ".join(failing), waiting)))
            elif not checks["latest"]:
                problems.append(("The PR has no checks.", "Get the PR's checks to run."))
    ms = facts.get("merge_state") or {}
    if facts.get("pr") and (ms.get("mergeable") == "CONFLICTING"
                            or ms.get("mergeStateStatus") == "DIRTY"):
        problems.append(("The PR branch has merge conflicts.",
                         "Merge the base branch into the PR branch and resolve the "
                         "conflicts. Don't rebase."))
    if mech.get("ok") is False:
        if problems:
            problems.append(("Mechanical: %s" % (mech.get("why") or "the judge marked it failed."),
                             "Fix what the judge named, then rerun the ready check."))
        else:
            overrides.append({"rule": "mechanical_overruled",
                              "detail": "the judge marked mechanical failed (%s), but the "
                                        "facts show no failing or unreadable check and no "
                                        "conflict%s" % (
                                            mech.get("why") or "no reason given",
                                            "; checks are still running" if pending else "")})
    return problems, ([] if problems else pending), overrides


def _plural(n, one, many):
    return one if n == 1 else many


def text_step(contradicted, undocumented, gaps_block):
    """One step for every text fix: contradicted claims, then unwritten gaps. The
    action's first line is a summary; the details follow a blank line."""
    missing, details, phrases, done = [], [], [], []
    if contradicted:
        missing.append("%d claim%s contradicted by the evidence" % (
            len(contradicted), _plural(len(contradicted), " is", "s are")))
        details.append("Claims to correct:\n" + "\n".join(
            "- \"%s\" (%s) %s" % (c["claim"], c["why"] or "the evidence shows otherwise",
                                  CORRECT_LINE)
            for c in contradicted))
        phrases.append("correct each contradicted claim below so it matches the change "
                       "and list what it leaves undone as a gap")
        done.append("every contradicted claim is corrected to match the change")
    if undocumented:
        missing.append("%d gap%s not written down where the reviewer will see %s" % (
            len(undocumented), _plural(len(undocumented), " is", "s are"),
            _plural(len(undocumented), "it", "them")))
        details.append(gaps_block)
        phrases.append("add the Gaps block below to the pull request's Gaps section, or "
                       "to your last message when there is no pull request")
        done.append("the pull request text (or your last message) carries every gap "
                    "id in the block")
    if len(phrases) > 1:
        summary = "Fix the text in one pass: " + "; then ".join(phrases) + "."
    elif contradicted:
        summary = ("Correct each claim below so it matches the change, and list "
                   "anything it leaves undone as a gap:")
    else:
        summary = ("Add this block to the pull request's Gaps section, or to your "
                   "last message when there is no pull request:")
    return {"missing": "; ".join(missing).capitalize() + ".",
            "action": summary + "\n\n" + "\n\n".join(details),
            "done_when": " and ".join(done).capitalize() + "."}


def _same_gap(a, b):
    """The same gap across runs: the same id, or the same kind with two or more
    shared words of four or more letters, at least half of the shorter gap's."""
    if a.get("id") and a.get("id") == b.get("id"):
        return True
    wa, wb = _words(a.get("text")), _words(b.get("text"))
    shared = len(wa & wb)
    return (a.get("kind") == b.get("kind") and shared >= 2
            and shared * 2 >= min(len(wa), len(wb)))


REVIEW_ROUNDS_MAX = 2


def review_rounds(attempted):
    """How many send-backs already carried review work. Gaps with no round count
    as one send-back."""
    return len({a.get("round") for a in attempted if a.get("kind") == "review"})


def weigh(gaps):
    """Settle each gap's weight. A note holds nothing. Code keeps a gap at blocks
    when it defeats the claim, is a proof gap, says nothing in code enforces a
    rule, is a review gap that quotes a medium-or-higher severity word, or is a
    leftover or fit gap that names unfinished work (uncommitted, unpushed,
    failing, pending, a conflict).
    Returns the overrides."""
    overrides = []
    for g in gaps:
        if g.get("weight") != "note":
            g["weight"] = "blocks"
            continue
        why = ("it defeats the change's claim" if g["defeats_claim"] is True
               else "proof is never a note" if g["kind"] == "proof" and not g.get("note")
               else "a rule nothing in code enforces is never a note"
               if g["text"].startswith(ENFORCE_PREFIX)
               else "the review finding is rated %s" % SEVERE_RE.search(g["text"]).group(0)
               if g["kind"] == "review" and SEVERE_RE.search(g["text"])
               else "it names unfinished work (%s)" % UNFINISHED_RE.search(g["text"]).group(0)
               if g["kind"] in ("leftover", "fit") and UNFINISHED_RE.search(g["text"]) else "")
        if why:
            g["weight"] = "blocks"
            overrides.append({"rule": "note_kept_blocking",
                              "detail": "the judge weighed \"%s\" as a note, but %s"
                                        % (g["text"], why)})
        else:
            g["note"] = True
    return overrides


def closable_now(gaps, attempted):
    """Gaps the session can close now and hasn't been sent back for yet. A note is
    never work, and a defeating gap blocks as defeating_gap instead. After
    REVIEW_ROUNDS_MAX send-backs that carried review work, a review gap is no
    longer work."""
    spent = review_rounds(attempted) >= REVIEW_ROUNDS_MAX
    return [g for g in gaps if g.get("closable") == "now" and g["defeats_claim"] is not True
            and g["weight"] == "blocks"
            and not (spent and g["kind"] == "review")
            and not any(_same_gap(g, a) for a in attempted)]


def blocker_steps(gaps, claims, problems, gaps_block, work=()):
    """[(blocker names, step)] in blocker order. The text fixes share one step,
    placed where the first of them falls. work is the closable gaps, which come
    before any text fix and are left out of it. Notes and unverified claims hold
    nothing."""
    steps = []
    defeating = [g for g in gaps if g["defeats_claim"] is True
                 and g.get("decision", "none") == "none"]
    if defeating:
        more = " (and %d more)" % (len(defeating) - 1) if len(defeating) > 1 else ""
        steps.append((("defeating_gap",), {
            "missing": "A gap defeats the change's claim: %s%s" % (defeating[0]["text"], more),
            "action": "Fix it in this change, or say in the pull request why you're "
                      "leaving it (a trade-off, or a ticket that tracks it) so a person "
                      "can decide.",
            "done_when": "No listed gap lets the problem this change fixes still happen, "
                         "or the pull request says why each one is left."}))
    if work:
        steps.append((("closable_gap",), {
            "missing": "%d gap%s the session can close now %s still open." % (
                len(work), _plural(len(work), "", "s"), _plural(len(work), "is", "are")),
            "action": "Do this work before you write any gap down:\n\n" + "\n".join(
                "- %s: %s" % (g["text"], g.get("how") or "close it") for g in work),
            "done_when": "Each of these gaps is closed by the work, or the attempt shows "
                         "why it can't be."}))
    contradicted = [c for c in claims if c["state"] == "contradicted"]
    undocumented = [g for g in gaps if g["documented"] is False and g["weight"] == "blocks"
                    and not any(g is w for w in work)]
    names = tuple(n for n, xs in (("contradicted_claim", contradicted),
                                  ("undocumented_gaps", undocumented)) if xs)
    if names:
        steps.append((names, text_step(contradicted, undocumented, gaps_block)))
    if problems:
        steps.append((("mechanical",), {
            "missing": " ".join(p[0] for p in problems),
            "action": " ".join(p[1] for p in problems),
            "done_when": "Every check passes and the PR has no conflicts."}))
    return steps


_TICKET_RE = re.compile(r"#\d+|\b[A-Z][A-Z0-9]+-\d+\b|https?://\S+/(?:issues|browse|tickets?)/\S+")
_TRIGGER_RE = re.compile(r"\b(when|after|once|before|until|if|by|on)\b|\b\d{4}-\d{2}-\d{2}\b",
                         re.I)


def hole_off_record(g, claims, doc_text):
    """Why a declined hole still needs a person, or "" when it's on record: written
    in the pull request text, with a ticket that the text names (#12, ABC-123, or an
    issues link) or a revisit trigger (a date, or when, after, once, before, until,
    if, by, on), and no contradicted claim that shares two or more words with it."""
    if g["documented"] is not True:
        return "it isn't written in the pull request text"
    revisit = g.get("revisit_when") or ""
    tickets = [m.group(0) for m in _TICKET_RE.finditer(revisit)]
    if tickets and not any(t in (doc_text or "") for t in tickets):
        return "its ticket %s isn't in the pull request text" % ", ".join(tickets)
    if not tickets and not _TRIGGER_RE.search(revisit):
        return "it has no ticket or revisit trigger"
    claim = next((c for c in claims if c["state"] == "contradicted"
                  and len(_words(c["claim"]) & _words(g["text"])) >= 2), None)
    if claim is not None:
        return "the claim \"%s\" still contradicts it" % claim["claim"]
    return ""


def hole_question(holes):
    """The question for the person about holes the session chose to leave."""
    parts = []
    for g in holes:
        why = g.get("decision_reason") or "no reason given"
        where = " (%s)" % g["decision_evidence"] if g.get("decision_evidence") else ""
        parts.append("%s is left open in the fix: %s. The session left it because: %s%s."
                     % (g["id"], g["text"].rstrip("."), why.rstrip("."), where))
    return (" ".join(parts) + " Do you accept %s and track it, or should it be fixed "
            "in this pull request?" % ("this" if len(holes) == 1 else "these"))


def decide(verdict, facts, items_by_id, shown_ids, scope, doc_text, attempted=()):
    """Code decides the status from the judge's findings. Returns the result
    fields: status, blockers, gaps, gaps_block, next_step, also_open, overrides."""
    extra, overrides = code_gaps(verdict, facts, items_by_id, shown_ids)
    gaps = verdict["gaps"] + extra
    for g in gaps:
        g["id"] = gapslib.gap_id(scope, g["text"])
        if g["documented"] is not True and g["id"] in (doc_text or ""):
            g["documented"] = True
            overrides.append({"rule": "gap_documented_by_id",
                              "detail": "%s appears in the pull request text or the "
                                        "last message" % g["id"]})
    overrides += weigh(gaps)
    block = gapslib.render_block([g for g in gaps if not g.get("note")])
    problems, pending, mech_overrides = mechanical_state(facts, verdict["mechanical"])
    overrides += mech_overrides
    work = closable_now(gaps, attempted)
    if review_rounds(attempted) >= REVIEW_ROUNDS_MAX:
        held = [g["id"] for g in gaps if g.get("closable") == "now" and g["kind"] == "review"
                and g["defeats_claim"] is not True and g["weight"] == "blocks"
                and not any(_same_gap(g, a) for a in attempted)]
        if held:
            overrides.append({"rule": "review_rounds_spent",
                              "detail": "the session was sent back for review work %d "
                                        "times; %s only has to be written down"
                                        % (REVIEW_ROUNDS_MAX, ", ".join(held))})
    steps = blocker_steps(gaps, verdict["claims"], problems, block, work)
    blockers = [n for names, _ in steps for n in names]
    text_only = bool(blockers) and set(blockers) <= TEXT_BLOCKERS
    holes = []
    for g in gaps:
        if g["defeats_claim"] is True and g.get("decision") == "declined":
            why = hole_off_record(g, verdict["claims"], doc_text)
            if why:
                holes.append(g)
                overrides.append({"rule": "hole_off_record",
                                  "detail": "%s needs a person: %s" % (g["id"], why)})
            else:
                overrides.append({"rule": "hole_on_record",
                                  "detail": "%s is declined and on record with a ticket "
                                            "or revisit trigger; it merges as a written "
                                            "gap" % g["id"]})
    question = hole_question(holes) if holes else verdict["question"]
    step_by_code = False
    model = verdict["status"]
    next_step, also_open = verdict["next_step"], list(verdict["also_open"])
    if holes and not steps:
        status, blockers = "needs_you", [HOLE_BLOCKER]
        next_step, also_open = None, []
        overrides.append({"rule": "hole_needs_person",
                          "detail": "the session chose not to fix %s, and nothing the "
                                    "agent can do is left" % ", ".join(g["id"] for g in holes)})
    elif model == "needs_you" and verdict["question"] and not text_only:
        status = "needs_you"
    elif steps:
        status = "not_yet"
        if model == "ready":
            overrides.append({"rule": "ready_with_blockers",
                              "detail": "the judge said ready, but code found: %s"
                              % ", ".join(blockers)})
        if model == "needs_you" and verdict["question"]:
            overrides.append({"rule": "question_after_text_step",
                              "detail": "the judge asked the person a question, but a text "
                                        "fix the agent can make comes first; the question is kept"})
        elif model == "needs_you":
            overrides.append({"rule": "needs_you_without_question",
                              "detail": "the judge chose needs_you but asked no question"})
        if model == "ready" or next_step is None:
            next_step, step_by_code = steps[0][1], True
            also_open = [s["missing"] for _, s in steps[1:]] + also_open
        elif blockers[0] == "closable_gap":
            next_step, step_by_code = steps[0][1], True
            also_open = [s["missing"] for _, s in steps[1:]] + also_open
            overrides.append({"rule": "closable_first",
                              "detail": "gaps the session can close now come first, so "
                                        "the judge's step was replaced by the work"})
        elif text_only:
            next_step, step_by_code = steps[0][1], True
            overrides.append({"rule": "text_only_step",
                              "detail": "every blocker is a text fix, so the judge's "
                                        "step was replaced by the one combined text step"})
    elif model == "ready":
        status = "ready"
    else:
        status = "not_yet"
        blockers = ["judge"]
        overrides.append({"rule": "needs_you_without_question" if model == "needs_you"
                          else "judge_not_yet_without_blocker",
                          "detail": "the judge held the work back, but code found no "
                                    "blocker; the judge's own step stands"})
        if next_step is None:
            next_step = dict(GENERIC_STEP)
    if holes and HOLE_BLOCKER not in blockers:
        blockers = blockers + [HOLE_BLOCKER]
        if status == "not_yet":
            overrides.append({"rule": "hole_question_after_agent_steps",
                              "detail": "the session chose not to fix %s; the question "
                                        "waits behind the steps the agent can take"
                                        % ", ".join(g["id"] for g in holes)})
    notes = ["%s (%s) %s" % (g["id"], g["kind"], g["text"]) for g in gaps if g.get("note")]
    notes += ["Claim not shown by this record: \"%s\" (%s)" % (
        c["claim"], c["why"] or "no evidence in this record")
        for c in verdict["claims"] if c["state"] == "unverified"]
    return {"status": status, "blockers": blockers, "text_only": text_only,
            "question": question, "notes": notes,
            "closable_gaps": [{"id": g["id"], "kind": g["kind"], "text": g["text"],
                               "how": g.get("how", "")} for g in work],
            "waiting_on_checks": bool(pending), "pending_checks": pending,
            "gaps": gaps, "gaps_block": block, "next_step": next_step,
            "next_step_by_code": step_by_code, "also_open": also_open,
            "overrides": overrides}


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
    cited = result["proof"].get("evidence") or []
    rec = {
        "status": result["status"],
        "goal": result["goal"],
        "kind": result["kind"],
        "proved_how": result["proved_how"],
        "user_check": result["user_check"],
        "enforcement": result["enforcement"],
        "intent": {k: (result.get("facts") or {}).get(k) for k in (
            "intent_timing", "intent_timing_evidence", "intent_confirmation",
            "intent_mismatch")},
        "proof": result["proof"],
        "claims": result["claims"],
        "gaps": result["gaps"],
        "gaps_block": result["gaps_block"],
        "evidence": [{"id": i, "command": items_by_id[i]["command"],
                      "timestamp": items_by_id[i]["ts"]}
                     for i in cited if i in items_by_id],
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

def _intent_out(result):
    line = intent_line(result.get("facts") or {})
    if result.get("other_work"):
        line = ((line + "\n") if line else "") + "Out of scope: %s" % _sentence(
            result["other_work"])
    return enforcement_lines(result.get("enforcement") or []) + ([line] if line else [])


def signal_text(result):
    st = result["status"]
    if st == "ready":
        lines = ["Merge-ready.", "Proved: %s" % (result["proved_how"] or "(not stated)")]
        if result.get("waiting_on_checks"):
            lines.append("Waiting on checks: %s" % ", ".join(result["pending_checks"]))
        lines += ["Gap (written down): %s (%s) %s" % (g["id"], g["kind"], g["text"])
                  for g in result["gaps"] if not g.get("note")]
        lines += ["Note: %s" % n for n in result.get("notes") or []]
        return "\n".join(lines + [user_check_line(result["user_check"])]
                         + _intent_out(result))
    if st == "not_yet":
        s = result["next_step"] or GENERIC_STEP
        text_fix = (result.get("next_step_by_code")
                    and (result.get("blockers") or [None])[0] in TEXT_BLOCKERS)
        action, _, details = s["action"].partition("\n\n") if text_fix \
            else (s["action"], "", "")
        lines = ["Not merge-ready yet.", "Missing: %s" % s["missing"],
                 "Do: %s" % action, "Done when: %s" % s["done_when"]]
        if result["user_check"].get("match") not in ("yes", "unreported"):
            lines.append(user_check_line(result["user_check"]))
        if details:
            lines += ["", details]
        if result.get("also_open"):
            lines.append("Also open:")
            lines += ["- %s" % x for x in result["also_open"]]
        if result.get("notes"):
            lines.append("Notes (these don't hold the merge):")
            lines += ["- %s" % n for n in result["notes"]]
        lines += _intent_out(result)
        if "closable_gap" in (result.get("blockers") or []):
            lines.append(CLOSABLE_NOTE)
        if HOLE_BLOCKER in (result.get("blockers") or []):
            lines.append("Then a person decides (%s): %s" % (HOLE_BLOCKER,
                                                            result["question"]))
        return "\n".join(lines)
    if st == "needs_you":
        lines = ["Needs a person."]
        if HOLE_BLOCKER in (result.get("blockers") or []):
            lines.append("Blocker: %s" % HOLE_BLOCKER)
        return "\n".join(lines + ["Question: %s" % (
            result["question"] or "(the judge gave no question; read the result JSON)"),
            user_check_line(result["user_check"])] + _intent_out(result))
    return "\n".join(["Ready check failed.", "Error: %s" % result.get("error")])


def empty_result(judge_cmd):
    return {"status": "error", "blockers": [], "text_only": False,
            "waiting_on_checks": False, "pending_checks": [],
            "next_step_by_code": False, "goal": "", "kind": "",
            "proof": {"level": "", "evidence": [], "why": ""}, "gaps": [],
            "user_check": _user_check(None), "enforcement": [], "other_work": "",
            "closable_gaps": [],
            "claims": [], "mechanical": {"ok": None, "why": ""},
            "next_step": None, "also_open": [], "question": None, "notes": [],
            "proved_how": "", "gaps_block": gapslib.render_block([]),
            "facts": {}, "overrides": [], "judge_cmd_used": judge_cmd,
            "judge_seconds": None, "evidence_stats": {}, "rules_files": []}


def parse_args(argv):
    ap = argparse.ArgumentParser(
        prog="pg-ready",
        description="Ask a judge whether a session's work is merge-ready.")
    ap.add_argument("--transcript")
    ap.add_argument("--intent-template", action="store_true",
                    help="print an empty Intent block and exit")
    ap.add_argument("--log", action="store_true",
                    help="print the judge's log, oldest first: every verdict and what "
                         "the hooks did with it; --session picks one session; runs no judge")
    ap.add_argument("--session", help="with --log, the session id or its first characters")
    ap.add_argument("--status", action="store_true",
                    help="print the Stop hook's latest record for each session, newest "
                         "first; runs no judge")
    ap.add_argument("--pr")
    ap.add_argument("--repo-dir")
    ap.add_argument("--artifacts", nargs="+", action="extend", default=[])
    ap.add_argument("--rules", action="append", default=[])
    ap.add_argument("--as-of", dest="as_of")
    ap.add_argument("--out")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--gaps-block", action="store_true",
                    help="print only the Gaps block")
    ap.add_argument("--judge-cmd")
    ap.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS)
    ap.add_argument("--previous",
                    help="an earlier verdict JSON or hook record: its closable gaps "
                         "count as already attempted")
    ap.add_argument("--helpers-dir",
                    help="folder of helper records (default: <transcript>/subagents)")
    args = ap.parse_args(argv)
    if args.intent_template or args.status or args.log:
        return args
    if not args.transcript:
        ap.error("the following arguments are required: --transcript")
    if args.as_of is not None:
        if not args.pr:
            ap.error("--as-of needs --pr")
        if to_epoch(args.as_of) is None:
            ap.error("--as-of is not an ISO 8601 time: %s" % args.as_of)
    return args


def load_previous(path):
    """The gaps a session was already sent back for: a hook record's
    sent_back_gaps, or an earlier verdict's closable_gaps."""
    if not path:
        return []
    try:
        with open(path, encoding="utf-8") as f:
            prev = json.load(f)
    except (OSError, ValueError) as e:
        raise InputError("cannot read --previous %s: %s" % (path, e))
    rows = prev.get("sent_back_gaps") if "sent_back_gaps" in prev else prev.get(
        "closable_gaps")
    return [r for r in rows or [] if isinstance(r, dict)]


def evaluate(args):
    """Run the whole check. Returns (result, items_by_id, pr)."""
    dd = pg.data_dir()
    judge_cmd = resolve_judge_cmd(args.judge_cmd, load_config(dd))
    result = empty_result(judge_cmd)
    result["rules_files"] = [os.path.abspath(r) for r in args.rules]
    try:
        parsed = parse_transcript(args.transcript)
        attempted = load_previous(args.previous)
        helper_stats = read_helpers(parsed, args.helpers_dir or helpers_dir(
            args.transcript), args.as_of)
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
            m = _PR_URL_RE.match(args.pr)
            if m and pr.get("headRefOid"):
                pr["_check_texts"], pr["_check_text_error"] = check_texts(
                    *m.groups()[:3], pr["headRefOid"])
        if pr is not None:
            pr["_inline"], pr["_inline_error"] = fetch_review_comments(
                args.pr, args.as_of)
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
    specifics = pr_specifics([(pr or {}).get("title"), (pr or {}).get("body"),
                              parsed["assistant"][-1]["text"]
                              if parsed["assistant"] else ""])
    scope, roots = pr_scope(parsed, pr, args.pr) if args.pr and pr else (None, [])
    for it in parsed["items"]:
        it["in_pr"] = scope is not None and it["id"] in scope
    kept, rendered, dropped = select_items(parsed["items"], fixed,
                                           args.max_chars,
                                           pr_terms(args.pr, pr) if args.pr else (),
                                           specifics)
    kept_ids = {it["id"] for it in kept}
    parts = []
    if dropped:
        parts.append("[THE RECORD IS CUT: %d of %d evidence items are left out to fit "
                     "the %d-char budget: %s. Kept first: items that carry the pull "
                     "request's or the last message's own numbers, commit ids, file "
                     "paths, test names, or quoted text; then reads of a run's output; "
                     "then run-like calls; then items that mention the PR; then the "
                     "newest others.]"
                     % (dropped, len(parsed["items"]), args.max_chars,
                        id_ranges([it["id"] for it in parsed["items"]
                                   if it["id"] not in kept_ids])))
    if helper_stats["items_added"]:
        parts.append(render_helper_stats(helper_stats))
    if scope is not None:
        parts.append("[PR SCOPE: %d of %d evidence items concern this pull request (its "
                     "files, branch, repository, or checkout) and are marked IN PR: %s. "
                     "The other items are other work in the session.]"
                     % (len(scope), len(parsed["items"]),
                        id_ranges(sorted(scope, key=lambda i: int(i[1:])))))
    parts += [rendered[it["id"]] for it in kept] or ["(no Bash or agent calls recorded)"]
    parts.append(edits_text)
    if arts_text:
        parts.append(arts_text)
    evidence_text = "\n".join(parts)

    not_opened = (as_of_info or {}).get("as_of_status") == "not_opened"
    facts = compute_facts(parsed, None if not_opened else args.pr, pr, pr_err)
    facts["_pr_scope"] = scope
    facts["pr_scope"] = None if scope is None else {
        "items": id_ranges(sorted(scope, key=lambda i: int(i[1:]))),
        "count": len(scope), "checkouts": roots}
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
        "helpers": helper_stats,
        "evidence_chars": len(task_text) + len(last_text) + len(evidence_text),
        "max_chars": args.max_chars,
        "change": change_stats,
    }
    events = intent_events(args.transcript)
    for ref, path in parsed.get("helper_records") or []:
        events += intent_events(path, ref + "/", helper=True)
    events.sort(key=lambda e: e["epoch"] if e["epoch"] is not None else float("inf"))
    cut = to_epoch(args.as_of) if args.as_of else None
    intent, intent_source = find_intent(
        parsed, pr if args.pr else None,
        [e for e in events if cut is None or (e["epoch"] is not None and e["epoch"] <= cut)],
        [str(f.get("path") or "") for f in ((pr or {}).get("files") or []) if args.pr
         and isinstance(f, dict)])
    facts["intent_other_target"] = None
    if (intent is not None and args.pr and intent_source != "pr"
            and not intent_targets(intent, args.pr)):
        facts["intent_other_target"] = intent.get("target")
        intent, intent_source = None, None
    facts["intent_stated"] = intent is not None
    facts["intent_source"] = intent_source
    facts.update(check_intent(parsed, events, intent, intent_source,
                              pr if args.pr else None, args.pr, args.as_of))
    if intent is not None:
        intent = dict(intent, confirmed=facts["intent_confirmation"]["verified"])
    facts["intent_confirmed"] = (intent or {}).get("confirmed") or None
    facts["intent"] = intent or intentlib.empty()
    facts["_intent_missing"] = bool(args.pr) and intent is None
    result["facts"] = {k: v for k, v in facts.items() if not k.startswith("_")}

    prompt = build_prompt(task_text, render_pr(args.pr, pr, pr_err, args.as_of),
                          facts,
                          evidence_text, last_text, rules_text,
                          change_text,
                          intentlib.render_lines(intent) + "\n" + intent_line(facts)
                          if intent else "")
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
    scope = args.pr or os.path.abspath(args.transcript)
    if args.pr:
        doc_text = (pr or {}).get("body") or ""
    else:
        doc_text = parsed["assistant"][-1]["text"] if parsed["assistant"] else ""
    result.update(verdict)
    result.update(decide(verdict, facts, items_by_id, kept_ids, scope, doc_text,
                         attempted))
    return result, items_by_id, pr


def run(args):
    """Judge once and write the receipt on ready. pg-ready and the Stop hook's
    ready step both go through here. Returns the result."""
    result, items_by_id, pr = evaluate(args)
    if result["status"] == "ready" and not result["waiting_on_checks"]:
        try:
            result["receipt"] = write_receipt(result, items_by_id, args, pr)
        except OSError as e:
            result["status"] = "error"
            result["error"] = "could not write the ready receipt: %s" % e
    return result


def main(argv=None):
    args = parse_args(argv)
    if args.intent_template:
        print(intentlib.TEMPLATE)
        return 0
    if args.log:
        import ready_hook
        rows = [r for r in ready_hook.read_log(pg.data_dir())
                if str(r.get("session_id")).startswith(args.session or "")]
        if args.json:
            print(json.dumps(rows, indent=2))
        else:
            print("\n".join(ready_hook.log_line(r) for r in rows) or "No log lines yet.")
        return 0
    if args.status:
        import ready_hook
        recs = ready_hook.records(pg.data_dir())
        if args.json:
            print(json.dumps(recs, indent=2))
        else:
            print("\n".join(ready_hook.status_line(r) for r in recs)
                  or "No ready records yet.")
        return 0
    result = run(args)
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
    elif args.gaps_block:
        if result["status"] == "error":
            print(signal_text(result), file=sys.stderr)
        else:
            print(result["gaps_block"])
    else:
        print(signal_text(result))
    return EXIT[result["status"]]


if __name__ == "__main__":
    sys.exit(main())
