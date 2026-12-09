"""The ready step in the Stop hook. Each test drives stop-gate.sh with a real
Stop payload, a stub judge, and a fake gh on PATH. No model runs."""
import atexit
import json
import os
import shutil
import tempfile
import time

from test_readygate_helpers import (
    check_run, gap, make_transcript, pr_json, ready_check as rc, ts, verdict)
from test_verifygate_helpers import run_stop, stop_payload

import ready_hook  # noqa: E402  (test_readygate_helpers puts scripts/ready-gate on the path)

PR = "https://github.com/example/app/pull/7"
# The sessions below edit files in this git checkout.
REPO = os.path.realpath(tempfile.mkdtemp(prefix="pg-checkout-"))
os.mkdir(os.path.join(REPO, ".git"))
atexit.register(shutil.rmtree, REPO, True)


def _gh(tmp_path, pr, branch_pr=True, missing=False, states=None):
    """A gh whose `pr view` with no URL answers for the checkout's branch, and
    whose state query for a PR number in `states` ({number: (state, branch)})
    answers with that state."""
    d = tmp_path / "fakebin"
    d.mkdir(exist_ok=True)
    (tmp_path / "pr.json").write_text(json.dumps(pr))
    (tmp_path / "branch.json").write_text(json.dumps({
        "url": PR, "state": "OPEN", "headRefName": "feat-export", "files": pr.get("files")}))
    sd = tmp_path / "states"
    sd.mkdir(exist_ok=True)
    for n, (state, head) in (states or {}).items():
        (sd / ("%s.json" % n)).write_text(json.dumps({
            "url": "https://github.com/example/app/pull/%s" % n, "state": state,
            "headRefName": head}))
    gh = d / "gh"
    if missing:
        gh.write_text("#!/bin/sh\nexit 127\n")
        gh.chmod(0o755)
        return str(d)
    gh.write_text(
        "#!/bin/sh\necho \"$@\" >> '%(log)s'\n"
        "if [ \"$1 $2\" = 'pr view' ] && [ \"$5\" = 'url,state,headRefName' ] "
        "&& [ -f \"%(states)s/${3##*/}.json\" ]; then cat \"%(states)s/${3##*/}.json\"; exit 0; fi\n"
        "if [ \"$1 $2\" = 'pr view' ]; then\n"
        "  case \"$3\" in --json) %(branch)s ;; esac\n"
        "  cat '%(pr)s'; exit 0\nfi\n"
        "if [ \"$1 $2\" = 'pr diff' ]; then echo 'diff --git a/src/export.py b/src/export.py'; exit 0; fi\n"
        "echo 'HTTP 404' >&2; exit 1\n"
        % {"log": tmp_path / "gh-args.txt", "pr": tmp_path / "pr.json", "states": sd,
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
        ("user", "Add export.", 0), ("edit", REPO + "/src/export.py", 1),
        ("bash", "./export.sh --real", True, "wrote out.csv", 2)] + list(extra))


def _stop(tmp_path, dd, gh, tr=None, active=False, sid="s1"):
    tr = tr or _session(tmp_path)
    r = run_stop(stop_payload(tr, tmp_path, sid=sid, active=active), dd,
                 env_extra={"PATH": gh + os.pathsep + os.environ["PATH"]})
    out = r.stdout.strip()
    return r, (json.loads(out) if out else None)


def _record(dd, sid="s1", settle=True):
    """The session's record; by default, after any background run has finished."""
    p = dd / "ready" / "sessions" / ("%s.json" % sid)
    deadline = time.time() + 120
    while True:
        rec = json.loads(p.read_text()) if p.exists() else None
        if not settle or rec is None or rec.get("status") != "running" \
                or time.time() > deadline:
            return rec
        time.sleep(0.1)


def _edit(minute, path=REPO + "/src/export.py"):
    return ("edit", path, minute)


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


