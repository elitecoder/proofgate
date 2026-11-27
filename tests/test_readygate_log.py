"""The judge's session log: one line for every verdict and for everything the
hooks do with one. Each test drives the real hooks with a stub judge and a fake
gh. No model runs."""
import json

from test_readygate_helpers import check_run, gap, pr_json, run_ready, verdict
from test_readygate_hook import PR, PRJ, READY, _data, _gh, _record, _session, _stop
from test_readygate_merge_gate import ON, _merge
from test_readygate_opened import CREATE, _after

import ready_hook  # noqa: E402  (test_readygate_helpers puts scripts/ready-gate on the path)


def _work(text="the export never ran on a real table"):
    g = gap(text, kind="proof", documented=True)
    g.update(closable="now", how="run ./export.sh on the real table")
    return verdict(evidence=["E1"], gaps=[g])


def _log(dd, sid="s1"):
    _record(dd, sid)
    return ready_hook.read_log(str(dd), sid)


def _reply(tmp_path, reply, head):
    (tmp_path / "reply.json").write_text(json.dumps(reply))
    (tmp_path / "pr.json").write_text(json.dumps(dict(PRJ, headRefOid=head)))


def test_a_send_back_is_logged_with_what_the_session_was_told(tmp_path):
    dd = _data(tmp_path, "on", _work())
    _, out = _stop(tmp_path, dd, _gh(tmp_path, PRJ))
    row, = _log(dd)
    assert (row["schema"], row["session_id"], row["pr"]) == (1, "s1", PR)
    assert (row["trigger"], row["event"], row["status"], row["mode"]) == (
        "stop", "sent_back", "not_yet", "on")
    assert row["judged"] is True and row["told"] == out["reason"]
    assert row["head"] == "abc1234def5678" and row["sent_back"] == 1
    assert [g["text"] for g in row["gaps"]] == ["the export never ran on a real table"]
    assert set(row["gaps"][0]) == {"id", "kind", "text", "documented", "defeats", "closable",
                                   "note"}
    assert row["gaps"][0]["note"] is False
    assert row["since_last"] is None and row["person_since_last"] == []
    assert row["blockers"] == ["closable_gap"] and row["user_check_match"] == "yes"
    assert isinstance(row["judge_seconds"], float) and row["summary"].startswith("Not ready")


def test_the_next_verdict_says_which_gaps_closed_and_which_are_new(tmp_path):
    dd = _data(tmp_path, "on", _work())
    gh = _gh(tmp_path, PRJ)
    _stop(tmp_path, dd, gh)
    first = _log(dd)[0]["gaps"][0]["id"]
    kept = gap("the export never ran on a real table", kind="proof", documented=True)
    kept.update(closable="now", how="run it")
    added = gap("no changelog line", kind="leftover", documented=False)
    _reply(tmp_path, verdict(evidence=["E1"], gaps=[kept, added]), "feed0001")
    said = ("raw", {"type": "user", "timestamp": "2099-01-01T00:00:00.000Z",
                    "message": {"role": "user", "content": "Why is this taking so long?"}})
    _stop(tmp_path, dd, gh, _session(tmp_path, [said]))
    rows = _log(dd)
    assert len(rows) == 2
    ch = rows[1]["since_last"]
    assert ch["closed"] == [] and ch["still_open"] == [first] and len(ch["new"]) == 1
    assert rows[1]["person_since_last"] == [{"time": "2099-01-01T00:00:00.000Z",
                                             "text": "Why is this taking so long?"}]
    _reply(tmp_path, verdict(evidence=["E1"], gaps=[dict(added, documented=True)]), "feed0002")
    _stop(tmp_path, dd, gh)
    ch = _log(dd)[2]["since_last"]
    assert ch["closed"] == [first] and len(ch["still_open"]) == 1 and ch["new"] == []


def test_a_merge_is_logged_with_the_last_verdict(tmp_path):
    dd = _data(tmp_path, "on", _work())
    _stop(tmp_path, dd, _gh(tmp_path, PRJ))
    merged = pr_json([check_run("unit")], state="MERGED")
    (tmp_path / "branch.json").write_text(json.dumps({"url": PR, "state": "MERGED"}))
    gh = _gh(tmp_path, merged)
    (tmp_path / "branch.json").write_text(json.dumps({"url": PR, "state": "MERGED"}))
    _stop(tmp_path, dd, gh)
    _stop(tmp_path, dd, gh)
    rows = _log(dd)
    assert [r["event"] for r in rows] == ["sent_back", "merged"], "logged once"
    assert rows[1]["last_status"] == "not_yet" and rows[1]["judged"] is False
    assert rows[1]["last_summary"].startswith("Not ready") and rows[1]["last_time"]


