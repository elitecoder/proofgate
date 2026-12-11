"""proofgate ready step: runs pg-ready from the Stop hook.

stop_gate.py calls step() after its claims check when config.json sets
ready_gate to watch or on, and only for a session whose work is headed for a
pull request (pg_common.pr_bound). The step finds the session's pull request,
skips when nothing that can change the verdict changed (see fingerprint), runs
pg-ready's own code path (ready_check.run), and writes one record per session.

watch starts the judge in the background and returns at once: the record reads
running until the background run writes the result. One run per session: a
stop with a newer state while a run is going queues one more round behind it.
on judges in the hook, since its answer decides whether the session goes on,
and sends the session back for work the agent can do, unless the last turn is
a conversation (see conversational). The step is advisory: any error lets the
session stop, and the record carries the error.

opened_step() is the early judge, run from a PostToolUse hook on Bash. When the
session or a helper opens a pull request (`gh pr create`) or pushes (`git push`)
while it has one open, the judge starts in the background at once. In on, the
main session gets the judge's steps after its next Bash call once they're in, if
the pull request's head and text are still the ones judged; otherwise the Stop
step hands them over. A Stop that finds an early run still going waits for it.

Every verdict and everything the hooks do with one goes in the session's log,
ready/log/<session id>.jsonl in the data directory (see log_event): what the
judge found, what the session was told, how the gaps changed since the last
verdict, what the person typed since, and how the pull request ended.

merge_step() is the merge gate, run from a PreToolUse hook on Bash. When the
session runs `gh pr merge` on an open pull request whose repository has
merge_gate on (ready_repos in config.json), it judges that pull request before
the merge and denies the call unless the verdict is ready with no check still
running. It shares the session's record and send-back count with the Stop step.
Any error lets the merge go on.
"""
import fcntl
import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ready_check as rc  # noqa: E402
import pg_common as pg  # noqa: E402

SCHEMA_VERSION = 1
MODES = ("off", "watch", "on")
SESSION_CAP = 6
WAIT_BOUND_S = 600
RECENT_PUSH_S = 600
GH_TIMEOUT_S = 30
GIT_TIMEOUT_S = 20
BACKGROUND_TIMEOUT_S = 480
EARLY_WAIT_S = 120
LOG_SCHEMA = 1
LOG_PROMPTS = 5
LOG_PROMPT_CHARS = 400
AGENT_WORK = {"defeating_gap", "closable_gap", "contradicted_claim", "undocumented_gaps",
              "mechanical", "judge"}
STATUS_WORDS = {"ready": "Ready", "not_yet": "Not ready", "needs_you": "Needs you",
                "error": "Error", "running": "Judging", "merged": "Merged",
                "closed": "Closed"}
_PR_URL_RE = re.compile(r"https?://[^\s/]+/[^\s/]+/[^\s/]+/pull/\d+")
_QUESTION_START = ("what", "why", "how", "is", "are", "can", "could", "does", "do",
                   "did", "should", "would", "will", "where", "when", "which", "who")


def mode(cfg):
    m = cfg.get("ready_gate")
    return m if m in MODES else "off"


def record_path(dd, sid):
    return os.path.join(dd, "ready", "sessions", pg.sanitize_id(sid) + ".json")


def pointer_path(dd, url):
    return os.path.join(dd, "ready", "prs", rc.receipt_key(url, "") + ".json")


def _gh(args, cwd=None):
    """(stdout, error) of a gh read command. A failing command is (None, None)."""
    try:
        p = subprocess.run(["gh"] + args, capture_output=True, text=True,
                           timeout=GH_TIMEOUT_S, cwd=cwd or None)
    except FileNotFoundError:
        return None, "gh is not installed"
    except (OSError, subprocess.SubprocessError) as e:
        return None, "gh could not run: %s" % e
    if p.returncode != 0:
        return None, None
    return p.stdout, None


def _git(args, cwd):
    try:
        p = subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True,
                           timeout=GIT_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 else None


def _calls(cmd, head, *subs):
    """The argument tokens of each real `head sub ...` call in a shell command.
    Text that only mentions the command (a quoted string, a heredoc body, a
    search pattern, a comment) isn't a call."""
    out = []
    for seg in pg.segments(cmd or ""):
        try:
            toks = shlex.split(seg)
        except ValueError:
            toks = seg.split()
        j, wrapped = 0, False
        while j < len(toks) and (pg._ASSIGN_RE.match(toks[j])
                                 or os.path.basename(toks[j]) in pg.WRAPPERS
                                 or (wrapped and toks[j].startswith("-"))):
            wrapped = wrapped or os.path.basename(toks[j]) in pg.WRAPPERS
            j += 1
        if (j < len(toks) and os.path.basename(toks[j]) == head
                and (not subs or pg._sub_tokens(head, toks[j + 1:], len(subs)) == list(subs))):
            out.append(toks[j + 1:])
    return out


def _opened_pr(it):
    return it["kind"] == "bash" and bool(_calls(it["command"], "gh", "pr", "create"))


def _pushed_branches(items):
    """The branches a set of Bash calls pushed: `git push ... <branch>` (the
    destination of `src:dst`) and `gh pr create --head <branch>`."""
    out = set()
    for it in items:
        if it["kind"] != "bash":
            continue
        for rest in _calls(it["command"], "git", "push"):
            toks = [t for t in rest[rest.index("push") + 1:] if not t.startswith("-")]
            if len(toks) >= 2:
                out.add(toks[-1].strip("'\"").split(":")[-1].replace("refs/heads/", ""))
        for rest in _calls(it["command"], "gh", "pr", "create"):
            for i, t in enumerate(rest):
                if t == "--head" and i + 1 < len(rest):
                    out.add(rest[i + 1].strip("'\""))
                elif t.startswith("--head="):
                    out.add(t[len("--head="):].strip("'\""))
    out.discard("")
    return out


def _owns(branch, opened, pushed, parsed):
    """The session's own record shows work on the checkout's branch PR: it opened
    it, pushed its head branch, or edited one of its files."""
    if branch["url"] in opened or (branch.get("headRefName") or None) in pushed:
        return True
    files = [str(f.get("path")) for f in branch.get("files") or []
             if isinstance(f, dict) and f.get("path")]
    return bool(rc.pr_checkouts([e["path"] for e in parsed["edits"]], files))


