"""The ready step in the Stop hook. Each test drives stop-gate.sh with a real
Stop payload, a stub judge, and a fake gh on PATH. No model runs."""
import json
import os

from test_readygate_helpers import (
    check_run, gap, make_transcript, pr_json, ready_check as rc, ts, verdict)
from test_verifygate_helpers import run_stop, stop_payload

PR = "https://github.com/example/app/pull/7"


def _gh(tmp_path, pr, branch_pr=True, missing=False):
    """A gh whose `pr view` with no URL answers for the checkout's branch."""
    d = tmp_path / "fakebin"
    d.mkdir(exist_ok=True)
    (tmp_path / "pr.json").write_text(json.dumps(pr))
    (tmp_path / "branch.json").write_text(json.dumps({"url": PR, "state": "OPEN"}))
    gh = d / "gh"
    if missing:
        gh.write_text("#!/bin/sh\nexit 127\n")
        gh.chmod(0o755)
        return str(d)
    gh.write_text(
        "#!/bin/sh\necho \"$@\" >> '%(log)s'\n"
        "if [ \"$1 $2\" = 'pr view' ]; then\n"
        "  case \"$3\" in --json) %(branch)s ;; esac\n"
        "  cat '%(pr)s'; exit 0\nfi\n"
        "if [ \"$1 $2\" = 'pr diff' ]; then echo 'diff --git a/src/export.py b/src/export.py'; exit 0; fi\n"
        "echo 'HTTP 404' >&2; exit 1\n"
        % {"log": tmp_path / "gh-args.txt", "pr": tmp_path / "pr.json",
           "branch": "cat '%s'; exit 0" % (tmp_path / "branch.json") if branch_pr
           else "echo 'no pull requests found' >&2; exit 1"})
    gh.chmod(0o755)
    return str(d)


def _judge(tmp_path, reply):
    rf = tmp_path / "reply.json"
    rf.write_text(json.dumps(reply))
    return "cat > /dev/null; echo x >> '%s'; cat '%s'" % (tmp_path / "calls.txt", rf)


def _calls(tmp_path):
    p = tmp_path / "calls.txt"
    return len(p.read_text().splitlines()) if p.exists() else 0


def _data(tmp_path, mode, reply, **cfg):
    d = tmp_path / "data"
    d.mkdir(exist_ok=True)
    conf = {"gates": {"llm_judge": False}, "ready_judge_cmd": _judge(tmp_path, reply)}
    if mode is not None:
        conf["ready_gate"] = mode
    conf.update(cfg)
    (d / "config.json").write_text(json.dumps(conf))
    return d


def _session(tmp_path, extra=()):
    return make_transcript(tmp_path / "t.jsonl", [
        ("user", "Add export.", 0), ("edit", "/repo/src/export.py", 1),
        ("bash", "./export.sh --real", True, "wrote out.csv", 2)] + list(extra))


def _stop(tmp_path, dd, gh, tr=None, active=False, sid="s1"):
    tr = tr or _session(tmp_path)
    r = run_stop(stop_payload(tr, tmp_path, sid=sid, active=active), dd,
                 env_extra={"PATH": gh + os.pathsep + os.environ["PATH"]})
    out = r.stdout.strip()
    return r, (json.loads(out) if out else None)


def _record(dd, sid="s1"):
    p = dd / "ready" / "sessions" / ("%s.json" % sid)
    return json.loads(p.read_text()) if p.exists() else None


NOT_YET = verdict(status="not_yet", evidence=["E1"],
                  gaps=[gap("no changelog line", kind="leftover", documented=False)])
READY = verdict(evidence=["E1"])
PRJ = pr_json([check_run("unit")], state="OPEN")


def test_off_behaves_as_today(tmp_path):
    for mode in (None, "off"):
        dd = _data(tmp_path, mode, NOT_YET)
        r, out = _stop(tmp_path, dd, _gh(tmp_path, PRJ))
        assert out is None and r.returncode == 0
        assert not (dd / "ready").exists() and _calls(tmp_path) == 0
        assert not (tmp_path / "gh-args.txt").exists()


def test_no_pr_does_nothing(tmp_path):
    dd = _data(tmp_path, "on", NOT_YET)
    _, out = _stop(tmp_path, dd, _gh(tmp_path, PRJ, branch_pr=False))
    assert out is None and _record(dd) is None and _calls(tmp_path) == 0


def test_two_opened_prs_with_no_branch_pr_is_ambiguous(tmp_path):
    tr = _session(tmp_path, [
        ("bash", "gh pr create -F a.md", True, "https://github.com/example/app/pull/7", 3),
        ("bash", "gh pr create -F b.md", True, "https://github.com/example/app/pull/8", 4)])
    dd = _data(tmp_path, "on", NOT_YET)
    _, out = _stop(tmp_path, dd, _gh(tmp_path, PRJ, branch_pr=False), tr)
    assert out is None and _record(dd) is None


