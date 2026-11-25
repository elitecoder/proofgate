"""The early judge: a PostToolUse hook on Bash that starts the ready judge when a
pull request opens or is pushed to, and hands the session the judge's steps.
Each test drives opened-gate.sh with a real PostToolUse payload, a stub judge,
and a fake gh on PATH. No model runs."""
import json
import os
import subprocess
import time

from test_readygate_helpers import ROOT, gap, verdict
from test_readygate_hook import PR, PRJ, READY, _calls, _data, _gh, _record, _session, _stop

import ready_hook  # noqa: E402  (test_readygate_helpers puts scripts/ready-gate on the path)

GATE = ROOT / "scripts" / "ready-gate" / "opened-gate.sh"
CREATE = "gh pr create -F body.md"


def _work(text="the export never ran on a real table"):
    g = gap(text, kind="proof", documented=True)
    g.update(closable="now", how="run ./export.sh on the real table")
    return verdict(evidence=["E1"], gaps=[g])


def _after(tmp_path, dd, gh, cmd, output="", sid="s1", tr=None, helper=False):
    payload = {"session_id": sid, "transcript_path": str(tr or _session(tmp_path)),
               "cwd": str(tmp_path), "hook_event_name": "PostToolUse", "tool_name": "Bash",
               "tool_input": {"command": cmd},
               "tool_response": {"stdout": output, "stderr": "", "interrupted": False}}
    if helper:
        payload["agent_id"] = "a1"
    env = dict(os.environ, CLAUDE_PLUGIN_DATA=str(dd),
               PATH=gh + os.pathsep + os.environ["PATH"])
    r = subprocess.run(["sh", str(GATE)], input=json.dumps(payload), capture_output=True,
                       text=True, env=env, timeout=120)
    assert r.returncode == 0, r.stderr
    if not r.stdout.strip():
        return None
    out = json.loads(r.stdout)
    assert out["decision"] == "block"
    return out["reason"]


def _pending(dd, sid="s1"):
    return (dd / "ready" / "pending" / sid).exists()


def test_opening_a_pr_starts_the_judge_and_does_not_hold_the_session(tmp_path):
    dd = _data(tmp_path, "on", _work())
    assert _after(tmp_path, dd, _gh(tmp_path, PRJ, branch_pr=False), CREATE, PR) is None
    rec = _record(dd)
    assert (rec["pr"], rec["status"], rec["action"]) == (PR, "not_yet", "judged_early")
    assert rec["early"] is True and rec["deliver"] is True and rec["sent_back"] == 0
    assert rec["head"] == "abc1234def5678" and _calls(tmp_path) == 1 and _pending(dd)


def test_the_steps_reach_the_session_after_its_next_command(tmp_path):
    dd = _data(tmp_path, "on", _work())
    gh = _gh(tmp_path, PRJ, branch_pr=False)
    _after(tmp_path, dd, gh, CREATE, PR)
    _record(dd)
    reason = _after(tmp_path, dd, gh, "ls")
    assert reason.startswith("The readiness judge looked at %s as it stood at abc1234d, "
                             "while you worked." % PR)
    assert "run ./export.sh on the real table" in reason
    rec = _record(dd)
    assert (rec["action"], rec["sent_back"], rec["deliver"]) == ("sent_back", 1, False)
    assert rec["sent_back_gaps"][0]["round"] == 1 and not _pending(dd)
    assert _after(tmp_path, dd, gh, "ls") is None, "handed over once"
    assert _calls(tmp_path) == 1


def test_a_helper_is_never_handed_the_steps(tmp_path):
    dd = _data(tmp_path, "on", _work())
    gh = _gh(tmp_path, PRJ, branch_pr=False)
    _after(tmp_path, dd, gh, CREATE, PR, helper=True)
    assert _record(dd)["deliver"] is True, "a helper's gh pr create starts the judge too"
    assert _after(tmp_path, dd, gh, "ls", helper=True) is None
    assert _record(dd)["deliver"] is True and _pending(dd)
    assert _after(tmp_path, dd, gh, "ls")


def test_steps_for_an_older_head_are_dropped(tmp_path):
    dd = _data(tmp_path, "on", _work())
    gh = _gh(tmp_path, PRJ, branch_pr=False)
    _after(tmp_path, dd, gh, CREATE, PR)
    _record(dd)
    (tmp_path / "pr.json").write_text(json.dumps(dict(PRJ, headRefOid="feed5678")))
    assert _after(tmp_path, dd, gh, "ls") is None
    rec = _record(dd)
    assert rec["deliver"] is False and rec["sent_back"] == 0 and not _pending(dd)