def _helper_items(transcript):
    """The Bash calls in this session's helper records that open or push a PR."""
    items = []
    folder = rc.helpers_dir(transcript)
    for path in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        full = os.path.join(folder, path)
        if not path.endswith(".jsonl"):
            continue
        try:
            with open(full, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        if "gh pr create" in text or "git push" in text:
            items += rc.parse_transcript(full, helper=True)["items"]
    return items


def _pr_info(url):
    out, err = _gh(["pr", "view", url, "--json", "url,state,headRefName"])
    if err or not out:
        return None, err
    try:
        info = json.loads(out)
    except ValueError:
        return None, None
    return (info if isinstance(info, dict) else None), None


def find_pr(transcript, cwd, parsed):
    """(url, from_branch, ended, error). Only an open PR is judged, and only one
    the session's own record shows work on.

    The open PR of the checkout's current branch comes first, when the session or
    a helper opened it, pushed its head branch, or edited one of its files; a
    checkout that another session left on its own branch doesn't count. Otherwise
    the candidates are the PRs that a `gh pr create` call printed, in the main
    session or in a helper's record, and the PR URLs in the main session's last
    messages or tool output whose head branch the session or its helpers pushed.
    A command that only mentions `gh pr create` or `git push` isn't a call. Of the open
    ones, the latest to appear wins. Two or more open ones that appeared at that
    same latest time, or a latest one with no time, is ambiguous: no PR. When no
    candidate is open but some merged or closed, ended is the latest of them."""
    out, err = _gh(["pr", "view", "--json", "url,state,headRefName,files"], cwd)
    if err:
        return None, False, None, err
    branch = {}
    if out:
        try:
            branch = json.loads(out)
        except ValueError:
            branch = {}
        branch = branch if isinstance(branch, dict) else {}
    helper = _helper_items(transcript)
    seen = {}
    for it in parsed["items"] + helper:
        if _opened_pr(it):
            for u in _PR_URL_RE.findall(it["output"]):
                seen[u] = max(seen.get(u, 0), it.get("epoch") or 0)
    pushed = _pushed_branches(parsed["items"] + helper)
    if (branch.get("state") in (None, "OPEN") and branch.get("url")
            and _owns(branch, seen, pushed, parsed)):
        return branch["url"], True, None, None
    named = {}
    texts = [(a["text"], rc.to_epoch(a["ts"])) for a in parsed["assistant"][-3:]]
    texts += [(it["output"], it.get("epoch")) for it in parsed["items"] if it["kind"] == "bash"]
    for text, at in texts:
        for u in _PR_URL_RE.findall(text or ""):
            if u not in seen:
                named[u] = max(named.get(u, 0), at or 0)
    candidates = []
    for u, at in list(seen.items()) + list(named.items()):
        info, err = _pr_info(u)
        if err:
            return None, False, None, err
        if info is None or (u in named and info.get("headRefName") not in pushed):
            continue
        candidates.append((at, u, info.get("state")))
    if branch.get("url") and branch.get("state") in ("MERGED", "CLOSED"):
        candidates.append((0, branch["url"], branch["state"]))
    opened = sorted([c for c in candidates if c[2] == "OPEN"], reverse=True)
    if opened:
        latest = [c for c in opened if c[0] == opened[0][0]]
        if len(latest) > 1 or not opened[0][0]:
            return None, False, None, None
        return opened[0][1], False, None, None
    ended = sorted([c for c in candidates if c[2] in ("MERGED", "CLOSED")], reverse=True)
    if ended:
        return None, False, {"url": ended[0][1], "state": ended[0][2]}, None
    return None, False, None, None


def pr_state(url):
    """(state, error): what of the PR can change the verdict."""
    out, err = _gh(["pr", "view", url, "--json",
                    "headRefOid,title,body,commits,reviews,comments,statusCheckRollup,"
                    "files,number"])
    if err or out is None:
        return None, err or "gh pr view %s failed" % url
    try:
        pr = json.loads(out)
    except ValueError:
        return None, "gh pr view returned output that is not JSON"
    commits = [c for c in pr.get("commits") or [] if isinstance(c, dict)]
    checks, _ = rc.check_facts(pr.get("statusCheckRollup"))
    return {"head": pr.get("headRefOid"), "number": pr.get("number"),
            "title": str(pr.get("title") or ""),
            "text_sha": hashlib.sha256(("%s\n%s" % (pr.get("title"), pr.get("body")))
                                       .encode()).hexdigest(),
            "checks": sorted("%s=%s" % (c["name"], c["state"]) for c in checks["latest"]),
            "reviews": sorted("%s|%s|%s" % (rc._login(r), r.get("state"), r.get("submittedAt"))
                              for r in pr.get("reviews") or [] if isinstance(r, dict)),
            "comments": len(pr.get("comments") or []),
            "files": [str(f.get("path")) for f in pr.get("files") or []
                      if isinstance(f, dict) and f.get("path")],
            "last_commit": commits[-1].get("committedDate") if commits else None}, None


def checkouts(parsed, state, cwd, from_branch):
    roots = set(rc.pr_checkouts([e["path"] for e in parsed["edits"]], state["files"]))
    if from_branch:
        top = _git(["rev-parse", "--show-toplevel"], cwd)
        if top and top.strip():
            roots.add(top.strip())
    return sorted(roots)


RULES_FILE = os.path.join(".proofgate", "ready-rules.md")
NO_REVIEWS_RULES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "no-reviews.md")


def repo_policy(cfg, url):
    """The ready_repos entry in config.json for the pull request's "owner/repo",
    else the one for "*", else {}. merge_gate: on turns the merge gate on for the
    repository. reviews: none says its pull requests merge without a review."""
    m = rc._PR_URL_RE.match(url or "")
    conf = cfg.get("ready_repos") if isinstance(cfg.get("ready_repos"), dict) else {}
    for key in (["%s/%s" % m.group(2, 3)] if m else []) + ["*"]:
        if isinstance(conf.get(key), dict):
            return conf[key]
    return {}