def test_the_pr_the_session_opened_is_found_without_a_branch_pr(tmp_path):
    tr = _session(tmp_path, [
        ("bash", "gh pr create -F a.md", True, "Created https://github.com/example/app/pull/7", 3)])
    dd = _data(tmp_path, "watch", READY)
    _stop(tmp_path, dd, _gh(tmp_path, PRJ, branch_pr=False), tr)
    assert _record(dd)["pr"] == PR


def test_watch_records_and_never_blocks(tmp_path):
    dd = _data(tmp_path, "watch", NOT_YET)
    r, out = _stop(tmp_path, dd, _gh(tmp_path, PRJ))
    assert out is None and r.returncode == 0
    rec = _record(dd)
    assert set(rec) == {"schema", "session_id", "transcript", "pr", "time", "mode",
                        "status", "blockers", "question", "next_step", "user_check",
                        "gaps", "closable_gaps", "action", "cap", "sent_back",
                        "sent_back_gaps", "waits", "wait_due", "fingerprint", "error"}
    assert (rec["schema"], rec["mode"], rec["pr"], rec["status"]) == (1, "watch", PR, "not_yet")
    assert rec["blockers"] == ["undocumented_gaps"] and rec["action"] == "would_send_back"
    assert rec["sent_back"] == 0 and rec["error"] is None
    assert rec["gaps"][0]["text"] == "no changelog line" and rec["gaps"][0]["documented"] is False
    assert rec["next_step"].startswith("Not merge-ready yet.")
    ptr = json.loads((dd / "ready" / "prs" / (rc.receipt_key(PR, "") + ".json")).read_text())
    assert ptr["session_id"] == "s1" and ptr["record"].endswith("ready/sessions/s1.json")


def test_on_sends_the_session_back_for_agent_work(tmp_path):
    dd = _data(tmp_path, "on", NOT_YET)
    _, out = _stop(tmp_path, dd, _gh(tmp_path, PRJ))
    assert out["decision"] == "block" and out["reason"].startswith("Not merge-ready yet.")
    rec = _record(dd)
    assert rec["action"] == "sent_back" and rec["sent_back"] == 1


def test_an_unchanged_state_is_skipped(tmp_path):
    dd = _data(tmp_path, "watch", NOT_YET)
    gh = _gh(tmp_path, PRJ)
    _stop(tmp_path, dd, gh)
    _stop(tmp_path, dd, gh)
    assert _calls(tmp_path) == 1
    _stop(tmp_path, dd, gh, _session(tmp_path, [("bash", "make lint", True, "ok", 3)]))
    assert _calls(tmp_path) == 2


def test_ready_lets_the_session_stop_with_a_receipt(tmp_path):
    dd = _data(tmp_path, "on", READY)
    _, out = _stop(tmp_path, dd, _gh(tmp_path, PRJ))
    assert out is None
    assert _record(dd)["status"] == "ready" and _record(dd)["action"] == "stopped"
    assert list((dd / "ledger" / "receipts" / "ready").glob("*.json"))


def test_needs_you_stops_and_shows_the_question(tmp_path):
    dd = _data(tmp_path, "on", verdict(status="needs_you", question="Ship behind a flag?",
                                       evidence=["E1"]))
    _, out = _stop(tmp_path, dd, _gh(tmp_path, PRJ))
    assert out == {"systemMessage": "pg-ready needs you: Ship behind a flag?"}
    assert _record(dd)["question"] == "Ship behind a flag?"


def test_pending_checks_send_one_wait_per_head(tmp_path):
    pr = pr_json([check_run("e2e", None, status="IN_PROGRESS")], state="OPEN")
    dd = _data(tmp_path, "on", READY)
    gh = _gh(tmp_path, pr)
    _, out = _stop(tmp_path, dd, gh)
    assert out["decision"] == "block" and "gh pr checks %s --watch --interval 30" % PR in out["reason"]
    assert "600-second timeout" in out["reason"]
    rec = _record(dd)
    assert rec["action"] == "wait_sent" and rec["waits"] == ["abc1234def5678"]
    _, out = _stop(tmp_path, dd, gh, _session(tmp_path, [("bash", "gh pr checks 7", True, "e2e pending", 3)]))
    assert out is None and _record(dd)["action"] == "waiting"