def test_the_stop_step_hands_over_an_early_verdict_without_judging_again(tmp_path):
    dd = _data(tmp_path, "on", _work())
    gh = _gh(tmp_path, PRJ)
    _after(tmp_path, dd, gh, CREATE, PR)
    _record(dd)
    _, out = _stop(tmp_path, dd, gh)
    assert out["decision"] == "block" and "run ./export.sh on the real table" in out["reason"]
    rec = _record(dd)
    assert (rec["action"], rec["sent_back"]) == ("sent_back", 1) and _calls(tmp_path) == 1
    assert not _pending(dd)


def test_a_ready_early_verdict_lets_the_session_stop(tmp_path):
    dd = _data(tmp_path, "on", READY)
    gh = _gh(tmp_path, PRJ)
    _after(tmp_path, dd, gh, CREATE, PR)
    rec = _record(dd)
    assert rec["status"] == "ready" and rec["deliver"] is False and not _pending(dd)
    assert _after(tmp_path, dd, gh, "ls") is None
    _, out = _stop(tmp_path, dd, gh)
    assert out is None and _calls(tmp_path) == 1


def test_a_push_judges_the_sessions_open_pr(tmp_path):
    dd = _data(tmp_path, "on", _work())
    gh = _gh(tmp_path, PRJ)
    assert _after(tmp_path, dd, gh, "git push origin feat-export", "pushed") is None
    assert _record(dd)["action"] == "judged_early" and _calls(tmp_path) == 1
    assert _after(tmp_path, dd, gh, "git push origin feat-export", "pushed") is None
    assert _calls(tmp_path) == 1, "the same state isn't judged twice"


def test_watch_judges_early_and_hands_nothing_over(tmp_path):
    dd = _data(tmp_path, "watch", _work())
    gh = _gh(tmp_path, PRJ, branch_pr=False)
    _after(tmp_path, dd, gh, CREATE, PR)
    rec = _record(dd)
    assert rec["status"] == "not_yet" and rec["deliver"] is False and not _pending(dd)
    assert _after(tmp_path, dd, gh, "ls") is None


def test_off_and_mentions_do_nothing(tmp_path):
    dd = _data(tmp_path, None, _work())
    assert _after(tmp_path, dd, _gh(tmp_path, PRJ, branch_pr=False), CREATE, PR) is None
    dd = _data(tmp_path, "on", _work())
    gh = _gh(tmp_path, PRJ, branch_pr=False)
    for cmd in ("echo 'gh pr create later'", "grep -rn 'git push' docs/"):
        assert _after(tmp_path, dd, gh, cmd, PR) is None
    assert _record(dd) is None and _calls(tmp_path) == 0


def test_a_command_with_nothing_waiting_never_starts_python(tmp_path):
    dd = _data(tmp_path, "on", _work())
    marker = tmp_path / "ran"
    fake = tmp_path / "pybin"
    fake.mkdir()
    (fake / "python3").write_text("#!/bin/sh\ntouch '%s'\n" % marker)
    (fake / "python3").chmod(0o755)
    payload = {"session_id": "s1", "transcript_path": str(_session(tmp_path)),
               "cwd": str(tmp_path), "tool_name": "Bash", "tool_input": {"command": "ls"}}
    env = dict(os.environ, CLAUDE_PLUGIN_DATA=str(dd),
               PATH=str(fake) + os.pathsep + os.environ["PATH"])
    r = subprocess.run(["sh", str(GATE)], input=json.dumps(payload), capture_output=True,
                       text=True, env=env, timeout=30)
    assert r.returncode == 0 and r.stdout == "" and not marker.exists()
    (dd / "ready" / "pending").mkdir(parents=True)
    (dd / "ready" / "pending" / "s1").write_text("")
    subprocess.run(["sh", str(GATE)], input=json.dumps(payload), capture_output=True,
                   text=True, env=env, timeout=30)
    assert marker.exists()


def test_a_stop_waits_for_an_early_run_that_is_still_going(tmp_path, monkeypatch):
    dd = tmp_path / "data"
    path = ready_hook.record_path(str(dd), "s1")
    going = {"pr": PR, "status": "running", "early": True, "run": {"pid": os.getpid()}}
    ready_hook.write_json(path, going)
    monkeypatch.setattr(ready_hook, "EARLY_WAIT_S", 2)
    t0 = time.time()
    ready_hook._wait_for_early(str(dd), "s1", PR)
    assert time.time() - t0 >= 2, "waits while the run is alive"
    for done in (dict(going, status="not_yet"), dict(going, early=False),
                 dict(going, run={"pid": 999999}), dict(going, pr=PR + "0")):
        ready_hook.write_json(path, done)
        t0 = time.time()
        ready_hook._wait_for_early(str(dd), "s1", PR)
        assert time.time() - t0 < 1, done