def rules_for(cfg, url, roots):
    """The rules files the judge reads for this pull request: the ready_rules
    entries in config.json for its "owner/repo" and for "*", then
    .proofgate/ready-rules.md in each checkout, then the no-review rules when
    the repository's policy says reviews: none. A file that doesn't exist is left
    out."""
    m = rc._PR_URL_RE.match(url or "")
    conf = cfg.get("ready_rules") if isinstance(cfg.get("ready_rules"), dict) else {}
    paths = []
    for key in (["%s/%s" % m.group(2, 3)] if m else []) + ["*"]:
        v = conf.get(key)
        paths += [v] if isinstance(v, str) else [p for p in v or [] if isinstance(p, str)]
    paths = [os.path.expanduser(p) for p in paths] + [os.path.join(r, RULES_FILE)
                                                      for r in roots]
    if repo_policy(cfg, url).get("reviews") == "none":
        paths.append(NO_REVIEWS_RULES)
    return [p for p in dict.fromkeys(paths) if os.path.isfile(p)]


def fingerprint(parsed, state, roots):
    """What can change the verdict: the PR's head, text, checks, reviews, and
    comments; the session's edits to the PR's files; the uncommitted work in the
    PR's checkouts; and the run-like commands that concern a checkout. A turn that
    only reads, searches, or answers changes none of these."""
    edits = [e for e in parsed["edits"] if rc.is_work_path(e["path"], state["files"], roots)]
    runs = [it["id"] for it in parsed["items"] if it["kind"] == "bash"
            and rc.is_run_like(it["command"])
            and (any(r in it["command"] for r in roots)
                 or any((it.get("cwd") or "").startswith(r) for r in roots))]
    dirty = [(_git(["diff", "HEAD"], r) or "") + (_git(
        ["ls-files", "--others", "--exclude-standard"], r) or "") for r in roots]
    key = json.dumps({"head": state["head"], "text": state["text_sha"],
                      "checks": state["checks"], "reviews": state["reviews"],
                      "comments": state["comments"],
                      "edits": [(e["path"], e["ts"]) for e in edits], "runs": runs,
                      "dirty": [hashlib.sha256(d.encode()).hexdigest() for d in dirty]},
                     sort_keys=True)
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def _strip(text):
    return (text or "").strip().rstrip(")*_`'\" ").strip()


def conversational(transcript, last_message):
    """True when the last turn is plainly not a claim of being done: the session's
    last message ends with a question to the person, or the person's last message
    is a question and the turn since has no edit and no run-like command."""
    last = last_message if isinstance(last_message, str) else ""
    asked, after = "", []
    with open(transcript, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict) or obj.get("isSidechain"):
                continue
            content = (obj.get("message") or {}).get("content") if isinstance(
                obj.get("message"), dict) else None
            if obj.get("type") == "user":
                text = rc._user_text(content)
                if rc._is_real_prompt(obj, text):
                    asked, after = text, []
            elif obj.get("type") == "assistant":
                for b in content if isinstance(content, list) else (
                        [{"type": "text", "text": content}] if isinstance(content, str) else []):
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "text" and str(b.get("text") or "").strip():
                        last = last_message if isinstance(last_message, str) else b["text"]
                    elif b.get("type") == "tool_use":
                        after.append(b)
    lines = [l for l in _strip(last).splitlines() if l.strip()]
    if lines and _strip(lines[-1]).endswith("?"):
        return True
    q = _strip(asked)
    is_question = q.endswith("?") or (q.split()[:1] and q.split()[0].lower().strip(",")
                                      in _QUESTION_START)
    worked = any(b.get("name") in rc.EDIT_TOOLS or (
        b.get("name") == "Bash" and rc.is_run_like(str((b.get("input") or {}).get("command")
                                                       or ""))) for b in after)
    return bool(is_question) and not worked