def test_of_two_open_prs_the_latest_wins_and_a_tie_is_ambiguous(tmp_path):
    tr = _session(tmp_path, [
        ("bash", "gh pr create -F a.md", True, "https://github.com/example/app/pull/7", 3),
        ("bash", "gh pr create -F b.md", True, "https://github.com/example/app/pull/8", 4)])
    dd = _data(tmp_path, "watch", NOT_YET)
    gh = _gh(tmp_path, PRJ, branch_pr=False, states={7: ("OPEN", "a"), 8: ("OPEN", "b")})
    _stop(tmp_path, dd, gh, tr)
    assert _record(dd)["pr"] == "https://github.com/example/app/pull/8"
    tie = _session(tmp_path, [
        ("bash", "gh pr create -F a.md", True, "https://github.com/example/app/pull/7", 3),
        ("bash", "gh pr create -F b.md", True, "https://github.com/example/app/pull/8", 3)])
    dd = _data(tmp_path / "tie" if (tmp_path / "tie").mkdir() is None else None, "watch", NOT_YET)
    _, out = _stop(tmp_path, dd, gh, tie, sid="tie")
    assert out is None and _record(dd, "tie") is None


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
    assert set(rec) == {"schema", "session_id", "transcript", "cwd", "pr", "pr_title",
                        "time", "mode", "status", "summary", "blockers", "question",
                        "next_step", "user_check", "gaps", "closable_gaps", "action", "cap",
                        "conversation", "sent_back", "sent_back_gaps", "waits", "wait_due",
                        "run", "queued", "fingerprint", "error", "rules_files",
                        "pending_checks", "early", "deliver", "head", "judge_seconds"}
    assert rec["rules_files"] == [] and rec["pending_checks"] == []
    assert rec["early"] is False and rec["deliver"] is False
    assert rec["cwd"] == str(tmp_path) and rec["pr_title"] == "Add export"
    assert rec["summary"] == "Not ready: 0 to fix, 1 to write down"
    assert rec["run"] is None and rec["queued"] is None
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


def test_only_a_change_that_can_move_the_verdict_is_judged(tmp_path):
    dd = _data(tmp_path, "watch", NOT_YET)
    gh = _gh(tmp_path, PRJ)

    def stop(extra=()):
        _stop(tmp_path, dd, gh, _session(tmp_path, extra))
        _record(dd)
        return _calls(tmp_path)

    assert stop() == 1
    assert stop() == 1, "an identical stop"
    reads = [("bash", "grep -rn export src", True, "src/export.py", 3),
             ("bash", "cat %s/src/export.py" % REPO, True, "def export(): ...", 4),
             ("text", "It reads rows.", 5)]
    assert stop(reads) == 1, "a turn that only reads and answers"
    other = reads + [("bash", "python3 -m pytest -q", True, "5 passed", 6)]
    assert stop(other) == 1, "a run outside the PR's checkout"
    ran = other + [("bash", "cd %s && ./export.sh --real" % REPO, True, "ok", 7)]
    assert stop(ran) == 2, "a run in the PR's checkout"
    edited = ran + [_edit(8)]
    assert stop(edited) == 3, "an edit to the PR's files"
    (tmp_path / "pr.json").write_text(json.dumps(pr_json([check_run("unit", "FAILURE")],
                                                         state="OPEN")))
    assert stop(edited) == 4, "a check changed state"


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
        extra.append(_edit(10 + n))
        _, out = _stop(tmp_path, dd, gh, _session(tmp_path, extra), sid="s1")
    rec = _record(dd)
    assert out is None and rec["sent_back"] == 6 and rec["cap"] == "session"


