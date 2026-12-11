"""The merge gate: a PreToolUse hook on Bash that judges a pull request when the
session runs `gh pr merge` on it. Each test drives merge-gate.sh with a real
PreToolUse payload, a stub judge, and a fake gh on PATH. No model runs."""
import json
import os
import subprocess

from test_readygate_helpers import ROOT, check_run, gap, make_transcript, pr_json, ts, verdict
from test_readygate_hook import PR, PRJ, READY, _calls, _data, _gh, _record, _session, _stop

import ready_hook  # noqa: E402  (test_readygate_helpers puts scripts/ready-gate on the path)

GATE = ROOT / "scripts" / "ready-gate" / "merge-gate.sh"
ON = {"example/app": {"merge_gate": "on"}}
MERGE = "gh pr merge 7 --squash --admin"


def _work(text="the export never ran on a real table"):
    g = gap(text, kind="proof", documented=True)
    g.update(closable="now", how="run ./export.sh on the real table")
    return verdict(evidence=["E1"], gaps=[g])


def _merge(tmp_path, dd, gh, cmd=MERGE, tr=None, sid="s1"):
    payload = {"session_id": sid, "transcript_path": str(tr or _session(tmp_path)),
               "cwd": str(tmp_path), "hook_event_name": "PreToolUse", "tool_name": "Bash",
               "tool_input": {"command": cmd}}
    env = dict(os.environ, CLAUDE_PLUGIN_DATA=str(dd),
               PATH=gh + os.pathsep + os.environ["PATH"])
    r = subprocess.run(["sh", str(GATE)], input=json.dumps(payload), capture_output=True,
                       text=True, env=env, timeout=120)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)["hookSpecificOutput"] if r.stdout.strip() else None
    if out:
        assert out["hookEventName"] == "PreToolUse" and out["permissionDecision"] == "deny"
    return out["permissionDecisionReason"] if out else None


def test_a_ready_pull_request_merges(tmp_path):
    dd = _data(tmp_path, "on", READY, ready_repos=ON)
    assert _merge(tmp_path, dd, _gh(tmp_path, PRJ)) is None
    rec = _record(dd)
    assert rec["status"] == "ready" and rec["gate"] == "merge" and _calls(tmp_path) == 1


def test_work_the_session_can_do_holds_the_merge(tmp_path):
    dd = _data(tmp_path, "on", _work(), ready_repos=ON)
    reason = _merge(tmp_path, dd, _gh(tmp_path, PRJ))
    assert reason.startswith("The readiness judge holds this merge of %s." % PR)
    assert "run ./export.sh on the real table" in reason
    assert "run the merge again" in reason
    rec = _record(dd)
    assert (rec["status"], rec["action"], rec["sent_back"]) == ("not_yet", "sent_back", 1)
    assert rec["sent_back_gaps"][0]["text"] == "the export never ran on a real table"


def test_the_same_state_is_not_judged_twice(tmp_path):
    dd = _data(tmp_path, "on", _work(), ready_repos=ON)
    gh = _gh(tmp_path, PRJ)
    first = _merge(tmp_path, dd, gh)
    again = _merge(tmp_path, dd, gh)
    assert again == first and _calls(tmp_path) == 1 and _record(dd)["sent_back"] == 1


def test_the_gate_and_the_stop_step_share_one_record(tmp_path):
    dd = _data(tmp_path, "on", _work(), ready_repos=ON)
    gh = _gh(tmp_path, PRJ)
    assert _merge(tmp_path, dd, gh)
    _, out = _stop(tmp_path, dd, gh)
    assert out is None and _calls(tmp_path) == 1, "the stop reuses the gate's verdict"
    (tmp_path / "pr.json").write_text(json.dumps(dict(PRJ, headRefOid="feed5678")))
    assert _merge(tmp_path, dd, gh) is None, "sent back once already, so the gap is written down"
    assert _record(dd)["status"] == "ready" and _calls(tmp_path) == 2


