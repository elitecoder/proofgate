"""Shared fixtures/helpers for ready-check tests. Contains no tests."""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PG_READY = ROOT / "bin" / "pg-ready"
sys.path.insert(0, str(ROOT / "scripts" / "ready-gate"))
import ready_check  # noqa: E402,F401


def ts(minute, hour=10):
    return "2026-11-20T%02d:%02d:00.000Z" % (hour, minute)


def make_transcript(path, items):
    """items, each with a minute offset for its timestamp:
        ("user", text, minute)
        ("text", text, minute)
        ("bash", cmd, ok, output, minute)
        ("agent", description, ok, returned, minute)
        ("edit", path, minute)  /  ("write", path, minute)
        ("notify", tool_number, result, minute)  background result for call N
        ("raw", dict)  any other transcript line
    """
    lines = []
    tid = 0
    for it in items:
        kind = it[0]
        if kind == "raw":
            lines.append(it[1])
            continue
        if kind == "user":
            lines.append({"type": "user", "timestamp": ts(it[2]),
                          "message": {"role": "user", "content": it[1]}})
            continue
        if kind == "text":
            lines.append({"type": "assistant", "timestamp": ts(it[2]),
                          "message": {"role": "assistant", "content": [
                              {"type": "text", "text": it[1]}]}})
            continue
        if kind == "notify":
            body = ("<task-notification>\n<task-id>x</task-id>\n"
                    "<tool-use-id>toolu_%d</tool-use-id>\n<status>completed</status>\n"
                    "<result>%s</result>\n</task-notification>" % (it[1], it[2]))
            lines.append({"type": "user", "timestamp": ts(it[3]),
                          "promptSource": "system",
                          "message": {"role": "user", "content": body}})
            continue
        tid += 1
        tuid = "toolu_%d" % tid
        if kind in ("edit", "write"):
            name = "Edit" if kind == "edit" else "Write"
            tu = {"type": "tool_use", "id": tuid, "name": name,
                  "input": {"file_path": it[1]}}
            minute, ok, output = it[2], True, "ok"
        elif kind == "bash":
            tu = {"type": "tool_use", "id": tuid, "name": "Bash",
                  "input": {"command": it[1]}}
            ok, output, minute = it[2], it[3], it[4]
        else:
            tu = {"type": "tool_use", "id": tuid, "name": "Agent",
                  "input": {"description": it[1], "prompt": "do it"}}
            ok, output, minute = it[2], it[3], it[4]
        lines.append({"type": "assistant", "timestamp": ts(minute),
                      "message": {"role": "assistant", "content": [tu]}})
        lines.append({"type": "user", "timestamp": ts(minute),
                      "message": {"role": "user", "content": [
                          {"type": "tool_result", "tool_use_id": tuid,
                           "content": output, "is_error": not ok}]}})
    Path(path).write_text("\n".join(json.dumps(l) for l in lines) + "\n",
                          encoding="utf-8")
    return Path(path)


def verdict(status="ready", kind="feature", evidence=("E2",), level="L3",
            gaps=(), claims=(), mechanical=None, **over):
    """A judge reply in the shape the prompt asks for."""
    v = {
        "status": status,
        "goal": "the export button saves a file",
        "kind": kind,
        "proof": {"level": level, "evidence": list(evidence),
                  "why": "ran the real command"},
        "gaps": list(gaps),
        "claims": list(claims),
        "mechanical": mechanical or {"ok": None, "why": "no PR"},
        "next_step": None,
        "also_open": [],
        "question": None,
        "proved_how": "ran the real export and saw the file",
        "user_check": {"expects": "a person clicks Export and gets a CSV file",
                       "tested_as": "the real export run once", "match": "yes",
                       "evidence": list(evidence), "missing": ""},
    }
    v.update(over)
    return v


def gap(text, kind="leftover", defeats=False, documented=True,
        revisit="when the next release is cut"):
    return {"text": text, "kind": kind, "defeats_claim": defeats,
            "documented": documented, "revisit_when": revisit}


def claim(text, state="supported", evidence=("E2",), why=None):
    return {"claim": text, "state": state, "evidence": list(evidence),
            "why": why or {"supported": "the run shows it",
                           "unverified": "nothing in this record shows it",
                           "contradicted": "the run failed"}.get(state, "")}


def judge_cmd(tmp_path, reply, capture=None):
    """A stub judge: optionally saves the prompt, then prints `reply`
    (a dict is JSON-encoded; a string is printed as-is)."""
    rf = tmp_path / "judge-reply.txt"
    rf.write_text(reply if isinstance(reply, str) else json.dumps(reply))
    sink = str(capture) if capture else "/dev/null"
    return "cat > '%s'; cat '%s'" % (sink, rf)