def read_record(dd, sid):
    try:
        with open(record_path(dd, sid), encoding="utf-8") as f:
            rec = json.load(f)
        return rec if isinstance(rec, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".%d.tmp" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


class _Lock:
    """An exclusive lock on one session's record."""

    def __init__(self, dd, sid):
        self.path = record_path(dd, sid) + ".lock"

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.f = open(self.path, "a")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def new_record(sid, transcript, url, m, prev, cwd="", title=""):
    return {"schema": SCHEMA_VERSION, "session_id": sid, "transcript": transcript,
            "cwd": cwd, "pr": url, "pr_title": title, "time": rc.iso(time.time()),
            "mode": m, "status": None, "summary": "", "blockers": [], "question": None,
            "next_step": None, "user_check": None, "gaps": [], "closable_gaps": [],
            "action": None, "cap": None, "conversation": False,
            "sent_back": prev.get("sent_back", 0),
            "sent_back_gaps": prev.get("sent_back_gaps", []),
            "waits": prev.get("waits", []), "wait_due": False, "run": None, "queued": None,
            "rules_files": [], "pending_checks": [], "early": False, "deliver": False,
            "head": None, "judge_seconds": None,
            "fingerprint": prev.get("fingerprint"), "error": None}


def summary(rec):
    """One plain line: the status in words, the gaps to fix and to write down,
    and the question."""
    words = STATUS_WORDS.get(rec.get("status"), str(rec.get("status")))
    if rec.get("error"):
        return "Error: %s" % rec["error"]
    if rec.get("status") == "running":
        return "Judging the pull request in the background"
    if rec.get("status") in ("merged", "closed"):
        return "The pull request is %s, so there's nothing to judge" % rec["status"]
    fix = {g["id"] for g in rec.get("closable_gaps") or []}
    fix |= {g["id"] for g in rec.get("gaps") or [] if g.get("defeats")}
    write = [g for g in rec.get("gaps") or [] if g.get("documented") is False
             and not g.get("note") and g["id"] not in fix]
    line = "%s: %d to fix, %d to write down" % (words, len(fix), len(write))
    if rec.get("question"):
        line += "; question: %s" % rec["question"]
    return line


def _alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def step(data, dd, cfg, turn_blocks, turn_cap):
    """Returns {"block": reason} to send the session back, {"message": text} for
    the person, or {}."""
    m = mode(cfg)
    sid = str(data.get("session_id") or "")
    transcript = str(data.get("transcript_path") or "")
    cwd = str(data.get("cwd") or "")
    url = None
    try:
        parsed = rc.parse_transcript(transcript)
        url, from_branch, ended, err = find_pr(transcript, cwd, parsed)
        if err:
            _write_error(dd, sid, transcript, None, m, cwd, err)
            return {}
        if ended:
            _write_ended(dd, sid, transcript, m, cwd, ended)
            return {}
        if not url:
            return {}
        state, err = pr_state(url)
        if err:
            _write_error(dd, sid, transcript, url, m, cwd, err)
            return {}
        roots = checkouts(parsed, state, cwd, from_branch)
        fp = fingerprint(parsed, state, roots)
        job = {"session_id": sid, "transcript": transcript, "cwd": cwd, "pr": url,
               "from_branch": from_branch, "mode": m,
               "last_message": data.get("last_assistant_message"),
               "rules": rules_for(cfg, url, roots),
               "reviews": repo_policy(cfg, url).get("reviews") != "none"}
        if m == "on":
            _wait_for_early(dd, sid, url)
        with _Lock(dd, sid):
            prev = read_record(dd, sid)
            prev = prev if prev.get("pr") == url else {}
            if prev.get("status") == "running" and _alive((prev.get("run") or {}).get("pid")):
                if prev.get("fingerprint") != fp and prev.get("queued") != fp:
                    prev["queued"] = fp
                    write_json(record_path(dd, sid), prev)
                return {}
            if prev.get("fingerprint") == fp and not prev.get("error") \
                    and prev.get("status") != "running":
                if m == "on" and prev.get("action") == "judged_early":
                    return _hand_over(dd, prev, job, state, turn_blocks, turn_cap)
                if prev.get("action") == "wait_sent":
                    prev["action"] = "waiting"
                    write_json(record_path(dd, sid), prev)
                return {}
            rec = new_record(sid, transcript, url, m, prev, cwd, state["title"])
            rec["fingerprint"] = fp
            if m == "watch":
                return _start_background(dd, rec, job)
        rec, out = judge(rec, job, state, turn_blocks, turn_cap)
        with _Lock(dd, sid):
            _write(dd, rec)
        log_event(dd, rec, rec["action"], "stop", out.get("block") or out.get("message"),
                  judged=True)
        return out
    except Exception as e:  # advisory: never block on our own failure
        _write_error(dd, sid, transcript, url, m, cwd, "ready step failed: %s" % e)
        return {}


def _write_ended(dd, sid, transcript, m, cwd, ended):
    """A record for a PR that merged or closed: nothing to judge or send back."""
    state = ended["state"].lower()
    with _Lock(dd, sid):
        prev = read_record(dd, sid)
        if prev.get("pr") == ended["url"] and prev.get("status") == state:
            return
        last = prev if prev.get("pr") == ended["url"] else {}
        rec = new_record(sid, transcript, ended["url"], m, {}, cwd)
        rec.update(status=state, action="stopped")
        rec["summary"] = summary(rec)
        write_json(record_path(dd, sid), rec)
    log_event(dd, rec, state, "stop", last_status=last.get("status"),
              last_summary=last.get("summary"), last_time=last.get("time"))


def _write_error(dd, sid, transcript, url, m, cwd, err):
    try:
        with _Lock(dd, sid):
            rec = new_record(sid, transcript, url, m, read_record(dd, sid), cwd)
            rec.update(status="error", error=err, action="stopped")
            rec["summary"] = summary(rec)
            write_json(record_path(dd, sid), rec)
        log_event(dd, rec, "error", "hook")
    except OSError:
        pass


def _start_background(dd, rec, job):
    """Write the running record and start the judge detached from the session:
    its own process group, and no stdin, stdout, or stderr of the hook's."""
    token = uuid.uuid4().hex
    job_path = record_path(dd, rec["session_id"]) + ".job"
    write_json(job_path, dict(job, token=token))
    p = subprocess.Popen([sys.executable, os.path.abspath(__file__), "--background", job_path],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True,
                         cwd=dd, env=dict(os.environ, CLAUDE_PLUGIN_DATA=dd))
    rec.update(status="running", run={"pid": p.pid, "token": token,
                                      "started": rec["time"]})
    rec["summary"] = summary(rec)
    write_json(record_path(dd, rec["session_id"]), rec)
    return {}


class BackgroundTimeout(BaseException):
    """Not an OSError, so no code that catches I/O errors swallows it."""


def background(job_path):
    """The detached run: judge, then judge once more for each queued stop, and
    write the result only while this run is still the session's run."""
    with open(job_path, encoding="utf-8") as f:
        job = json.load(f)
    dd, sid = pg.data_dir(), job["session_id"]

    def timed_out(*_):
        raise BackgroundTimeout("the background judge took more than %d seconds"
                                % BACKGROUND_TIMEOUT_S)
    signal.signal(signal.SIGALRM, timed_out)
    signal.alarm(BACKGROUND_TIMEOUT_S)
    try:
        while True:
            with _Lock(dd, sid):
                rec = read_record(dd, sid)
                if (rec.get("run") or {}).get("token") != job["token"]:
                    return
                if rec.get("queued"):
                    rec["fingerprint"] = rec["queued"]
                rec["queued"] = None
                write_json(record_path(dd, sid), rec)
            state, err = pr_state(job["pr"])
            if err:
                raise RuntimeError(err)
            if job.get("early"):
                done = verdict(rec, job, state)
                work = done["status"] == "not_yet" and bool(set(done["blockers"]) & AGENT_WORK)
                done.update(action="judged_early", early=True, head=state["head"],
                            text_sha=state["text_sha"],
                            deliver=job["mode"] == "on" and work)
            else:
                done, _ = judge(dict(rec), job, state, 0, 0)
            with _Lock(dd, sid):
                cur = read_record(dd, sid)
                if (cur.get("run") or {}).get("token") != job["token"]:
                    return
                if cur.get("queued"):
                    continue
                done.update(run=None, queued=None)
                _write(dd, done)
                _mark_pending(dd, sid, done.get("deliver"))
            log_event(dd, done, done["action"], job.get("trigger") or "stop", judged=True)
            return
    except BaseException as e:
        with _Lock(dd, sid):
            cur = read_record(dd, sid)
            if (cur.get("run") or {}).get("token") == job["token"]:
                cur.update(status="error", error="background judge failed: %s" % e,
                           action="stopped", run=None)
                cur["summary"] = summary(cur)
                write_json(record_path(dd, sid), cur)


def judge(rec, job, state, turn_blocks, turn_cap):
    """Run pg-ready and route its result. Returns (record, hook output)."""
    return route(verdict(rec, job, state), job, state, turn_blocks, turn_cap)


def verdict(rec, job, state):
    """Run pg-ready and put its verdict on a copy of the record."""
    rec = dict(rec)
    argv = ["--transcript", job["transcript"], "--pr", job["pr"]]
    if rec["sent_back_gaps"]:
        prev_file = record_path(pg.data_dir(), rec["session_id"])
        argv += ["--previous", prev_file]
    for path in job.get("rules") or []:
        argv += ["--rules", path]
    rec["rules_files"] = job.get("rules") or []
    result = rc.run(rc.parse_args(argv))
    rec.update(time=rc.iso(time.time()), status=result["status"], blockers=result.get("blockers") or [],
               question=result.get("question"), user_check=result.get("user_check"),
               closable_gaps=result.get("closable_gaps") or [],
               gaps=[{"id": g.get("id"), "kind": g.get("kind"), "text": g.get("text"),
                      "documented": g.get("documented"),
                      "defeats": g.get("defeats_claim") is True
                      and g.get("decision", "none") == "none",
                      "closable": g.get("closable", "not_now"),
                      "note": g.get("note") is True}
                     for g in result.get("gaps") or []],
               error=result.get("error"), pr_title=state["title"],
               pending_checks=result.get("pending_checks") or [],
               head=state["head"], judge_seconds=result.get("judge_seconds"))
    if result["status"] != "error":
        rec["next_step"] = rc.signal_text(result)
    rec["summary"] = summary(rec)
    return rec


def route(rec, job, state, turn_blocks, turn_cap):
    """Decide what the hook does with a judged record: send the session back,
    ask the person, wait for checks, or let it stop. Returns (record, hook
    output)."""
    out = {}
    agent = set(rec["blockers"]) & AGENT_WORK
    m = job["mode"]
    if rec["status"] == "not_yet" and agent:
        rec["conversation"] = conversational(job["transcript"], job.get("last_message"))
        if rec["conversation"] and m == "on":
            rec["action"] = "not_sent_conversation"
        else:
            out = _send_back(rec, m, rec["next_step"], turn_blocks, turn_cap)
            if out.get("block"):
                rec["sent_back_gaps"] = rec["sent_back_gaps"] + [
                    dict(g, round=rec["sent_back"]) for g in rec["closable_gaps"]
                    if not any(rc._same_gap(g, s) for s in rec["sent_back_gaps"])]
    elif rec["status"] == "needs_you" or (rec["status"] == "not_yet" and not agent):
        rec["action"] = "stopped"
        if rec["question"]:
            out = {"message": "pg-ready needs you: %s" % rec["question"]}
    elif wait_due(rec, state, time.time(), job.get("reviews", True)):
        rec["wait_due"] = True
        if state["head"] in rec["waits"]:
            rec["action"] = "waiting"
        else:
            out = _send_back(rec, m, wait_text(job["pr"]), turn_blocks, turn_cap)
            if out.get("block"):
                rec["waits"] = rec["waits"] + [state["head"]]
                rec["action"] = "wait_sent"
    else:
        rec["action"] = "stopped"
    rec["summary"] = summary(rec)
    return rec, out


def _write(dd, rec):
    write_json(record_path(dd, rec["session_id"]), rec)
    write_json(pointer_path(dd, rec["pr"]), {"schema": SCHEMA_VERSION, "pr": rec["pr"],
                                             "session_id": rec["session_id"],
                                             "record": record_path(dd, rec["session_id"]),
                                             "time": rec["time"]})


def wait_due(rec, state, now, reviews=True):
    """A wait is due when checks are still running, or the head was pushed within
    RECENT_PUSH_S and no review has posted, and nothing else is left to do. A
    repository whose pull requests merge without a review (reviews false) never
    waits for one."""
    if rec["status"] != "ready":
        return False
    if rec.get("pending_checks"):
        return True
    pushed = rc.to_epoch(state.get("last_commit"))
    return (reviews and pushed is not None and now - pushed < RECENT_PUSH_S
            and not state["reviews"])


def wait_text(url):
    return ("Checks or a review on %s may still be coming. Run `gh pr checks %s --watch "
            "--interval 30` with a %d-second timeout on the command, then stop again so "
            "the next stop judges the finished checks and any review that arrived."
            % (url, url, WAIT_BOUND_S))


def _send_back(rec, m, reason, turn_blocks, turn_cap):
    if m == "watch":
        rec["action"] = "would_send_back"
        return {}
    if rec["sent_back"] >= SESSION_CAP:
        rec.update(action="stopped", cap="session")
        return {}
    if turn_blocks >= turn_cap:
        rec.update(action="stopped", cap="turn")
        return {}
    rec["sent_back"] += 1
    rec["action"] = "sent_back"
    return {"block": reason}


def records(dd):
    """Every session's record, newest first. A running record whose process is
    gone reads as ended without a result."""
    out = []
    d = os.path.join(dd, "ready", "sessions")
    for name in os.listdir(d) if os.path.isdir(d) else []:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(d, name), encoding="utf-8") as f:
                rec = json.load(f)
        except (OSError, ValueError):
            continue
        if rec.get("status") == "running" and not _alive((rec.get("run") or {}).get("pid")):
            rec = dict(rec, status="error",
                       error="the background judge ended without a result")
            rec["summary"] = summary(rec)
        out.append(rec)
    return sorted(out, key=lambda r: r.get("time") or "", reverse=True)


