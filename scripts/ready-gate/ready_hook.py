"""proofgate ready step: runs pg-ready from the Stop hook.

stop_gate.py calls step() after its claims check when config.json sets
ready_gate to watch or on. The step finds the session's pull request, skips
when nothing changed since its last verdict, runs pg-ready's own code path
(ready_check.run), and writes one record per session. In on mode it sends the
session back for work the agent can do. It is advisory: any error lets the
session stop, and the record carries the error.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ready_check as rc  # noqa: E402
import pg_common as pg  # noqa: E402

SCHEMA_VERSION = 1
MODES = ("off", "watch", "on")
SESSION_CAP = 6
WAIT_BOUND_S = 600
RECENT_PUSH_S = 600
GH_TIMEOUT_S = 30
AGENT_WORK = {"defeating_gap", "closable_gap", "contradicted_claim", "unverified_claim",
              "undocumented_gaps", "mechanical", "judge"}
_PR_URL_RE = re.compile(r"https?://[^\s/]+/[^\s/]+/[^\s/]+/pull/\d+")


def mode(cfg):
    m = cfg.get("ready_gate")
    return m if m in MODES else "off"


def record_path(dd, sid):
    return os.path.join(dd, "ready", "sessions", pg.sanitize_id(sid) + ".json")


def pointer_path(dd, url):
    return os.path.join(dd, "ready", "prs", rc.receipt_key(url, "") + ".json")


def _gh(args, cwd=None):
    """(stdout, error) of a gh read command."""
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


def find_pr(transcript, cwd, parsed):
    """(url, error). The open PR of the checkout's current branch; else the one
    PR that `gh pr create` printed in the session. Two or more opened PRs with
    no branch PR is ambiguous: no PR."""
    out, err = _gh(["pr", "view", "--json", "url,state"], cwd)
    if err:
        return None, err
    if out:
        try:
            pr = json.loads(out)
        except ValueError:
            pr = {}
        if pr.get("state") in (None, "OPEN") and pr.get("url"):
            return pr["url"], None
    opened = []
    for it in parsed["items"]:
        if it["kind"] == "bash" and "gh pr create" in it["command"]:
            opened += [u for u in _PR_URL_RE.findall(it["output"]) if u not in opened]
    return (opened[0] if len(opened) == 1 else None), None


def pr_state(url):
    """(state dict, error): head, body hash, last commit time, review count."""
    out, err = _gh(["pr", "view", url, "--json", "headRefOid,body,commits,reviews,number"])
    if err or out is None:
        return None, err or "gh pr view %s failed" % url
    try:
        pr = json.loads(out)
    except ValueError:
        return None, "gh pr view returned output that is not JSON"
    commits = [c for c in pr.get("commits") or [] if isinstance(c, dict)]
    return {"head": pr.get("headRefOid"), "number": pr.get("number"),
            "body_sha": hashlib.sha256(str(pr.get("body") or "").encode()).hexdigest(),
            "last_commit": commits[-1].get("committedDate") if commits else None,
            "reviews": len(pr.get("reviews") or [])}, None


def fingerprint(parsed, state):
    key = "%d|%d|%s|%s" % (len(parsed["items"]), len(parsed["edits"]), state["head"],
                           state["body_sha"])
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def read_record(dd, sid):
    try:
        with open(record_path(dd, sid), encoding="utf-8") as f:
            rec = json.load(f)
        return rec if isinstance(rec, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def new_record(sid, transcript, url, m, prev):
    return {"schema": SCHEMA_VERSION, "session_id": sid, "transcript": transcript,
            "pr": url, "time": rc.iso(time.time()), "mode": m, "status": None,
            "blockers": [], "question": None, "next_step": None, "user_check": None,
            "gaps": [], "closable_gaps": [], "action": None, "cap": None,
            "sent_back": prev.get("sent_back", 0),
            "sent_back_gaps": prev.get("sent_back_gaps", []),
            "waits": prev.get("waits", []), "wait_due": False,
            "fingerprint": prev.get("fingerprint"), "error": None}


def wait_due(result, state, now):
    """A wait is due when checks are still running, or the head was pushed within
    RECENT_PUSH_S and no review has posted, and nothing else is left to do."""
    if result["status"] != "ready":
        return False
    if result.get("waiting_on_checks"):
        return True
    pushed = rc.to_epoch(state.get("last_commit"))
    return pushed is not None and now - pushed < RECENT_PUSH_S and not state["reviews"]


def wait_text(url):
    return ("Checks or a review on %s may still be coming. Run `gh pr checks %s --watch "
            "--interval 30` with a %d-second timeout on the command, then stop again so "
            "the next stop judges the finished checks and any review that arrived."
            % (url, url, WAIT_BOUND_S))


def step(data, dd, cfg, turn_blocks, turn_cap):
    """Returns {"block": reason} to send the session back, {"message": text} for
    the person, or {}."""
    m = mode(cfg)
    sid = str(data.get("session_id") or "")
    transcript = str(data.get("transcript_path") or "")
    rec = None
    try:
        parsed = rc.parse_transcript(transcript)
        url, err = find_pr(transcript, str(data.get("cwd") or ""), parsed)
        if err:
            rec = new_record(sid, transcript, None, m, read_record(dd, sid))
            rec.update(error=err, action="stopped")
            write_json(record_path(dd, sid), rec)
            return {}
        if not url:
            return {}
        prev = read_record(dd, sid)
        rec = new_record(sid, transcript, url, m, prev if prev.get("pr") == url else {})
        state, err = pr_state(url)
        if err:
            rec.update(error=err, action="stopped")
            write_json(record_path(dd, sid), rec)
            return {}
        fp = fingerprint(parsed, state)
        if prev.get("pr") == url and prev.get("fingerprint") == fp and not prev.get("error"):
            return {}
        rec["fingerprint"] = fp
        return _judge_and_route(rec, dd, url, transcript, state, m, turn_blocks, turn_cap)
    except Exception as e:  # advisory: never block on our own failure
        rec = rec or new_record(sid, transcript, None, m, {})
        rec.update(error="ready step failed: %s" % e, action="stopped")
        try:
            write_json(record_path(dd, sid), rec)
        except OSError:
            pass
        return {}


def _judge_and_route(rec, dd, url, transcript, state, m, turn_blocks, turn_cap):
    argv = ["--transcript", transcript, "--pr", url]
    if rec["sent_back_gaps"]:
        prev_file = record_path(dd, rec["session_id"])
        argv += ["--previous", prev_file]
    result = rc.run(rc.parse_args(argv))
    rec.update(status=result["status"], blockers=result.get("blockers") or [],
               question=result.get("question"), user_check=result.get("user_check"),
               closable_gaps=result.get("closable_gaps") or [],
               gaps=[{"id": g.get("id"), "kind": g.get("kind"), "text": g.get("text"),
                      "documented": g.get("documented"),
                      "closable": g.get("closable", "not_now")}
                     for g in result.get("gaps") or []],
               error=result.get("error"))
    if result["status"] != "error":
        rec["next_step"] = rc.signal_text(result)
    out = {}
    now = time.time()
    agent = set(rec["blockers"]) & AGENT_WORK
    if result["status"] == "not_yet" and agent:
        out = _send_back(rec, m, rec["next_step"], turn_blocks, turn_cap)
        if out.get("block"):
            rec["sent_back_gaps"] = rec["sent_back_gaps"] + [
                g for g in rec["closable_gaps"]
                if not any(rc._same_gap(g, s) for s in rec["sent_back_gaps"])]
    elif result["status"] == "needs_you" or (result["status"] == "not_yet" and not agent):
        rec["action"] = "stopped"
        if rec["question"]:
            out = {"message": "pg-ready needs you: %s" % rec["question"]}
    elif wait_due(result, state, now):
        rec["wait_due"] = True
        if state["head"] in rec["waits"]:
            rec["action"] = "waiting"
        else:
            out = _send_back(rec, m, wait_text(url), turn_blocks, turn_cap)
            if out.get("block"):
                rec["waits"] = rec["waits"] + [state["head"]]
                rec["action"] = "wait_sent"
    else:
        rec["action"] = "stopped"
    write_json(record_path(dd, rec["session_id"]), rec)
    write_json(pointer_path(dd, url), {"schema": SCHEMA_VERSION, "pr": url,
                                       "session_id": rec["session_id"],
                                       "record": record_path(dd, rec["session_id"]),
                                       "time": rec["time"]})
    return out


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