def test_review_work_is_sent_back_twice_then_only_written_down(tmp_path):
    def reply(text):
        g = gap(text, kind="review", documented=True)
        g.update(closable="now", how="run an independent review of it")
        return verdict(evidence=["E1"], gaps=[g])
    texts = ["commit aaa1111 had no review", "nobody checked bbb2222 afterwards",
             "the scorer edit in ccc3333 was looked at by its author only"]
    dd = _data(tmp_path, "on", reply(texts[0]))
    gh = _gh(tmp_path, PRJ)
    outs = []
    for n, text in enumerate(texts):
        (tmp_path / "reply.json").write_text(json.dumps(reply(text)))
        (tmp_path / "pr.json").write_text(json.dumps(dict(PRJ, headRefOid="feed000%d" % n)))
        outs.append(_stop(tmp_path, dd, gh)[1])
    assert outs[0]["decision"] == "block" and outs[1]["decision"] == "block"
    assert outs[2] is None and _calls(tmp_path) == 3
    rec = _record(dd)
    assert [(g["text"], g["round"]) for g in rec["sent_back_gaps"]] == [(texts[0], 1),
                                                                         (texts[1], 2)]
    assert rec["status"] == "ready" and rec["sent_back"] == 2 and rec["cap"] is None


def _other_work(tmp_path, extra=()):
    """A session that never touched the PR's files."""
    return make_transcript(tmp_path / "t.jsonl", [
        ("user", "Tidy the notes.", 0), ("edit", REPO + "/notes/plan.txt", 1),
        ("bash", "./notes.sh --check", True, "ok", 2)] + list(extra))


def _not_judged(tmp_path, dd):
    assert _record(dd) is None and _calls(tmp_path) == 0


def test_another_sessions_pr_on_the_checkouts_branch_is_not_this_sessions(tmp_path):
    dd = _data(tmp_path, "on", NOT_YET)
    _, out = _stop(tmp_path, dd, _gh(tmp_path, PRJ), _other_work(tmp_path))
    assert out is None
    _not_judged(tmp_path, dd)


def test_the_checkouts_pr_is_the_sessions_when_it_pushed_the_branch(tmp_path):
    dd = _data(tmp_path, "on", NOT_YET)
    tr = _other_work(tmp_path, [("bash", "git -C %s push -u origin feat-export" % REPO, True,
                                 "pushed", 3)])
    _, out = _stop(tmp_path, dd, _gh(tmp_path, PRJ), tr)
    assert out["decision"] == "block" and _record(dd)["pr"] == PR


def test_text_that_mentions_gh_pr_create_does_not_open_a_pr(tmp_path):
    url = "https://github.com/example/app/pull/7"
    mentions = [
        ("bash", "cat > scan.py <<'EOF'\nif 'gh pr create' in cmd:\n    print(url)\nEOF\n"
                 "python3 scan.py", True, url, 3),
        ("bash", "grep -rn 'gh pr create' logs/", True, "logs/a.txt: gh pr create -> %s" % url, 4),
        ("bash", "echo \"next: gh pr create --head feat-7\"  # gh pr create", True, url, 5)]
    dd = _data(tmp_path, "on", NOT_YET)
    gh = _gh(tmp_path, PRJ, branch_pr=False, states={7: ("OPEN", "feat-7")})
    _, out = _stop(tmp_path, dd, gh, _session(tmp_path, mentions))
    assert out is None
    _not_judged(tmp_path, dd)


def test_text_that_mentions_git_push_does_not_push_a_branch(tmp_path):
    url = "https://github.com/example/app/pull/7"
    mentions = [
        ("bash", "echo 'later: git push origin feat-7'", True, "later: git push origin feat-7", 3),
        ("bash", "python3 - <<'EOF'\nprint('git push origin feat-7')\nEOF", True,
         "git push origin feat-7", 4),
        ("bash", "gh pr list", True, url, 5)]
    dd = _data(tmp_path, "on", NOT_YET)
    gh = _gh(tmp_path, PRJ, branch_pr=False, states={7: ("OPEN", "feat-7")})
    _, out = _stop(tmp_path, dd, gh, _session(tmp_path, mentions))
    assert out is None
    _not_judged(tmp_path, dd)