def status_line(rec):
    return "%s  %-9s  %s  %s  %s" % (rec.get("time"), STATUS_WORDS.get(
        rec.get("status"), rec.get("status")), rec.get("pr"), rec.get("session_id"),
        rec.get("summary") or "")


# --- the session's log -------------------------------------------------------------

def log_path(dd, sid):
    return os.path.join(dd, "ready", "log", "%s.jsonl" % pg.sanitize_id(sid))


def read_log(dd, sid=None):
    """The log's lines, oldest first: one session's, or every session's."""
    d = os.path.join(dd, "ready", "log")
    if sid is not None:
        names = [os.path.basename(log_path(dd, sid))]
    else:
        names = sorted(os.listdir(d)) if os.path.isdir(d) else []
    rows = []
    for name in names:
        try:
            with open(os.path.join(d, name), encoding="utf-8") as f:
                for line in f:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict):
                        rows.append(row)
        except OSError:
            continue
    return rows if sid is not None else sorted(rows, key=lambda r: r.get("time") or "")


def _prompts_since(transcript, since):
    """The last LOG_PROMPTS prompts the person typed after `since` (an ISO time),
    each clipped to LOG_PROMPT_CHARS. None for `since` gives none."""
    cut = rc.to_epoch(since) if since else None
    if cut is None or not transcript or not os.path.isfile(transcript):
        return []
    rows = []
    with open(transcript, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict) or obj.get("type") != "user" or obj.get("isSidechain"):
                continue
            content = (obj.get("message") or {}).get("content") if isinstance(
                obj.get("message"), dict) else None
            text = rc._user_text(content)
            at = rc.to_epoch(obj.get("timestamp"))
            if rc._is_real_prompt(obj, text) and at is not None and at > cut:
                rows.append({"time": obj.get("timestamp"),
                             "text": " ".join(text.split())[:LOG_PROMPT_CHARS]})
    return rows[-LOG_PROMPTS:]