def run_ready(args, data_dir, path_prefix=None, timeout=60):
    env = dict(os.environ)
    env["CLAUDE_PLUGIN_DATA"] = str(data_dir)
    env.pop("PROOFGATE_JUDGE", None)
    if path_prefix:
        env["PATH"] = str(path_prefix) + os.pathsep + env.get("PATH", "")
    return subprocess.run(["sh", str(PG_READY)] + [str(a) for a in args],
                          capture_output=True, text=True, env=env,
                          timeout=timeout)


def fake_gh(tmp_path, pr=None, fail=False, diff=None, check_runs=None,
            compare=None, review_comments=None, statuses=None, body_edits=None,
            renames=None):
    """A `gh` on PATH: `pr view` prints `pr` as JSON; `pr diff` prints `diff`;
    `api .../check-runs` prints `check_runs` (raw text); `api .../compare/...`
    prints `compare`; `api .../pulls/N/comments` prints `review_comments` and
    `api .../status` prints `statuses`; `api graphql` prints `body_edits` for the
    edit-history query and `renames` for the rename query (raw text, one JSON
    document per page). A call whose text is not given
    fails. With fail=True every call fails. Each call's arguments are appended
    to gh-args.txt."""
    d = tmp_path / "fakebin"
    d.mkdir(exist_ok=True)
    gh = d / "gh"
    if fail:
        gh.write_text("#!/bin/sh\necho 'HTTP 401: Bad credentials' >&2\nexit 1\n")
    else:
        pf = tmp_path / "pr.json"
        pf.write_text(json.dumps(pr))
        files = {}
        for key, text in (("diff", diff), ("runs", check_runs),
                          ("compare", compare), ("inline", review_comments),
                          ("status", statuses), ("edits", body_edits),
                          ("renames", renames)):
            f = tmp_path / ("gh-%s.txt" % key)
            if text is not None:
                f.write_text(text)
            files[key] = f
        gh.write_text(
            "#!/bin/sh\necho \"$@\" >> '%(log)s'\n"
            "out() { [ -f \"$1\" ] || { echo \"HTTP 404: no $2\" >&2; exit 1; }; "
            "cat \"$1\"; exit 0; }\n"
            "case \"$1 $2\" in\n"
            "  'pr diff') out '%(diff)s' diff ;;\n"
            "  api*check-runs*) out '%(runs)s' check-runs ;;\n"
            "  api*compare*) out '%(compare)s' compare ;;\n"
            "  api*/pulls/*/comments) out '%(inline)s' review-comments ;;\n"
            "  api*/status) out '%(status)s' status ;;\n"
            "  'api graphql') case \"$*\" in\n"
            "    *userContentEdits*) out '%(edits)s' body-edits ;;\n"
            "    *) out '%(renames)s' renames ;;\n"
            "  esac ;;\n"
            "esac\ncat '%(pr)s'\n"
            % {"log": tmp_path / "gh-args.txt", "pr": pf, "diff": files["diff"],
               "runs": files["runs"], "compare": files["compare"],
               "inline": files["inline"], "status": files["status"],
               "edits": files["edits"], "renames": files["renames"]})
    gh.chmod(0o755)
    return d


INTENT_BLOCK = "\n".join([
    "## Intent", "<!-- proofgate:intent v1 -->",
    "- Goal: let a person save the table as a CSV file",
    "- Smallest change: one export button and its handler in src/export.py",
    "- Out of scope: the import path and the table layout",
    "- Target: example/app into main",
    "- Confirmed: yes",
    "<!-- /proofgate:intent -->"])


def check_run(name, conclusion="SUCCESS", status="COMPLETED", started=ts(30)):
    return {"__typename": "CheckRun", "name": name, "status": status,
            "conclusion": conclusion, "startedAt": started,
            "completedAt": started if status == "COMPLETED" else None}


def pr_json(checks, commits=None, **over):
    p = {"title": "Add export", "body": "Adds export.\n\n" + INTENT_BLOCK, "url":
         "https://github.com/example/app/pull/7",
         "commits": commits if commits is not None else [
             {"oid": "abc1234def", "committedDate": ts(1),
              "messageHeadline": "add export"}],
         "files": [{"path": "src/export.py", "additions": 10, "deletions": 1}],
         "statusCheckRollup": checks, "reviewDecision": "APPROVED",
         "mergeStateStatus": "CLEAN", "mergeable": "MERGEABLE",
         "headRefOid": "abc1234def5678", "baseRefName": "main",
         "isDraft": False, "reviews": [], "comments": [], "createdAt": ts(0)}
    p.update(over)
    return p