def test_real_calls_are_told_from_mentions():
    calls = ready_hook._calls
    assert calls("cd /repo && gh pr create -F body.md", "gh", "pr", "create") == [
        ["pr", "create", "-F", "body.md"]]
    assert calls("gh -R example/app pr create --fill | tee out.txt", "gh", "pr", "create")
    assert calls("env GH_TOKEN=x gh pr create --fill", "gh", "pr", "create")
    assert not calls("grep -rn 'gh pr create' .", "gh", "pr", "create")
    assert not calls("echo gh pr create", "gh", "pr", "create")
    assert not calls("cat <<'EOF'\ngh pr create --fill\nEOF", "gh", "pr", "create")
    assert not calls("gh pr view 7  # then gh pr create", "gh", "pr", "create")
    bash = lambda cmd: [{"kind": "bash", "command": cmd}]
    pushed = ready_hook._pushed_branches
    assert pushed(bash("git -C /repo push -u origin feat-1")) == {"feat-1"}
    assert pushed(bash("git push origin HEAD:refs/heads/feat-2")) == {"feat-2"}
    assert pushed(bash("gh pr create --head 'feat-3' --fill")) == {"feat-3"}
    assert pushed(bash("gh pr create --head=feat-4 --fill")) == {"feat-4"}
    assert pushed(bash("echo 'git push origin feat-5'")) == set()
    assert pushed(bash("git push")) == set()


RULE = "A changed file outside src/ is a fit gap."


def _rules_run(tmp_path, mode, ready_rules):
    seen = tmp_path / "seen.txt"
    (tmp_path / "reply.json").write_text(json.dumps(NOT_YET))
    dd = _data(tmp_path, mode, NOT_YET, ready_rules=ready_rules,
               ready_judge_cmd="cat > '%s'; cat '%s'" % (seen, tmp_path / "reply.json"))
    _stop(tmp_path, dd, _gh(tmp_path, PRJ))
    rec = _record(dd)
    return rec, seen.read_text()


def test_the_judge_reads_the_rules_listed_for_the_prs_repository(tmp_path):
    mine = tmp_path / "app-rules.md"
    mine.write_text(RULE)
    other = tmp_path / "other-rules.md"
    other.write_text("A rule for another repository.")
    for mode in ("on", "watch"):
        rec, prompt = _rules_run(tmp_path, mode, {"example/app": [str(mine)],
                                                  "example/other": [str(other)]})
        assert rec["rules_files"] == [str(mine)], mode
        assert "=== RULES THE PERSON GAVE ===" in prompt and RULE in prompt
        assert "A rule for another repository." not in prompt


def test_with_no_rules_listed_the_prompt_has_no_rules_section(tmp_path):
    rec, prompt = _rules_run(tmp_path, "on", {"example/other": ["/nope.md"]})
    assert rec["rules_files"] == [] and "=== RULES THE PERSON GAVE ===" not in prompt


def test_rules_for_every_repository_and_rules_in_the_checkout(tmp_path):
    everywhere = tmp_path / "all.md"
    everywhere.write_text("x")
    root = tmp_path / "checkout"
    (root / ".proofgate").mkdir(parents=True)
    (root / ".proofgate" / "ready-rules.md").write_text("y")
    cfg = {"ready_rules": {"*": str(everywhere), "example/app": [str(tmp_path / "gone.md")]}}
    assert ready_hook.rules_for(cfg, PR, [str(root), str(tmp_path / "bare")]) == [
        str(everywhere), str(root / ".proofgate" / "ready-rules.md")]
    assert ready_hook.rules_for({}, PR, []) == []
    assert ready_hook.rules_for({"ready_rules": ["not a map"]}, PR, []) == []