def test_a_check_still_running_holds_a_ready_merge(tmp_path):
    pr = pr_json([check_run("unit", conclusion=None, status="IN_PROGRESS")], state="OPEN")
    dd = _data(tmp_path, "on", READY, ready_repos=ON)
    reason = _merge(tmp_path, dd, _gh(tmp_path, pr))
    assert "merge-ready, but these checks are still running: unit" in reason
    assert _record(dd)["status"] == "ready"


def test_the_persons_word_after_a_verdict_lets_the_merge_through(tmp_path):
    dd = _data(tmp_path, "on", _work(), ready_repos=ON)
    gh = _gh(tmp_path, PRJ)
    assert _merge(tmp_path, dd, gh)
    later = ("raw", {"type": "user", "timestamp": "2099-01-01T00:00:00.000Z",
                     "message": {"role": "user", "content": "I've read it. Merge it anyway."}})
    tr = _session(tmp_path, [later])
    assert _merge(tmp_path, dd, gh, tr=tr) is None
    rec = _record(dd)
    assert rec["action"] == "merge_on_the_persons_word" and _calls(tmp_path) == 1


def test_an_order_to_merge_given_before_the_verdict_is_not_enough(tmp_path):
    early = ("user", "Add export, then admin-merge it when the checks pass.", 0)
    tr = make_transcript(tmp_path / "t.jsonl", [
        early, ("edit", "/repo/src/export.py", 1), ("bash", "./export.sh --real", True, "ok", 2)])
    dd = _data(tmp_path, "on", _work(), ready_repos=ON)
    assert _merge(tmp_path, dd, _gh(tmp_path, PRJ), tr=tr)
    assert _merge(tmp_path, dd, _gh(tmp_path, PRJ), tr=tr)


def test_a_repository_without_the_gate_merges_unjudged(tmp_path):
    for repos in ({}, {"example/other": {"merge_gate": "on"}}, {"example/app": {"reviews": "none"}}):
        dd = _data(tmp_path, "on", _work(), ready_repos=repos)
        assert _merge(tmp_path, dd, _gh(tmp_path, PRJ)) is None
    assert _calls(tmp_path) == 0 and _record(dd) is None


def test_every_repository_can_be_gated_at_once(tmp_path):
    dd = _data(tmp_path, "on", _work(), ready_repos={"*": {"merge_gate": "on"}})
    assert _merge(tmp_path, dd, _gh(tmp_path, PRJ))


def test_text_that_mentions_a_merge_is_not_a_merge(tmp_path):
    dd = _data(tmp_path, "on", _work(), ready_repos=ON)
    gh = _gh(tmp_path, PRJ)
    for cmd in ("echo 'then gh pr merge 7 --admin'", "grep -rn 'gh pr merge' docs/",
                "cat > note.txt <<'EOF'\ngh pr merge 7 --admin\nEOF", "gh pr view 7  # gh pr merge"):
        assert _merge(tmp_path, dd, gh, cmd) is None, cmd
    assert _calls(tmp_path) == 0


def test_what_the_gate_cannot_read_merges_unjudged(tmp_path):
    dd = _data(tmp_path, "on", _work(), ready_repos=ON)
    assert _merge(tmp_path, dd, _gh(tmp_path, PRJ), 'gh pr merge "$PR" --admin') is None
    assert _merge(tmp_path, dd, _gh(tmp_path, PRJ, missing=True)) is None
    merged = pr_json([check_run("unit")], state="MERGED")
    assert _merge(tmp_path, dd, _gh(tmp_path, merged)) is None
    assert _calls(tmp_path) == 0


def test_a_judge_that_fails_lets_the_merge_through(tmp_path):
    dd = _data(tmp_path, "on", READY, ready_repos=ON, ready_judge_cmd="exit 3")
    assert _merge(tmp_path, dd, _gh(tmp_path, PRJ)) is None
    assert _record(dd)["status"] == "error"