def test_an_early_verdict_and_its_hand_over_are_two_lines(tmp_path):
    dd = _data(tmp_path, "on", _work())
    gh = _gh(tmp_path, PRJ, branch_pr=False, states={7: ("OPEN", "feat-export")})
    tr = _session(tmp_path, [("bash", CREATE, True, PR, 3)])
    _after(tmp_path, dd, gh, CREATE, PR, tr=tr)
    _record(dd)
    reason = _after(tmp_path, dd, gh, "ls", tr=tr)
    a, b = _log(dd)
    assert (a["trigger"], a["event"], a["judged"], a["told"]) == ("open", "judged_early", True, None)
    assert (b["trigger"], b["event"], b["judged"]) == ("next_command", "sent_back", False)
    assert reason.endswith(b["told"]) and "gaps" not in b
    _reply(tmp_path, _work("the import was never tried on a large file"), "feed0003")
    _after(tmp_path, dd, gh, "git push origin feat-export", "pushed", tr=tr)
    _record(dd)
    (tmp_path / "pr.json").write_text(json.dumps(dict(PRJ, headRefOid="feed0004")))
    _after(tmp_path, dd, gh, "ls", tr=tr)
    assert [(r["trigger"], r["event"]) for r in _log(dd)[2:]] == [
        ("push", "judged_early"), ("next_command", "early_steps_dropped")]


def test_the_merge_gate_logs_what_it_decided(tmp_path):
    dd = _data(tmp_path, "on", _work(), ready_repos=ON)
    gh = _gh(tmp_path, PRJ)
    reason = _merge(tmp_path, dd, gh)
    _merge(tmp_path, dd, gh)
    later = ("raw", {"type": "user", "timestamp": "2099-01-01T00:00:00.000Z",
                     "message": {"role": "user", "content": "Merge it anyway."}})
    _merge(tmp_path, dd, gh, tr=_session(tmp_path, [later]))
    rows = _log(dd)
    assert [(r["trigger"], r["event"], r["judged"]) for r in rows] == [
        ("merge", "merge_held", True), ("merge", "merge_held", False),
        ("merge", "merge_on_the_persons_word", False)]
    assert rows[0]["told"] == reason and rows[2]["person_since_last"][0]["text"] == "Merge it anyway."
    dd2 = _data(tmp_path / "b", "on", READY, ready_repos=ON) if (tmp_path / "b").mkdir() is None else None
    _merge(tmp_path / "b", dd2, _gh(tmp_path / "b", PRJ), tr=_session(tmp_path / "b"))
    row, = _log(dd2)
    assert (row["event"], row["told"], row["status"]) == ("merge_allowed", None, "ready")


def test_an_error_is_logged(tmp_path):
    dd = _data(tmp_path, "on", READY, ready_judge_cmd="exit 3")
    _stop(tmp_path, dd, _gh(tmp_path, PRJ))
    row, = _log(dd)
    assert row["status"] == "error" and row["error"] and row["judged"] is True


def test_watch_logs_the_verdict_it_would_have_sent(tmp_path):
    dd = _data(tmp_path, "watch", _work())
    _stop(tmp_path, dd, _gh(tmp_path, PRJ))
    row, = _log(dd)
    assert (row["mode"], row["event"], row["told"]) == ("watch", "would_send_back", None)


def test_a_log_that_cannot_be_written_never_stops_the_hook(tmp_path):
    dd = _data(tmp_path, "on", _work())
    (dd / "ready").mkdir()
    (dd / "ready" / "log").write_text("not a folder")
    _, out = _stop(tmp_path, dd, _gh(tmp_path, PRJ))
    assert out["decision"] == "block" and _record(dd)["sent_back"] == 1


def test_pg_ready_prints_the_log(tmp_path):
    dd = _data(tmp_path, "on", _work())
    _stop(tmp_path, dd, _gh(tmp_path, PRJ))
    _record(dd)
    r = run_ready(["--log"], dd)
    assert r.returncode == 0
    line, = r.stdout.strip().splitlines()
    assert "  s1  %s  stop -> sent_back  not_yet  1 gaps  told the session" % PR in line
    rows = json.loads(run_ready(["--log", "--json", "--session", "s"], dd).stdout)
    assert len(rows) == 1 and rows[0]["event"] == "sent_back"
    assert run_ready(["--log", "--session", "zz"], dd).stdout.strip() == "No log lines yet."
    assert ready_hook.gap_changes(
        [{"id": "a", "kind": "proof", "text": "the export never ran on a real table"}],
        [{"id": "b", "kind": "proof", "text": "export has not run against a real table"},
         {"id": "c", "kind": "fit", "text": "a slow import"}]) == {
            "closed": [], "still_open": ["b"], "new": ["c"]}
    assert ready_hook.gap_changes(
        [{"id": "a", "kind": "review", "text": "two tests compare two fixed commits and can never fail"}],
        [{"id": "b", "kind": "leftover", "text": "Two tests now compare two fixed commits and can no longer fail."}]) == {
            "closed": [], "still_open": ["b"], "new": []}, "the same gap under another kind"
