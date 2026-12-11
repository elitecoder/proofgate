"""Ready check: the judge weighs each gap blocks or note. A note holds nothing;
code keeps proof, holes, unenforced rules, and medium-or-higher review findings
at blocks. Each test runs the real pg-ready with a stub judge."""
import json

from test_readygate_helpers import gap, judge_cmd, make_transcript, ready_check as rc, run_ready, verdict
from test_readygate_hook import PRJ, _data, _gh, _record, _stop

import ready_hook  # noqa: E402  (test_readygate_helpers puts scripts/ready-gate on the path)


def _small(text="manager.py --help still prints the old entry point name", **over):
    g = gap(text, kind="leftover", documented=False)
    g.update(closable="now", how="change the usage string", weight="note")
    g.update(over)
    return g


def _go(tmp_path, gaps):
    tr = make_transcript(tmp_path / "t.jsonl", [
        ("user", "Add export.", 0), ("edit", "/repo/src/export.py", 1),
        ("bash", "./export.sh --real", True, "wrote out.csv", 2)])
    out = tmp_path / "r.json"
    r = run_ready(["--transcript", tr, "--out", out, "--judge-cmd",
                   judge_cmd(tmp_path, verdict(evidence=["E1"], gaps=gaps))],
                  tmp_path / "data")
    return r, json.loads(out.read_text())


def _kept(res):
    return [o["detail"] for o in res["overrides"] if o["rule"] == "note_kept_blocking"]


def test_a_small_item_the_judge_weighs_as_a_note_holds_nothing(tmp_path):
    r, res = _go(tmp_path, [_small()])
    assert r.returncode == 0, r.stdout
    assert res["status"] == "ready" and res["blockers"] == []
    assert res["closable_gaps"] == []
    [g] = res["gaps"]
    assert g["weight"] == "note" and g["note"] is True
    assert res["notes"] == ["%s (leftover) %s" % (g["id"], g["text"])]
    assert "Note: %s (leftover) %s" % (g["id"], g["text"]) in r.stdout.splitlines()
    assert "Gap (written down)" not in r.stdout


def test_a_gap_with_no_weight_blocks(tmp_path):
    g = _small()
    del g["weight"]
    r, res = _go(tmp_path, [g])
    assert r.returncode == 1
    assert res["blockers"] == ["closable_gap"]
    assert res["gaps"][0]["weight"] == "blocks" and res["notes"] == []


def test_an_unknown_weight_blocks(tmp_path):
    r, res = _go(tmp_path, [_small(weight="minor")])
    assert res["blockers"] == ["closable_gap"]


def test_a_note_never_needs_writing_down_but_a_blocking_gap_does(tmp_path):
    big = gap("4 workers per shard was never measured on the runners", kind="leftover",
              documented=False)
    r, res = _go(tmp_path, [_small(closable="not_now"), big])
    assert res["blockers"] == ["undocumented_gaps"]
    assert res["next_step"]["missing"] == (
        "1 gap is not written down where the reviewer will see it.")
    assert "Notes (these don't hold the merge):" in r.stdout


def test_proof_is_never_a_note(tmp_path):
    r, res = _go(tmp_path, [_small("the export never ran on a real table", kind="proof")])
    assert res["blockers"] == ["closable_gap"]
    assert res["gaps"][0]["weight"] == "blocks" and res["notes"] == []
    assert _kept(res) == ['the judge weighed "the export never ran on a real table" as a '
                          'note, but proof is never a note']


def test_a_review_finding_rated_medium_or_higher_is_never_a_note(tmp_path):
    for word in ("MEDIUM", "Critical", "P1", "important"):
        text = "Reviewer %s finding at export.py:12 has no fix or reply" % word
        r, res = _go(tmp_path, [_small(text, kind="review")])
        assert res["blockers"] == ["closable_gap"], word
        assert _kept(res) == ['the judge weighed "%s" as a note, but the review finding '
                              'is rated %s' % (text, word)]


def test_a_review_nit_can_be_a_note(tmp_path):
    r, res = _go(tmp_path, [_small("Reviewer nit at export.py:12: rename tmp", kind="review")])
    assert r.returncode == 0 and res["status"] == "ready" and _kept(res) == []


def test_a_minor_review_finding_that_describes_a_failure_can_be_a_note(tmp_path):
    text = "Adversary MINOR at export.py:40: a failed rmdir leaves the folder unmarked"
    r, res = _go(tmp_path, [_small(text, kind="review")])
    assert r.returncode == 0 and res["status"] == "ready" and _kept(res) == []


def test_post_review_comment_or_doc_only_commit_can_be_a_note(tmp_path):
    assert "touch only comments, docs, markdown, formatting" in rc.READY_PROMPT
    text = "Commit b2c1fa8 after code review only reworded a JSDoc comment"
    r, res = _go(tmp_path, [_small(text, kind="review")])
    assert r.returncode == 0 and res["status"] == "ready" and _kept(res) == []


def test_a_gap_that_defeats_the_claim_is_never_a_note(tmp_path):
    r, res = _go(tmp_path, [_small(defeats_claim=True, decision="none")])
    assert res["blockers"][0] == "defeating_gap"
    assert _kept(res) == ['the judge weighed "manager.py --help still prints the old entry '
                          'point name" as a note, but it defeats the change\'s claim']


