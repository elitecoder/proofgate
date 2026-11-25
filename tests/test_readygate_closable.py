"""Ready check: fix first, write down second. A gap the session can close now is
work; writing it down settles it only after one attempt."""
import json

from test_readygate_helpers import gap, judge_cmd, make_transcript, ready_check as rc, run_ready, verdict


def _gap(text="the export never ran on a real table", documented=True, **over):
    g = gap(text, kind="proof", documented=documented)
    g.update(closable="now", how="run ./export.sh on the real table and show the file")
    g.update(over)
    return g


def _go(tmp_path, reply, extra=()):
    tr = make_transcript(tmp_path / "t.jsonl", [
        ("user", "Add export.", 0), ("edit", "/repo/src/export.py", 1),
        ("bash", "./export.sh --fixture", True, "wrote out.csv", 2)])
    out = tmp_path / "r.json"
    r = run_ready(["--transcript", tr, "--out", out, "--judge-cmd",
                   judge_cmd(tmp_path, reply)] + list(extra), tmp_path / "data")
    return r, json.loads(out.read_text()), out


def test_a_closable_gap_is_work_even_when_written_down(tmp_path):
    r, res, _ = _go(tmp_path, verdict(evidence=["E1"], gaps=[_gap()]))
    assert res["status"] == "not_yet" and res["blockers"] == ["closable_gap"]
    assert res["text_only"] is False
    assert res["next_step"]["action"] == (
        "Do this work before you write any gap down:\n\n- the export never ran on a real "
        "table: run ./export.sh on the real table and show the file")
    assert res["closable_gaps"][0]["text"] == "the export never ran on a real table"
    assert rc.CLOSABLE_NOTE in r.stdout


def test_closable_work_comes_before_text_fixes(tmp_path):
    other = gap("no changelog line", kind="leftover", documented=False)
    _, res, _ = _go(tmp_path, verdict(evidence=["E1"],
                                      gaps=[_gap(documented=False), other]))
    assert res["blockers"] == ["closable_gap", "undocumented_gaps"]
    assert res["next_step"]["missing"] == "1 gap the session can close now is still open."
    assert res["also_open"][0] == "1 gap is not written down where the reviewer will see it."


def test_after_one_attempt_the_written_gap_no_longer_blocks(tmp_path):
    _, first, out = _go(tmp_path, verdict(evidence=["E1"], gaps=[_gap()]))
    prev = tmp_path / "prev.json"
    prev.write_text(out.read_text())
    reworded = _gap("the export has never run on a real table yet")
    r, res, _ = _go(tmp_path, verdict(evidence=["E1"], gaps=[reworded]),
                    ["--previous", prev])
    assert res["blockers"] == [] and res["status"] == "ready", res["blockers"]
    _, res, _ = _go(tmp_path, verdict(evidence=["E1"], gaps=[dict(reworded, documented=False)]),
                    ["--previous", prev])
    assert res["blockers"] == ["undocumented_gaps"]


def _review(text, **over):
    g = gap(text, kind="review")
    g.update(closable="now", how="run an independent review of it")
    g.update(over)
    return g


def _sent(tmp_path, rows):
    prev = tmp_path / "prev.json"
    prev.write_text(json.dumps({"sent_back_gaps": rows}))
    return ["--previous", prev]


FIRST = {"id": "g-1", "kind": "review", "text": "commit aaa1111 had no review", "round": 1}
SECOND = {"id": "g-2", "kind": "review", "text": "nobody checked bbb2222 afterwards",
          "round": 2}
THIRD = "the scorer edit in ccc3333 was looked at by its author only"


def test_after_two_send_backs_for_review_a_new_review_gap_is_not_work(tmp_path):
    r, res, _ = _go(tmp_path, verdict(evidence=["E1"], gaps=[_review(THIRD)]),
                    _sent(tmp_path, [FIRST, SECOND]))
    assert res["status"] == "ready" and res["blockers"] == [] and res["closable_gaps"] == []
    o = next(o for o in res["overrides"] if o["rule"] == "review_rounds_spent")
    assert o["detail"] == ("the session was sent back for review work 2 times; %s only "
                           "has to be written down" % res["gaps"][0]["id"])
    _, res, _ = _go(tmp_path, verdict(evidence=["E1"], gaps=[_review(THIRD, documented=False)]),
                    _sent(tmp_path, [FIRST, SECOND]))
    assert res["blockers"] == ["undocumented_gaps"] and res["text_only"] is True