def _same_for_log(a, b):
    """The same gap across two verdicts, whatever kind each verdict gave it: a
    review finding that the session wrote down comes back as a leftover."""
    return rc._same_gap(dict(a, kind=""), dict(b, kind=""))


def gap_changes(before, now):
    """Which gaps closed, stayed open, or are new since the last verdict, by id.
    Two gaps are the same as in rc._same_gap, with the kind left out."""
    return {"closed": [b.get("id") for b in before
                       if not any(_same_for_log(b, n) for n in now)],
            "still_open": [n.get("id") for n in now
                           if any(_same_for_log(n, b) for b in before)],
            "new": [n.get("id") for n in now if not any(_same_for_log(n, b) for b in before)]}


def log_event(dd, rec, event, trigger, told=None, judged=False, **extra):
    """Append one line to the session's log. event is what happened (the record's
    action, or merged, closed, error, merge_held, merge_allowed,
    merge_on_the_persons_word, early_steps_dropped); trigger is what started it
    (stop, open, push, next_command, merge, hook); told is what the session was
    told. A line for a new verdict (judged) also carries the gaps and how they
    changed since the last verdict on this pull request. Every line carries what
    the person typed since the log's last line. Never raises."""
    try:
        sid = rec.get("session_id") or ""
        lines = read_log(dd, sid)
        row = {"schema": LOG_SCHEMA, "time": rc.iso(time.time()), "session_id": sid,
               "pr": rec.get("pr"), "event": event, "trigger": trigger,
               "mode": rec.get("mode"), "head": rec.get("head"), "status": rec.get("status"),
               "blockers": rec.get("blockers") or [], "summary": rec.get("summary") or "",
               "sent_back": rec.get("sent_back") or 0, "cap": rec.get("cap"),
               "question": rec.get("question"), "error": rec.get("error"),
               "told": told, "judged": bool(judged)}
        if judged:
            before = next((l.get("gaps") or [] for l in reversed(lines)
                           if l.get("judged") and l.get("pr") == rec.get("pr")), None)
            gaps = rec.get("gaps") or []
            row.update(gaps=gaps, pending_checks=rec.get("pending_checks") or [],
                       rules_files=rec.get("rules_files") or [],
                       judge_seconds=rec.get("judge_seconds"),
                       user_check_match=(rec.get("user_check") or {}).get("match"),
                       since_last=None if before is None else gap_changes(before, gaps))
        row["person_since_last"] = _prompts_since(rec.get("transcript"),
                                                  lines[-1].get("time") if lines else None)
        row.update(extra)
        path = log_path(dd, sid)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:  # the log never gets in the hook's way
        pass


def log_line(row):
    """One log line in plain text."""
    gaps = row.get("gaps")
    parts = [str(row.get("time")), str(row.get("session_id"))[:8], str(row.get("pr")),
             "%s -> %s" % (row.get("trigger"), row.get("event")), str(row.get("status"))]
    if gaps is not None:
        parts.append("%d gaps" % len(gaps))
    ch = row.get("since_last")
    if ch:
        parts.append("%d closed, %d still open, %d new" % (
            len(ch["closed"]), len(ch["still_open"]), len(ch["new"])))
    if row.get("told"):
        parts.append("told the session")
    if row.get("person_since_last"):
        parts.append("%d prompts from the person since" % len(row["person_since_last"]))
    if row.get("last_status"):
        parts.append("last verdict: %s" % row["last_status"])
    if row.get("error"):
        parts.append("error: %s" % row["error"])
    return "  ".join(parts)


# --- the early judge (PostToolUse on Bash) ---------------------------------------

def _pending_path(dd, sid):
    return os.path.join(dd, "ready", "pending", pg.sanitize_id(sid))


def _mark_pending(dd, sid, on):
    """The marker opened-gate.sh looks for before it starts Python: this session
    has steps from an early run to hand over."""
    path = _pending_path(dd, sid)
    if on:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8"):
            pass
    elif os.path.exists(path):
        os.remove(path)


def _wait_for_early(dd, sid, url):
    """Wait, up to EARLY_WAIT_S, for an early run on this pull request that's
    still going, so the Stop step hands over its verdict."""
    deadline = time.time() + EARLY_WAIT_S
    while time.time() < deadline:
        rec = read_record(dd, sid)
        if not (rec.get("pr") == url and rec.get("status") == "running" and rec.get("early")
                and _alive((rec.get("run") or {}).get("pid"))):
            return
        time.sleep(1)


def _hand_over(dd, rec, job, state, turn_blocks, turn_cap):
    """Route a verdict an early run left, as the Stop step in on would have, and
    write the record. Call with the session's lock held. Returns the hook output."""
    rec = dict(rec, mode="on", deliver=False)
    rec, out = route(rec, dict(job, mode="on"), state, turn_blocks, turn_cap)
    _write(dd, rec)
    _mark_pending(dd, rec["session_id"], False)
    log_event(dd, rec, rec["action"], job.get("trigger") or "stop",
              out.get("block") or out.get("message"))
    return out