def test_watch_records_a_due_wait_without_sending(tmp_path):
    pr = pr_json([check_run("e2e", None, status="IN_PROGRESS")], state="OPEN")
    dd = _data(tmp_path, "watch", READY)
    _, out = _stop(tmp_path, dd, _gh(tmp_path, pr))
    assert out is None
    rec = _record(dd)
    assert rec["wait_due"] is True and rec["action"] == "would_send_back" and rec["waits"] == []


def test_the_session_cap_ends_the_loop(tmp_path):
    dd = _data(tmp_path, "on", NOT_YET)
    gh = _gh(tmp_path, PRJ)
    extra = []
    for n in range(7):
        extra.append(("bash", "echo %d" % n, True, "x", 3))
        _, out = _stop(tmp_path, dd, gh, _session(tmp_path, extra), sid="s1")
    rec = _record(dd)
    assert out is None and rec["sent_back"] == 6 and rec["cap"] == "session"


def test_the_turn_cap_ends_the_loop(tmp_path):
    dd = _data(tmp_path, "on", NOT_YET)
    (dd / "state").mkdir(parents=True)
    (dd / "state" / "s1.blocks").write_text("2")
    _, out = _stop(tmp_path, dd, _gh(tmp_path, PRJ), active=True)
    rec = _record(dd)
    assert out is None and rec["cap"] == "turn" and rec["sent_back"] == 0


def test_the_claims_check_and_the_ready_step_share_the_turn_cap(tmp_path):
    dd = _data(tmp_path, "on", NOT_YET, gates={"llm_judge": True},
               llm_judge_cmd="printf 'BLOCK the push claim is unsupported'")
    tr = _session(tmp_path, [("text", "Pushed the branch.", 3)])
    gh = _gh(tmp_path, PRJ)
    _, out = _stop(tmp_path, dd, gh, tr)
    assert out["reason"].endswith("the push claim is unsupported")
    assert _record(dd) is None, "the ready step waits behind a claims block"
    blocks = 0
    for n in range(4):
        _, out = _stop(tmp_path, dd, gh, tr, active=True)
        blocks += bool(out and out.get("decision") == "block")
    assert blocks == 1, "two blocks in the turn at most"


def test_a_judge_failure_lets_the_session_stop(tmp_path):
    dd = _data(tmp_path, "on", NOT_YET, ready_judge_cmd="cat > /dev/null; exit 4")
    _, out = _stop(tmp_path, dd, _gh(tmp_path, PRJ))
    rec = _record(dd)
    assert out is None and rec["status"] == "error" and "judge exited 4" in rec["error"]


def test_a_missing_gh_lets_the_session_stop(tmp_path):
    dd = _data(tmp_path, "on", NOT_YET)
    _, out = _stop(tmp_path, dd, _gh(tmp_path, PRJ, missing=True))
    assert out is None and _calls(tmp_path) == 0


def test_a_closable_gap_is_sent_back_once_then_may_be_written_down(tmp_path):
    g = gap("the export never ran on a real table", kind="proof", documented=True)
    g.update(closable="now", how="run ./export.sh on the real table")
    dd = _data(tmp_path, "on", verdict(evidence=["E1"], gaps=[g]))
    gh = _gh(tmp_path, PRJ)
    _, out = _stop(tmp_path, dd, gh)
    assert out["decision"] == "block" and "run ./export.sh on the real table" in out["reason"]
    assert _record(dd)["sent_back_gaps"][0]["text"] == "the export never ran on a real table"
    _, out = _stop(tmp_path, dd, gh, _session(tmp_path, [("bash", "./export.sh --real-table", False,
                                                          "no access", 3)]))
    rec = _record(dd)
    assert out is None and rec["status"] == "ready" and rec["blockers"] == []


def test_a_failing_check_sends_the_session_back(tmp_path):
    dd = _data(tmp_path, "on", READY)
    _, out = _stop(tmp_path, dd, _gh(tmp_path, pr_json([check_run("unit", "FAILURE")],
                                                       state="OPEN")))
    assert out["decision"] == "block" and "unit (failure)" in out["reason"]
    assert _record(dd)["blockers"] == ["mechanical"]



def test_the_ready_step_counts_toward_the_turn_cap(tmp_path):
    dd = _data(tmp_path, "on", NOT_YET, gates={"llm_judge": True}, llm_judge_cmd="printf PASS")
    gh = _gh(tmp_path, PRJ)
    extra, sent = [("text", "Done.", 3)], []
    for n in range(3):
        extra.append(("bash", "echo %d" % n, True, "x", 4))
        _, out = _stop(tmp_path, dd, gh, _session(tmp_path, extra), active=n > 0)
        sent.append(bool(out and out.get("decision") == "block"))
    assert sent == [True, True, False]
    assert _record(dd)["cap"] == "turn"
