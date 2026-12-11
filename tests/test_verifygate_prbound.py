"""Work headed for a pull request. pg_common.pr_bound reads a session's record
and its helpers' records; the Stop hook calls it first and, for any other
session, stops without a model, git, or gh call. The hook tests drive
stop-gate.sh with a stub judge and a fake gh and git on PATH."""
import json
import os
import sys
from pathlib import Path

from test_verifygate_helpers import ROOT, run_stop, stop_payload

sys.path.insert(0, str(ROOT / "scripts" / "verify-gate"))
import pg_common as pg  # noqa: E402


def _checkout(tmp_path, name="repo", worktree=False):
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    if worktree:
        (repo / ".git").write_text("gitdir: /elsewhere/.git/worktrees/%s\n" % name)
    else:
        (repo / ".git").mkdir(exist_ok=True)
    return repo


def _record(path, steps, cwd=None):
    """steps: ("user", text) | ("text", text) | (tool name, input dict)."""
    lines = []
    for n, (kind, body) in enumerate(steps):
        if kind == "user":
            lines.append({"type": "user", "cwd": cwd,
                          "message": {"role": "user", "content": body}})
        elif kind == "text":
            lines.append({"type": "assistant", "cwd": cwd, "message": {
                "role": "assistant", "content": [{"type": "text", "text": body}]}})
        else:
            tid = "toolu_%d" % n
            lines.append({"type": "assistant", "cwd": cwd, "message": {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": tid, "name": kind, "input": body}]}})
            lines.append({"type": "user", "cwd": cwd, "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": tid, "content": "ok"}]}})
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text("\n".join(json.dumps(l) for l in lines) + "\n")
    return Path(path)


def _helper_session(tmp_path):
    """`claude -p --tools '' "<prompt>"`, as the Work queue triage step runs it, from
    a git checkout."""
    repo = _checkout(tmp_path)
    return _record(tmp_path / "t.jsonl", [
        ("user", "You triage one person's work queue. Each item ..."),
        ("text", '{"items": [{"id": "td-1", "rank": 1}]}')], cwd=str(repo))


def _ops_session(tmp_path):
    """Reads, runs commands, and calls APIs, all from a git checkout, and writes a
    note outside any checkout."""
    repo = _checkout(tmp_path)
    notes = tmp_path / "notes"
    notes.mkdir()
    return _record(tmp_path / "t.jsonl", [
        ("user", "Why did last night's sync fail?"),
        ("Read", {"file_path": str(repo / "sync.py")}),
        ("Grep", {"pattern": "def sync", "path": str(repo)}),
        ("Bash", {"command": "git status && git log --oneline -5 && git diff"}),
        ("Bash", {"command": "gh pr list && gh pr view 7 && gh pr checks 7"}),
        ("Bash", {"command": "gh api repos/example/app/actions/runs | jq '.[0]'"}),
        ("Bash", {"command": "curl -s -X POST https://hooks.example.com/notify -d ok"}),
        ("Bash", {"command": "echo 'next: git push origin feat && gh pr create'"}),
        ("Bash", {"command": "grep -rn 'git commit' docs/  # gh pr merge"}),
        ("Write", {"file_path": str(notes / "sync-failure.md"), "content": "x"}),
        ("text", "The sync failed on an expired token.")], cwd=str(repo))


def _edit_session(tmp_path):
    """Edits a file in a git checkout and never commits or pushes."""
    repo = _checkout(tmp_path)
    return _record(tmp_path / "t.jsonl", [
        ("user", "Fix the export."),
        ("Edit", {"file_path": str(repo / "src" / "export.py"),
                  "old_string": "a", "new_string": "b"}),
        ("Bash", {"command": "python3 -m pytest -q"}),
        ("text", "Fixed the export.")], cwd=str(repo))


def _push_session(tmp_path, command="git push -u origin feat-export"):
    """Pushes or opens a PR from outside any git checkout, with no edit."""
    return _record(tmp_path / "t.jsonl", [
        ("user", "Ship it."), ("Bash", {"command": command}),
        ("text", "Pushed.")], cwd=str(tmp_path))


# --- pr_bound -----------------------------------------------------------------

def test_a_no_tool_helper_session_is_not_pr_bound(tmp_path):
    assert pg.pr_bound(str(_helper_session(tmp_path)), str(tmp_path / "repo")) is False


def test_a_read_only_ops_session_is_not_pr_bound(tmp_path):
    assert pg.pr_bound(str(_ops_session(tmp_path)), str(tmp_path / "repo")) is False


def test_an_edit_outside_a_checkout_is_not_pr_bound(tmp_path):
    for tool, key in (("Edit", "file_path"), ("Write", "file_path"),
                      ("MultiEdit", "file_path"), ("NotebookEdit", "notebook_path")):
        tr = _record(tmp_path / tool / "t.jsonl",
                     [(tool, {key: str(tmp_path / "scratch" / "a.ipynb")})])
        assert pg.pr_bound(str(tr)) is False, tool


def test_an_edit_inside_a_checkout_is_pr_bound(tmp_path):
    assert pg.pr_bound(str(_edit_session(tmp_path))) is True
    for tool, key in (("Edit", "file_path"), ("Write", "file_path"),
                      ("MultiEdit", "file_path"), ("NotebookEdit", "notebook_path")):
        repo = _checkout(tmp_path / tool)
        tr = _record(tmp_path / tool / "t.jsonl",
                     [(tool, {key: str(repo / "deep" / "er" / "a.ipynb")})])
        assert pg.pr_bound(str(tr)) is True, tool