def opened_step(data, dd, cfg):
    """The early judge. Returns {"block": steps} to hand the main session the
    judge's steps, or {}.

    After a real `gh pr create` call, the pull request it printed is judged in the
    background at once; after a real `git push`, the session's own open pull
    request is. A run that is going takes the newer state as one more round. After
    any other Bash call in the main session, in on, steps that an early run left
    are handed over when the pull request's head and text are still the ones
    judged; a verdict on an older state is dropped, and the Stop step judges."""
    m = mode(cfg)
    cmd = str((data.get("tool_input") or {}).get("command") or "")
    sid = str(data.get("session_id") or "")
    transcript = str(data.get("transcript_path") or "")
    cwd = str(data.get("cwd") or "")
    if m == "off" or not sid or not os.path.isfile(transcript):
        return {}
    try:
        opened = bool(_calls(cmd, "gh", "pr", "create"))
        if opened or _calls(cmd, "git", "push"):
            parsed = rc.parse_transcript(transcript)
            url = None
            if opened:
                found = _PR_URL_RE.findall(json.dumps(data.get("tool_response")))
                url = found[-1] if found else None
            if not url:
                url, _, _, err = find_pr(transcript, cwd, parsed)
                if err or not url:
                    return {}
            _start_early(dd, cfg, m, sid, transcript, cwd, url, parsed,
                         "open" if opened else "push")
            return {}
        if m != "on" or data.get("agent_id"):
            return {}
        with _Lock(dd, sid):
            rec = read_record(dd, sid)
            if not rec.get("deliver") or rec.get("status") != "not_yet":
                _mark_pending(dd, sid, False)
                return {}
            state, err = pr_state(rec["pr"])
            if err:
                return {}
            if (state["head"], state["text_sha"]) != (rec.get("head"), rec.get("text_sha")):
                rec["deliver"] = False
                _write(dd, rec)
                _mark_pending(dd, sid, False)
                log_event(dd, rec, "early_steps_dropped", "next_command")
                return {}
            job = {"transcript": transcript, "pr": rec["pr"], "mode": "on",
                   "last_message": None, "reviews": True, "trigger": "next_command"}
            out = _hand_over(dd, rec, job, state, 0, 1)
        if out.get("block"):
            return {"block": "The readiness judge looked at %s as it stood at %s, while you "
                             "worked.\n\n%s" % (rec["pr"], str(state["head"])[:8], out["block"])}
        return {}
    except Exception as e:  # advisory: never get in the session's way
        _write_error(dd, sid, transcript, None, m, cwd, "early judge failed: %s" % e)
        return {}


def _start_early(dd, cfg, m, sid, transcript, cwd, url, parsed, trigger):
    """Start a background run on the pull request as it stands now, unless one
    already covers this state."""
    state, err = pr_state(url)
    if err:
        return
    roots = checkouts(parsed, state, cwd, False)
    fp = fingerprint(parsed, state, roots)
    job = {"session_id": sid, "transcript": transcript, "cwd": cwd, "pr": url,
           "from_branch": False, "mode": m, "early": True, "trigger": trigger,
           "last_message": None,
           "rules": rules_for(cfg, url, roots),
           "reviews": repo_policy(cfg, url).get("reviews") != "none"}
    with _Lock(dd, sid):
        prev = read_record(dd, sid)
        prev = prev if prev.get("pr") == url else {}
        if prev.get("status") == "running" and _alive((prev.get("run") or {}).get("pid")):
            if prev.get("fingerprint") != fp and prev.get("queued") != fp:
                prev["queued"] = fp
                write_json(record_path(dd, sid), prev)
            return
        if prev.get("fingerprint") == fp and not prev.get("error"):
            return
        rec = new_record(sid, transcript, url, m, prev, cwd, state["title"])
        rec.update(fingerprint=fp, early=True)
        _start_background(dd, rec, job)