def test_one_send_back_for_review_leaves_a_new_review_gap_as_work(tmp_path):
    _, res, _ = _go(tmp_path, verdict(evidence=["E1"], gaps=[_review(THIRD)]),
                    _sent(tmp_path, [FIRST, dict(SECOND, round=1)]))
    assert res["blockers"] == ["closable_gap"]
    assert not any(o["rule"] == "review_rounds_spent" for o in res["overrides"])


def test_review_send_backs_leave_other_work_alone(tmp_path):
    _, res, _ = _go(tmp_path, verdict(evidence=["E1"], gaps=[_gap(), _review(THIRD)]),
                    _sent(tmp_path, [FIRST, SECOND]))
    assert res["blockers"] == ["closable_gap"]
    assert [g["text"] for g in res["closable_gaps"]] == ["the export never ran on a real table"]


def test_a_review_gap_that_defeats_the_claim_still_blocks(tmp_path):
    _, res, _ = _go(tmp_path, verdict(evidence=["E1"], gaps=[_review(THIRD, defeats_claim=True)]),
                    _sent(tmp_path, [FIRST, SECOND]))
    assert res["blockers"] == ["defeating_gap"]


def test_sent_gaps_with_no_round_count_as_one_send_back():
    old = [{"kind": "review", "text": "a"}, {"kind": "review", "text": "b"}]
    assert rc.review_rounds(old) == 1
    assert rc.review_rounds(old + [dict(SECOND)]) == 2
    assert rc.review_rounds([{"kind": "proof", "text": "c", "round": 1},
                             {"kind": "proof", "text": "d", "round": 2}]) == 0


def test_a_not_now_gap_keeps_todays_rules(tmp_path):
    g = _gap(closable="not_now", how="", why_not="needs production access")
    r, res, _ = _go(tmp_path, verdict(evidence=["E1"], gaps=[g]))
    assert r.returncode == 0 and res["blockers"] == []
    _, res, _ = _go(tmp_path, verdict(evidence=["E1"], gaps=[dict(g, documented=False)]))
    assert res["blockers"] == ["undocumented_gaps"] and res["text_only"] is True


def test_a_missing_closable_reads_as_not_now():
    v = rc.normalize_verdict(verdict(gaps=[gap("x", documented=True)]))
    assert v["gaps"][0]["closable"] == "not_now"


def test_matching_across_runs():
    a = {"id": "g-1", "kind": "proof", "text": "the export never ran on a real table"}
    assert rc._same_gap(a, {"id": "g-2", "kind": "proof",
                            "text": "export has not run against a real table"})
    assert rc._same_gap(a, {"id": "g-1", "kind": "fit", "text": "something else"})
    assert not rc._same_gap(a, {"id": "g-3", "kind": "fit",
                                "text": "the export never ran on a real table"})
    assert not rc._same_gap(a, {"id": "g-4", "kind": "proof", "text": "a slow import"})


def test_a_previous_file_that_cannot_be_read_is_an_error(tmp_path):
    r, res, _ = _go(tmp_path, verdict(evidence=["E1"]), ["--previous", tmp_path / "nope.json"])
    assert r.returncode == 2 and "cannot read --previous" in res["error"]


def test_the_prompt_asks_whether_a_gap_can_be_closed_now():
    assert ("  closable: now when the session can close the gap with the access the record "
            "shows it has: run the real thing, fix the code, finish the leftover, answer or "
            "fix the review finding. Give how: one line, the concrete work. not_now when it "
            "needs something the session doesn't have (access, a person's decision, another "
            "team's change), or it lies outside the stated intent's scope. Give why_not: one "
            "line.\n") in rc.READY_PROMPT


def test_closable_work_replaces_the_judges_text_step(tmp_path):
    step = {"missing": "a changelog line", "action": "add it", "done_when": "it's there"}
    _, res, _ = _go(tmp_path, verdict(status="not_yet", next_step=step, evidence=["E1"],
                                      gaps=[_gap()]))
    assert res["next_step"]["missing"] == "1 gap the session can close now is still open."
    assert res["next_step_by_code"] is True
    assert "closable_first" in [o["rule"] for o in res["overrides"]]