def test_a_repository_that_merges_without_review_tells_the_judge_and_never_waits(tmp_path):
    seen = tmp_path / "seen.txt"
    (tmp_path / "reply.json").write_text(json.dumps(READY))
    fresh = pr_json([check_run("unit")], state="OPEN", commits=[
        {"oid": "abc1234def", "committedDate": "2099-01-01T00:00:00Z",
         "messageHeadline": "add export"}])
    judge = "cat > '%s'; cat '%s'" % (seen, tmp_path / "reply.json")
    dd = _data(tmp_path, "on", READY, ready_judge_cmd=judge,
               ready_repos={"example/app": {"reviews": "none"}})
    _, out = _stop(tmp_path, dd, _gh(tmp_path, fresh))
    assert out is None and _record(dd)["action"] == "stopped"
    prompt = seen.read_text()
    assert "=== RULES THE PERSON GAVE ===" in prompt
    assert "A missing review, a\n  missing approval, and a review that nobody asked for are not gaps." in prompt
    assert _record(dd)["rules_files"] == [str(ROOT / "scripts" / "ready-gate" / "no-reviews.md")]


def test_a_repository_with_reviews_still_waits_for_one(tmp_path):
    fresh = pr_json([check_run("unit")], state="OPEN", commits=[
        {"oid": "abc1234def", "committedDate": "2099-01-01T00:00:00Z",
         "messageHeadline": "add export"}])
    dd = _data(tmp_path, "on", READY)
    _, out = _stop(tmp_path, dd, _gh(tmp_path, fresh))
    assert out["decision"] == "block" and _record(dd)["action"] == "wait_sent"


def test_the_merge_call_is_read_as_the_shell_reads_it():
    t = ready_hook.merge_targets
    assert t('gh pr merge 709 --squash --admin --subject "fix: a b (#709)" '
             '--match-head-commit abc') == [("709", None)]
    assert t("cd /repo && gh -R example/app pr merge --auto") == [(None, "example/app")]
    assert t("gh pr merge --squash --subject 'x y' https://github.com/example/app/pull/7 "
             "--repo=example/app") == [("https://github.com/example/app/pull/7", "example/app")]
    assert t("gh pr merge feat-export -t title -b body") == [("feat-export", None)]
    assert t("gh pr view 7 && echo gh pr merge 7") == []
    assert ready_hook.repo_policy({"ready_repos": {"*": {"merge_gate": "on"},
                                                   "example/app": {"reviews": "none"}}},
                                  PR) == {"reviews": "none"}
    assert ready_hook.repo_policy({"ready_repos": ["x"]}, PR) == {}


def test_a_no_or_a_question_is_not_the_persons_word(tmp_path):
    dd = _data(tmp_path, "on", _work(), ready_repos=ON)
    gh = _gh(tmp_path, PRJ)
    assert _merge(tmp_path, dd, gh)
    for said in ("Don't merge it yet.", "Should we merge this?", "Do not ship it.",
                 "Wait, merge it after the review lands.", "never merge it without me"):
        later = ("raw", {"type": "user", "timestamp": "2099-01-01T00:00:00.000Z",
                         "message": {"role": "user", "content": said}})
        assert _merge(tmp_path, dd, gh, tr=_session(tmp_path, [later])), said
    assert ready_hook.says_merge("Looks good. Ship it!")
    assert ready_hook.says_merge("Is CI green? Merge it.")
    for said in ("Merge it after CI passes.", "Merge it once the review lands",
                 "merge it if the checks are green", "Merge it later.", "Merge it, no wait."):
        assert not ready_hook.says_merge(said), said


def test_a_leading_cd_picks_the_folder_the_gate_reads(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    assert ready_hook._cd_target("cd %s && gh pr merge 7" % other, str(tmp_path)) == str(other)
    assert ready_hook._cd_target("cd other && gh pr merge 7", str(tmp_path)) == str(other)
    assert ready_hook._cd_target("cd /no/such/dir && gh pr merge", str(tmp_path)) == str(tmp_path)
    assert ready_hook._cd_target("gh pr merge 7", str(tmp_path)) == str(tmp_path)
    assert ready_hook._cd_target("cd -- %s && gh pr merge 7" % other, str(tmp_path)) == str(other)
    assert ready_hook._cd_target("cd -P other && gh pr merge 7", str(tmp_path)) == str(other)
    assert ready_hook._cd_target("gh pr merge 7; cd %s" % other, str(tmp_path)) == str(tmp_path)