def test_a_new_turn_starts_its_count_at_zero_with_the_claims_check_off(tmp_path):
    texts = {1: "the export never ran on a real table", 2: "no changelog line was added",
             3: "the import path skips large files", 4: "the help text names an old command"}

    def reply(n):
        g = gap(texts[n], kind="leftover", documented=True)
        g.update(closable="now", how="close it")
        (tmp_path / "reply.json").write_text(json.dumps(verdict(evidence=["E1"], gaps=[g])))
        (tmp_path / "pr.json").write_text(json.dumps(dict(PRJ, headRefOid="feed000%d" % n)))
    dd = _data(tmp_path, "on", NOT_YET)
    gh = _gh(tmp_path, PRJ)
    reply(1)
    assert _stop(tmp_path, dd, gh)[1]["decision"] == "block", "turn 1"
    assert _stop(tmp_path, dd, gh)[1] is None, "turn 2 starts with nothing changed"
    reply(2)
    assert _stop(tmp_path, dd, gh, active=True)[1]["decision"] == "block"
    reply(3)
    assert _stop(tmp_path, dd, gh, active=True)[1]["decision"] == "block", \
        "two send-backs in turn 2, whatever turn 1 left"
    reply(4)
    assert _stop(tmp_path, dd, gh, active=True)[1] is None
    assert _record(dd)["cap"] == "turn" and _record(dd)["sent_back"] == 3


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
    (tmp_path / "pr.json").write_text(json.dumps(dict(PRJ, headRefOid="feed5678")))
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
        extra.append(_edit(10 + n))
        _, out = _stop(tmp_path, dd, gh, _session(tmp_path, extra), active=n > 0)
        sent.append(bool(out and out.get("decision") == "block"))
    assert sent == [True, True, False]
    assert _record(dd)["cap"] == "turn"


# --- watch runs in the background ---------------------------------------------------

def _slow_judge(tmp_path, reply, seconds):
    rf = tmp_path / "reply.json"
    rf.write_text(json.dumps(reply))
    log = tmp_path / "runs.log"
    return ("cat > /dev/null; echo x >> '%s'; echo start >> '%s'; sleep %s; "
            "echo end >> '%s'; cat '%s'" % (tmp_path / "calls.txt", log, seconds, log, rf))


def test_watch_returns_at_once_and_the_record_shows_running(tmp_path):
    dd = _data(tmp_path, "watch", NOT_YET, ready_judge_cmd=_slow_judge(tmp_path, NOT_YET, 8))
    t0 = time.time()
    r, out = _stop(tmp_path, dd, _gh(tmp_path, PRJ))
    took = time.time() - t0
    assert out is None and r.returncode == 0 and took < 6, took
    running = _record(dd, settle=False)
    assert running["status"] == "running" and running["run"]["pid"]
    assert running["summary"] == "Judging the pull request in the background"
    done = _record(dd)
    assert done["status"] == "not_yet" and done["run"] is None
    assert time.time() - t0 >= 8


def test_a_newer_stop_queues_one_more_round_behind_the_run(tmp_path):
    dd = _data(tmp_path, "watch", NOT_YET, ready_judge_cmd=_slow_judge(tmp_path, NOT_YET, 2))
    gh = _gh(tmp_path, PRJ)
    _stop(tmp_path, dd, gh)
    _stop(tmp_path, dd, gh, _session(tmp_path, [_edit(5)]))
    assert _record(dd, settle=False)["queued"]
    _stop(tmp_path, dd, gh, _session(tmp_path, [_edit(5), _edit(6)]))
    rec = _record(dd)
    assert rec["status"] == "not_yet" and rec["queued"] is None
    assert (tmp_path / "runs.log").read_text().split() == ["start", "end", "start", "end"]


def test_a_run_whose_process_is_gone_reads_as_an_error(tmp_path):
    dd = _data(tmp_path, "watch", NOT_YET)
    p = dd / "ready" / "sessions" / "s1.json"
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"schema": 1, "session_id": "s1", "pr": PR, "status": "running",
                             "time": ts(0), "run": {"pid": 999999, "token": "t"},
                             "fingerprint": "f"}))
    [rec] = json.loads(_status(tmp_path, dd, "--json").stdout)
    assert rec["status"] == "error" and rec["error"] == "the background judge ended without a result"
    _stop(tmp_path, dd, _gh(tmp_path, PRJ))
    assert _record(dd)["status"] == "not_yet" and _calls(tmp_path) == 1