def test_an_unenforced_rule_is_never_a_note(tmp_path):
    text = "Nothing in code enforces: every export writes a header row."
    r, res = _go(tmp_path, [_small(text, kind="fit", closable="not_now")])
    assert res["blockers"] == ["undocumented_gaps"]
    assert _kept(res) == ['the judge weighed "%s" as a note, but a rule nothing in code '
                          'enforces is never a note' % text]


def test_the_log_marks_a_note(tmp_path):
    dd = _data(tmp_path, "on", verdict(evidence=["E1"], gaps=[_small()]))
    _stop(tmp_path, dd, _gh(tmp_path, PRJ))
    _record(dd, "s1")
    row, = ready_hook.read_log(str(dd), "s1")
    assert row["status"] == "ready"
    assert [g["note"] for g in row["gaps"]] == [True]


def test_normalize_reads_a_missing_or_unknown_weight_as_blocks():
    v = rc.normalize_verdict(verdict(gaps=[
        _small(), _small(weight="minor"), {k: x for k, x in _small().items() if k != "weight"},
        _small(kind=" Proof ")]))
    assert [g["weight"] for g in v["gaps"]] == ["note", "blocks", "blocks", "note"]
    assert v["gaps"][3]["kind"] == "proof"


def test_a_proof_gap_in_capitals_is_never_a_note(tmp_path):
    r, res = _go(tmp_path, [_small("the export never ran on a real table", kind="Proof")])
    assert res["blockers"] == ["closable_gap"] and res["notes"] == []


def test_unfinished_work_is_never_a_note(tmp_path):
    for text, word in (("The fix round is uncommitted and not pushed.", "uncommitted"),
                       ("Four tests fail on the head commit.", "fail"),
                       ("The 12 eval cells are still running.", "still running"),
                       ("The branch conflicts with main.", "conflicts")):
        r, res = _go(tmp_path, [_small(text, kind="fit")])
        assert res["blockers"] == ["closable_gap"], text
        assert _kept(res) == ['the judge weighed "%s" as a note, but it names unfinished '
                              'work (%s)' % (text, word)]


def test_a_note_stays_out_of_the_gaps_block_to_paste(tmp_path):
    big = gap("4 workers per shard was never measured on the runners", kind="leftover",
              documented=False)
    r, res = _go(tmp_path, [_small(closable="not_now"), big])
    note, blocking = res["gaps"]
    assert note["note"] is True and blocking["weight"] == "blocks"
    assert blocking["id"] in res["gaps_block"] and note["id"] not in res["gaps_block"]
    assert res["next_step"]["action"].endswith(res["gaps_block"])


def test_a_claim_the_judge_left_unsettled_blocks(tmp_path):
    tr = make_transcript(tmp_path / "t.jsonl", [
        ("user", "Add export.", 0), ("bash", "./export.sh --real", True, "wrote out.csv", 1)])
    out = tmp_path / "r.json"
    reply = verdict(evidence=["E1"], claims=[{"claim": "all tests pass", "state": "false",
                                               "why": "E3 failed"}])
    r = run_ready(["--transcript", tr, "--out", out, "--judge-cmd",
                   judge_cmd(tmp_path, reply)], tmp_path / "data")
    res = json.loads(out.read_text())
    assert r.returncode == 1 and res["blockers"] == ["contradicted_claim"]


def test_spent_review_rounds_leave_notes_out_of_the_held_list(tmp_path):
    prev = tmp_path / "prev.json"
    prev.write_text(json.dumps({"sent_back_gaps": [
        {"id": "g-0000001", "kind": "review", "text": "alpha bravo charlie", "round": 1},
        {"id": "g-0000002", "kind": "review", "text": "delta echo foxtrot", "round": 2}]}))
    note = _small("Reviewer nit at export.py:9: rename tmp variable", kind="review")
    real = _small("Reviewer finding at export.py:30 has no fix or reply", kind="review",
                  weight="blocks")
    tr = make_transcript(tmp_path / "t.jsonl", [
        ("user", "Add export.", 0), ("bash", "./export.sh --real", True, "wrote out.csv", 1)])
    out = tmp_path / "r.json"
    run_ready(["--transcript", tr, "--out", out, "--previous", prev, "--judge-cmd",
               judge_cmd(tmp_path, verdict(evidence=["E1"], gaps=[note, real]))],
              tmp_path / "data")
    res = json.loads(out.read_text())
    note_id, real_id = res["gaps"][0]["id"], res["gaps"][1]["id"]
    [spent] = [o["detail"] for o in res["overrides"] if o["rule"] == "review_rounds_spent"]
    assert real_id in spent and note_id not in spent


def test_a_blocking_gap_with_no_documented_value_must_be_written_down(tmp_path):
    for value in (None, "false", "yes"):
        g = gap("the retry path was never run", kind="leftover", documented=value)
        g.update(closable="not_now", weight="blocks")
        if value is None:
            del g["documented"]
        r, res = _go(tmp_path, [g])
        assert res["blockers"] == ["undocumented_gaps"], value
        assert res["gaps"][0]["documented"] is False


def test_a_note_is_not_counted_as_a_gap_to_write_down():
    rec = {"status": "not_yet", "closable_gaps": [], "gaps": [
        {"id": "g-1", "documented": False, "note": True, "defeats": False},
        {"id": "g-2", "documented": False, "note": False, "defeats": False}]}
    assert ready_hook.summary(rec).endswith("0 to fix, 1 to write down")