def opened_main():
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return 0
    if not isinstance(data, dict) or data.get("tool_name") not in (None, "Bash"):
        return 0
    dd = pg.data_dir()
    try:
        with open(os.path.join(dd, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return 0
    out = opened_step(data, dd, cfg if isinstance(cfg, dict) else {})
    if out.get("block"):
        print(json.dumps({"decision": "block", "reason": out["block"]}))
    return 0


# --- the merge gate (PreToolUse on Bash) ----------------------------------------

MERGE_VALUE_FLAGS = {"-R", "--repo", "-b", "--body", "-F", "--body-file", "-t", "--subject",
                     "--match-head-commit", "-A", "--author-email"}
_MERGE_WORD_RE = re.compile(
    r"\b(admin[- ]?merge|merge\s+(it|this|that|anyway|now|the\s+pr)|go\s+ahead\s+and\s+merge|"
    r"ship\s+it)\b", re.I)
_NOT_RE = re.compile(r"\b(not|don'?t|never|no|won'?t|can'?t|shouldn'?t|wait|hold|before|"
                     r"after|once|if|when|until|unless|later)\b", re.I)
_SENTENCE_RE = re.compile(r"[^.!?\n]+[.!?]?")


def says_merge(text):
    """True when a sentence in text tells the session to merge now: it carries a
    merge word, isn't a question, and has no negation or condition (not, don't,
    never, no, wait, hold, before, after, once, if, when, until, unless, later)
    anywhere in it."""
    for s in _SENTENCE_RE.findall(text or ""):
        m = _MERGE_WORD_RE.search(s)
        if m and not s.rstrip().endswith("?") and not _NOT_RE.search(
                s[:m.start()] + " " + s[m.end():]):
            return True
    return False


def merge_targets(cmd):
    """[(selector, repo)] for each real `gh pr merge` call in a shell command:
    the number, URL, or branch it names (None for the current branch) and its
    -R/--repo value (None when it gives none)."""
    out = []
    for rest in _calls(cmd, "gh", "pr", "merge"):
        repo, sel, skip, after = None, None, False, False
        for i, t in enumerate(rest):
            if skip:
                skip = False
            elif t in ("-R", "--repo"):
                repo, skip = (rest[i + 1] if i + 1 < len(rest) else None), True
            elif t.startswith("--repo="):
                repo = t[len("--repo="):]
            elif t in MERGE_VALUE_FLAGS:
                skip = True
            elif t.startswith("-"):
                continue
            elif not after:
                after = t == "merge"
            elif sel is None:
                sel = t
        out.append((sel, repo))
    return out


def _cd_target(cmd, cwd):
    """The folder a `cd <dir>` ahead of the first `gh pr merge` moves to, else cwd.
    Options such as -P and -- are skipped."""
    for seg in pg.segments(cmd or ""):
        if _calls(seg, "gh", "pr", "merge"):
            break
        for rest in _calls(seg, "cd"):
            args = [t for t in rest if not t.startswith("-")]
            d = os.path.expanduser(args[0]) if args else ""
            d = d if os.path.isabs(d) else os.path.join(cwd, d)
            return d if os.path.isdir(d) else cwd
    return cwd


def _person_said_merge(transcript, since):
    """True when a prompt the person typed after `since` (an ISO time) tells the
    session to merge."""
    cut = rc.to_epoch(since)
    said = False
    with open(transcript, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict) or obj.get("type") != "user" or obj.get("isSidechain"):
                continue
            content = (obj.get("message") or {}).get("content") if isinstance(
                obj.get("message"), dict) else None
            text = rc._user_text(content)
            at = rc.to_epoch(obj.get("timestamp"))
            if rc._is_real_prompt(obj, text) and cut is not None and at is not None and at > cut:
                said = says_merge(text)
    return said


def _gate_text(rec, url):
    """Why the merge is denied, for the session."""
    head = "The readiness judge holds this merge of %s." % url
    if rec.get("status") == "ready":
        return ("%s It's merge-ready, but these checks are still running: %s. Wait for them "
                "to finish, then merge." % (head, ", ".join(rec.get("pending_checks") or [])))
    lines = [head]
    if rec.get("cap") == "session":
        lines.append("It was sent back %d times already, so a person decides now. Stop and "
                     "tell them what is still open." % SESSION_CAP)
    if rec.get("status") == "needs_you":
        lines.append("It needs a person: %s Stop and ask them; don't merge." % (
            rec.get("question") or "read the verdict."))
    if rec.get("next_step"):
        lines.append(rec["next_step"])
    lines.append("Do the steps, then run the merge again; the judge looks again then. If the "
                 "person tells you to merge anyway, the merge goes through.")
    return "\n\n".join(lines)


def merge_step(data, dd, cfg):
    """The merge gate. Returns {"deny": reason} to stop the merge, or {}.

    For each real `gh pr merge` call in the Bash command, on an open pull request
    whose repository has merge_gate on: reuse the session's verdict when nothing
    that can change it changed, else judge now (as the Stop step does in on, with
    the same record and send-back count). The merge goes on when the verdict is
    ready and no check is still running, or when the person told the session to
    merge after the last verdict. A selector the gate can't read (a shell
    variable), a pull request that isn't open, and any error let the merge go on."""
    cmd = str((data.get("tool_input") or {}).get("command") or "")
    sid = str(data.get("session_id") or "")
    transcript = str(data.get("transcript_path") or "")
    try:
        targets = merge_targets(cmd)
        if not targets or not sid or not os.path.isfile(transcript):
            return {}
        cwd = _cd_target(cmd, str(data.get("cwd") or ""))
        for sel, repo in targets:
            if sel and ("$" in sel or "`" in sel):
                continue
            out, err = _gh(["pr", "view"] + ([sel] if sel else [])
                           + (["-R", repo] if repo else [])
                           + ["--json", "url,state"], cwd)
            if err or not out:
                continue
            try:
                info = json.loads(out)
            except ValueError:
                continue
            url = info.get("url") if isinstance(info, dict) else None
            if not url or info.get("state") != "OPEN":
                continue
            policy = repo_policy(cfg, url)
            if policy.get("merge_gate") != "on":
                continue
            reason = _gate_one(dd, cfg, sid, transcript, cwd, url, sel is None)
            if reason:
                return {"deny": reason}
        return {}
    except Exception as e:  # advisory: never hold a merge on our own failure
        _write_error(dd, sid, transcript, None, "on", "", "merge gate failed: %s" % e)
        return {}


def _gate_one(dd, cfg, sid, transcript, cwd, url, from_branch):
    """Judge one pull request for the merge gate. Returns the deny reason, or
    None to let the merge go on."""
    parsed = rc.parse_transcript(transcript)
    state, err = pr_state(url)
    if err:
        _write_error(dd, sid, transcript, url, "on", cwd, err)
        return None
    roots = checkouts(parsed, state, cwd, from_branch)
    fp = fingerprint(parsed, state, roots)
    with _Lock(dd, sid):
        prev = read_record(dd, sid)
    prev = prev if prev.get("pr") == url else {}
    judged = prev.get("status") in ("ready", "not_yet", "needs_you") and not prev.get("error")
    if judged and prev["status"] != "ready" and _person_said_merge(transcript, prev.get("time")):
        prev.update(action="merge_on_the_persons_word", gate="merge")
        with _Lock(dd, sid):
            _write(dd, prev)
        log_event(dd, prev, "merge_on_the_persons_word", "merge")
        return None
    fresh = not (judged and prev.get("fingerprint") == fp)
    if not fresh:
        rec = prev
    else:
        rec = new_record(sid, transcript, url, "on", prev, cwd, state["title"])
        rec["fingerprint"] = fp
        job = {"session_id": sid, "transcript": transcript, "cwd": cwd, "pr": url,
               "from_branch": from_branch, "mode": "on", "last_message": None,
               "rules": rules_for(cfg, url, roots),
               "reviews": repo_policy(cfg, url).get("reviews") != "none"}
        rec, _ = judge(rec, job, state, 0, 1)
        rec["gate"] = "merge"
        with _Lock(dd, sid):
            _write(dd, rec)
    go = rec.get("status") == "error" or (
        rec.get("status") == "ready" and not rec.get("pending_checks"))
    text = None if go else _gate_text(rec, url)
    log_event(dd, rec, "merge_allowed" if go else "merge_held", "merge", text, judged=fresh)
    return text


def merge_main():
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return 0
    if not isinstance(data, dict) or data.get("tool_name") not in (None, "Bash"):
        return 0
    dd = pg.data_dir()
    try:
        with open(os.path.join(dd, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return 0
    if not isinstance(cfg, dict) or not isinstance(cfg.get("ready_repos"), dict):
        return 0
    out = merge_step(data, dd, cfg)
    if out.get("deny"):
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": out["deny"]}}))
    return 0


if __name__ == "__main__" and sys.argv[1:2] == ["--background"]:
    background(sys.argv[2])
elif __name__ == "__main__" and sys.argv[1:2] == ["--merge-gate"]:
    sys.exit(merge_main())
elif __name__ == "__main__" and sys.argv[1:2] == ["--opened"]:
    sys.exit(opened_main())