def test_a_failure_in_the_background_leaves_the_error(tmp_path):
    dd = _data(tmp_path, "watch", NOT_YET)
    gh = _gh(tmp_path, PRJ)
    marker = tmp_path / "fakebin" / "gh"
    marker.write_text(marker.read_text().replace(
        "if [ \"$1 $2\" = 'pr view' ]; then\n",
        "if [ \"$1 $2\" = 'pr view' ] && [ \"$3\" != '--json' ] && [ -f '%s' ]; then exit 1; fi\n"
        "if [ \"$1 $2\" = 'pr view' ] && [ \"$3\" != '--json' ]; then touch '%s'; fi\n"
        "if [ \"$1 $2\" = 'pr view' ]; then\n" % (tmp_path / "seen", tmp_path / "seen")))
    _stop(tmp_path, dd, gh)
    rec = _record(dd)
    assert rec["status"] == "error" and rec["error"].startswith("background judge failed:")
    assert rec["run"] is None


def test_a_background_timeout_leaves_the_error(tmp_path, monkeypatch):
    import ready_hook
    dd = _data(tmp_path, "watch", NOT_YET, ready_judge_cmd=_slow_judge(tmp_path, NOT_YET, 8))
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(dd))
    monkeypatch.setenv("PATH", _gh(tmp_path, PRJ) + os.pathsep + os.environ["PATH"])
    monkeypatch.setattr(ready_hook, "BACKGROUND_TIMEOUT_S", 3)
    tr = _session(tmp_path)
    rec = ready_hook.new_record("s1", str(tr), PR, "watch", {})
    rec.update(status="running", run={"pid": os.getpid(), "token": "tok"})
    ready_hook.write_json(ready_hook.record_path(str(dd), "s1"), rec)
    job = tmp_path / "job.json"
    job.write_text(json.dumps({"session_id": "s1", "transcript": str(tr), "pr": PR,
                               "mode": "watch", "token": "tok", "cwd": str(tmp_path)}))
    ready_hook.background(str(job))
    rec = _record(dd)
    assert rec["status"] == "error"
    assert rec["error"] == "background judge failed: the background judge took more than 3 seconds"
    time.sleep(8)
    log = tmp_path / "runs.log"
    assert "end" not in (log.read_text() if log.exists() else ""), "the judge was killed"


# --- on doesn't interrupt a conversation --------------------------------------------

def test_on_does_not_send_back_a_question_and_its_answer(tmp_path):
    dd = _data(tmp_path, "on", NOT_YET)
    tr = _session(tmp_path, [("user", "Why does the export skip empty rows?", 3),
                             ("bash", "grep -n empty src/export.py", True, "12: skip", 4),
                             ("text", "Because line 12 skips them.", 5)])
    _, out = _stop(tmp_path, dd, _gh(tmp_path, PRJ), tr)
    rec = _record(dd)
    assert out is None and rec["action"] == "not_sent_conversation"
    assert rec["conversation"] is True and rec["status"] == "not_yet"


def test_on_does_not_send_back_while_the_session_asks_the_person(tmp_path):
    dd = _data(tmp_path, "on", NOT_YET)
    tr = _session(tmp_path, [("text", "Should the export include hidden columns?", 4)])
    _, out = _stop(tmp_path, dd, _gh(tmp_path, PRJ), tr)
    assert out is None and _record(dd)["action"] == "not_sent_conversation"


def test_on_sends_back_when_the_turn_did_work_after_a_question(tmp_path):
    dd = _data(tmp_path, "on", NOT_YET)
    tr = _session(tmp_path, [("user", "Can you also export the totals?", 3), _edit(4),
                             ("text", "Done: totals are exported.", 5)])
    _, out = _stop(tmp_path, dd, _gh(tmp_path, PRJ), tr)
    assert out["decision"] == "block" and _record(dd)["conversation"] is False