def test_an_edit_in_a_worktree_is_pr_bound(tmp_path):
    repo = _checkout(tmp_path, "wt", worktree=True)
    tr = _record(tmp_path / "t.jsonl", [("Edit", {"file_path": str(repo / "a.py")})])
    assert pg.pr_bound(str(tr)) is True


def test_a_relative_edit_path_is_placed_by_the_record_cwd(tmp_path):
    repo = _checkout(tmp_path)
    inside = _record(tmp_path / "in.jsonl", [("Edit", {"file_path": "src/a.py"})],
                     cwd=str(repo))
    outside = _record(tmp_path / "out.jsonl", [("Edit", {"file_path": "src/a.py"})],
                      cwd=str(tmp_path))
    assert pg.pr_bound(str(inside)) is True
    assert pg.pr_bound(str(outside)) is False
    bare = _record(tmp_path / "bare.jsonl", [("Edit", {"file_path": "src/a.py"})])
    assert pg.pr_bound(str(bare), str(repo)) is True
    assert pg.pr_bound(str(bare), str(tmp_path)) is False


def test_commit_push_open_and_merge_are_pr_bound(tmp_path):
    for n, cmd in enumerate(["git commit -m 'fix export'",
                             "git push -u origin feat-export",
                             "cd /src/app && git -C . push origin HEAD:feat",
                             "gh pr create --fill --head feat-export",
                             "gh -R example/app pr merge 7 --squash"]):
        tr = _push_session(tmp_path / str(n), cmd)
        assert pg.pr_bound(str(tr)) is True, cmd


def test_a_helper_record_that_pushes_makes_the_session_pr_bound(tmp_path):
    tr = _helper_session(tmp_path)
    folder = pg.helpers_dir(str(tr))
    _record(os.path.join(folder, "agent-a1.jsonl"),
            [("Bash", {"command": "git status"})], cwd=str(tmp_path))
    assert pg.pr_bound(str(tr)) is False
    _record(os.path.join(folder, "agent-b2.jsonl"),
            [("Bash", {"command": "gh pr create --fill"})], cwd=str(tmp_path))
    assert pg.pr_bound(str(tr)) is True


def test_a_helper_record_that_edits_a_checkout_makes_the_session_pr_bound(tmp_path):
    tr = _helper_session(tmp_path)
    repo = _checkout(tmp_path, "other")
    _record(os.path.join(pg.helpers_dir(str(tr)), "agent-c3.jsonl"),
            [("Write", {"file_path": str(repo / "b.py"), "content": "x"})])
    assert pg.pr_bound(str(tr)) is True


def test_a_missing_record_is_not_pr_bound(tmp_path):
    assert pg.pr_bound(str(tmp_path / "gone.jsonl")) is False
    assert pg.pr_bound("") is False


# --- the Stop hook ------------------------------------------------------------

def _fakes(tmp_path):
    """A gh with no PR for any branch, and a git, that log their calls."""
    d = tmp_path / "fakebin"
    d.mkdir()
    log = tmp_path / "calls.log"
    for name in ("gh", "git"):
        exe = d / name
        exe.write_text("#!/bin/sh\necho \"%s $*\" >> '%s'\n"
                       "echo 'no pull requests found' >&2\nexit 1\n" % (name, log))
        exe.chmod(0o755)
    return str(d), log


def _data(tmp_path, log, verdict="PASS"):
    dd = tmp_path / "data"
    dd.mkdir()
    judge = "cat > /dev/null; echo '%s judge' >> '%s'; printf '%s'"
    (dd / "config.json").write_text(json.dumps({
        "gates": {"llm_judge": True}, "ready_gate": "on",
        "llm_judge_cmd": judge % ("claims", log, verdict),
        "ready_judge_cmd": judge % ("ready", log, "{}")}))
    return dd


def _stop(tmp_path, tr, verdict="PASS"):
    fakebin, log = _fakes(tmp_path)
    dd = _data(tmp_path, log, verdict)
    cwd = tmp_path / "repo" if (tmp_path / "repo").is_dir() else tmp_path
    r = run_stop(stop_payload(tr, cwd, last_message="Done. Pushed it."),
                 dd, env_extra={"PATH": fakebin + os.pathsep + os.environ["PATH"]})
    calls = log.read_text().splitlines() if log.exists() else []
    return r, calls, dd


def test_the_stop_hook_skips_work_not_headed_for_a_pr(tmp_path):
    for name, make in (("helper", _helper_session), ("ops", _ops_session)):
        base = tmp_path / name
        r, calls, dd = _stop(base, make(base), verdict="BLOCK unsupported")
        assert r.returncode == 0 and r.stdout.strip() == "", name
        assert calls == [], name
        assert sorted(os.listdir(dd)) == ["config.json"], name


def test_the_stop_hook_gates_work_headed_for_a_pr(tmp_path):
    for name, make in (("edit", _edit_session), ("push", _push_session)):
        base = tmp_path / name
        r, calls, _ = _stop(base, make(base))
        assert r.stdout.strip() == "", name
        assert calls[0] == "claims judge", name
        assert "gh pr view --json url,state,headRefName,files" in calls, name
        r, _, _ = _stop(base / "again", make(base / "again"), verdict="BLOCK unsupported")
        assert json.loads(r.stdout)["decision"] == "block", name