# --- pg-ready --status ------------------------------------------------------------

def _status(tmp_path, dd, *args):
    import subprocess
    from test_readygate_helpers import PG_READY
    env = dict(os.environ, CLAUDE_PLUGIN_DATA=str(dd))
    return subprocess.run(["sh", str(PG_READY), "--status"] + list(args),
                          capture_output=True, text=True, env=env, timeout=60)


def test_status_lists_the_latest_record_per_session_newest_first(tmp_path):
    dd = _data(tmp_path, "on", NOT_YET)
    gh = _gh(tmp_path, PRJ)
    _stop(tmp_path, dd, gh, sid="older")
    time.sleep(1.1)
    _stop(tmp_path, dd, gh, sid="newer")
    calls = _calls(tmp_path)
    r = _status(tmp_path, dd)
    lines = r.stdout.splitlines()
    assert len(lines) == 2 and "newer" in lines[0] and "older" in lines[1]
    assert "Not ready" in lines[0] and PR in lines[0]
    assert lines[0].endswith("Not ready: 0 to fix, 1 to write down")
    recs = json.loads(_status(tmp_path, dd, "--json").stdout)
    assert [x["session_id"] for x in recs] == ["newer", "older"]
    assert _calls(tmp_path) == calls, "the status command ran a judge"


def test_status_with_no_records(tmp_path):
    r = _status(tmp_path, _data(tmp_path, "on", NOT_YET))
    assert r.returncode == 0 and r.stdout.strip() == "No ready records yet."



# --- only an open PR is judged; a helper's PR is found ---------------------------------

PR7 = "https://github.com/example/app/pull/7"


def _opened(n, minute):
    return ("bash", "gh pr create -F body.md", True,
            "https://github.com/example/app/pull/%d" % n, minute)


def test_a_merged_pr_is_recorded_and_not_judged(tmp_path):
    for state in ("MERGED", "CLOSED"):
        dd = _data(tmp_path / state if (tmp_path / state).mkdir() is None else None,
                   "on", NOT_YET)
        gh = _gh(tmp_path, PRJ, branch_pr=False, states={7: (state, "feat")})
        _, out = _stop(tmp_path, dd, gh, _session(tmp_path, [_opened(7, 3)]), sid=state)
        rec = _record(dd, state)
        assert out is None and _calls(tmp_path) == 0, state
        assert rec["status"] == state.lower() and rec["pr"] == PR7
        assert rec["summary"] == "The pull request is %s, so there's nothing to judge" % state.lower()
        assert rec["action"] == "stopped" and rec["sent_back"] == 0


def test_a_session_that_opens_a_new_pr_is_judged_on_it(tmp_path):
    dd = _data(tmp_path, "watch", NOT_YET)
    gh = _gh(tmp_path, PRJ, branch_pr=False, states={7: ("MERGED", "a"), 9: ("OPEN", "b")})
    _stop(tmp_path, dd, gh, _session(tmp_path, [_opened(7, 3)]))
    assert _record(dd)["status"] == "merged"
    _stop(tmp_path, dd, gh, _session(tmp_path, [_opened(7, 3), _opened(9, 5)]))
    rec = _record(dd)
    assert rec["pr"] == "https://github.com/example/app/pull/9" and rec["status"] == "not_yet"


def _helper_opened(tmp_path, name, launched_by, n, minute):
    from test_readygate_helper_records import make_helper
    make_helper(tmp_path / "t" / "subagents", name, launched_by,
                [("bash", "git push -u origin feat-%d" % n, True, "pushed", minute),
                 _opened(n, minute)])


def test_a_pr_a_helper_opened_is_found(tmp_path):
    _helper_opened(tmp_path, "h1", "toolu_3", 7, 4)
    tr = _session(tmp_path, [("agent", "ship it", True, "shipped", 3)])
    dd = _data(tmp_path, "watch", NOT_YET)
    _stop(tmp_path, dd, _gh(tmp_path, PRJ, branch_pr=False, states={7: ("OPEN", "feat-7")}), tr)
    assert _record(dd)["pr"] == PR7 and _record(dd)["status"] == "not_yet"


def test_of_two_helper_prs_the_open_one_is_judged(tmp_path):
    _helper_opened(tmp_path, "h1", "toolu_3", 7, 4)
    _helper_opened(tmp_path, "h2", "toolu_4", 8, 6)
    tr = _session(tmp_path, [("agent", "ship one", True, "x", 3), ("agent", "ship two", True, "x", 5)])
    dd = _data(tmp_path, "watch", NOT_YET)
    gh = _gh(tmp_path, PRJ, branch_pr=False, states={7: ("OPEN", "feat-7"), 8: ("MERGED", "feat-8")})
    _stop(tmp_path, dd, gh, tr)
    assert _record(dd)["pr"] == PR7


def test_a_pr_the_session_names_counts_only_when_its_branch_was_pushed(tmp_path):
    named = [("text", "The helper opened https://github.com/example/app/pull/7.", 6)]
    dd = _data(tmp_path, "watch", NOT_YET)
    gh = _gh(tmp_path, PRJ, branch_pr=False, states={7: ("OPEN", "feat-7")})
    _stop(tmp_path, dd, gh, _session(tmp_path, named))
    assert _record(dd) is None, "a PR only mentioned"
    _stop(tmp_path, dd, gh, _session(tmp_path, [("bash", "git push origin HEAD:feat-7", True,
                                                 "ok", 5)] + named))
    assert _record(dd)["pr"] == PR7


def test_nothing_found_does_nothing(tmp_path):
    dd = _data(tmp_path, "on", NOT_YET)
    tr = _session(tmp_path, [("text", "See https://github.com/example/app/pull/7 for context.", 4)])
    _, out = _stop(tmp_path, dd, _gh(tmp_path, PRJ, branch_pr=False), tr)
    assert out is None and _record(dd) is None and _calls(tmp_path) == 0


def test_the_background_timeout_is_not_swallowed_as_an_io_error():
    import ready_hook
    assert not issubclass(ready_hook.BackgroundTimeout, Exception)
    try:
        try:
            raise ready_hook.BackgroundTimeout("late")
        except OSError:
            raise AssertionError("caught as an I/O error")
    except ready_hook.BackgroundTimeout:
        pass


def test_a_failed_step_keeps_the_pull_request_on_its_error(tmp_path, monkeypatch):
    import ready_hook
    dd = _data(tmp_path, "on", NOT_YET)
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(dd))
    monkeypatch.setenv("PATH", _gh(tmp_path, PRJ) + os.pathsep + os.environ["PATH"])
    def boom(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(ready_hook, "checkouts", boom)
    tr = _session(tmp_path)
    out = ready_hook.step({"session_id": "s1", "transcript_path": str(tr),
                           "cwd": str(tmp_path)}, str(dd), {"ready_gate": "on"}, 0, 2)
    assert out == {}
    rec = _record(dd)
    assert rec["error"] == "ready step failed: disk full" and rec["pr"] == PR


def test_the_early_wait_and_both_judges_fit_the_stop_hooks_timeout():
    import stop_gate
    from test_readygate_helpers import ROOT, ready_check as rc
    hooks = json.loads((ROOT / "hooks" / "hooks.json").read_text())
    [stop] = [h for group in hooks["hooks"]["Stop"] for h in group["hooks"]]
    worst = (stop_gate.JUDGE_TIMEOUT_S + ready_hook.EARLY_WAIT_S + rc.JUDGE_TIMEOUT_S
             + rc.GH_TIMEOUT_S)
    assert worst < stop["timeout"] == ready_hook.BACKGROUND_TIMEOUT_S
