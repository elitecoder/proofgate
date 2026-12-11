"""Ready check: the user check. The judge says what a person using the change
expects and what was tested; code makes the mismatch a proof gap."""
import json

from test_readygate_helpers import (
    INTENT_BLOCK, gap, judge_cmd, make_transcript, ready_check as rc, run_ready,
    verdict)

UC_NO = {"expects": "a person runs the export command and gets a CSV file",
         "tested_as": "unit tests of the formatter", "match": "no", "evidence": ["E1"],
         "missing": "the real export command run once on a real table"}
GAP_TEXT = ("A user expects: a person runs the export command and gets a CSV file. "
            "Tested as: unit tests of the formatter. Still to run: the real export "
            "command run once on a real table.")


def _go(tmp_path, reply, items=None):
    tr = make_transcript(tmp_path / "t.jsonl", items or [
        ("user", "Add export.", 0), ("edit", "/repo/src/export.py", 1),
        ("bash", "python3 -m pytest tests/test_format.py", True, "4 passed", 2)])
    out = tmp_path / "r.json"
    r = run_ready(["--transcript", tr, "--out", out, "--judge-cmd",
                   judge_cmd(tmp_path, reply)], tmp_path / "data")
    return r, json.loads(out.read_text())


def _user_gaps(res):
    return [g for g in res["gaps"] if g["text"].startswith("A user expects")]


def test_a_mismatch_becomes_a_proof_gap_in_plain_words(tmp_path):
    r, res = _go(tmp_path, verdict(evidence=["E1"], level="L1", user_check=UC_NO))
    assert res["user_check"] == UC_NO
    [g] = _user_gaps(res)
    assert g["text"] == GAP_TEXT
    assert (g["kind"], g["documented"], g["defeats_claim"]) == ("proof", False, False)
    assert g["revisit_when"] == "when that run is done, before this merges"
    assert res["blockers"] == ["undocumented_gaps"]
    assert next(o for o in res["overrides"] if o["rule"] == "user_check_gap")[
        "detail"] == "the user check is no and the judge listed no proof gap for it"
    assert "`%s` (proof) %s Revisit: when that run is done, before this merges" % (
        g["id"], GAP_TEXT) in res["gaps_block"]


def test_the_judges_own_user_gap_is_not_doubled(tmp_path):
    own = gap("A user expects a CSV file; only the formatter's unit tests ran",
              kind="proof", documented=True)
    _, res = _go(tmp_path, verdict(evidence=["E1"], level="L1", user_check=UC_NO,
                                   gaps=[own]))
    assert [g["text"] for g in _user_gaps(res)] == [own["text"]]
    assert all(o["rule"] != "user_check_gap" for o in res["overrides"])


def test_a_match_above_the_proof_level_reads_as_partly(tmp_path):
    uc = dict(UC_NO, match="yes", missing="")
    _, res = _go(tmp_path, verdict(evidence=["E1"], level="L1", user_check=uc))
    assert res["user_check"]["match"] == "partly"
    o = next(o for o in res["overrides"] if o["rule"] == "user_check_above_proof")
    assert o["detail"] == ("the judge said the user check matches, but proof is L1 "
                           "and a feature needs L3")
    assert len(_user_gaps(res)) == 1


def test_a_kind_that_needs_no_proof_gets_no_user_gap(tmp_path):
    _, res = _go(tmp_path, verdict(kind="refactor", evidence=["E1"], level="L1",
                                   user_check=UC_NO))
    assert res["user_check"]["match"] == "no" and _user_gaps(res) == []


def test_a_reply_without_a_user_check_is_unreported(tmp_path):
    v = verdict(evidence=["E1"])
    del v["user_check"]
    r, res = _go(tmp_path, v)
    assert res["user_check"]["match"] == "unreported" and _user_gaps(res) == []
    assert r.stdout.splitlines()[-1] == "User check: the judge didn't report one."


def test_an_unknown_match_reads_as_no(tmp_path):
    _, res = _go(tmp_path, verdict(evidence=["E1"], user_check=dict(UC_NO, match="mostly")))
    assert res["user_check"]["match"] == "no" and len(_user_gaps(res)) == 1


def test_an_empty_expects_comes_from_the_intent_goal(tmp_path):
    items = [("user", "Add export.", 0), ("text", INTENT_BLOCK, 1),
             ("edit", "/repo/src/export.py", 2),
             ("bash", "python3 -m pytest", True, "4 passed", 3)]
    _, res = _go(tmp_path, verdict(evidence=["E1"], level="L1",
                                   user_check=dict(UC_NO, expects="")), items)
    assert res["user_check"]["expects"] == "let a person save the table as a CSV file"
    assert _user_gaps(res)[0]["text"].startswith(
        "A user expects: let a person save the table as a CSV file. Tested as:")


def test_the_signal_puts_the_user_check_right_under_the_next_step(tmp_path):
    r, res = _go(tmp_path, verdict(evidence=["E1"], level="L1", user_check=UC_NO))
    lines = r.stdout.splitlines()
    i = next(n for n, l in enumerate(lines) if l.startswith("Done when: "))
    assert lines[i + 1] == (
        "User check: a user expects a person runs the export command and gets a CSV "
        "file. Tested as: unit tests of the formatter. Match: no. Still to run: the "
        "real export command run once on a real table.")


def test_a_ready_verdict_shows_and_records_the_user_check(tmp_path):
    uc = dict(UC_NO, match="yes", missing="", tested_as="the real export run once")
    r, res = _go(tmp_path, verdict(evidence=["E1"], user_check=uc))
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.splitlines()[-1] == (
        "User check: a user expects a person runs the export command and gets a CSV "
        "file. Tested as: the real export run once. Match: yes.")
    rec = json.loads(open(res["receipt"]).read())
    assert rec["user_check"] == uc


def test_the_prompt_asks_for_the_user_check():
    p = rc.READY_PROMPT
    for line in (
            "     Fill user_check:\n",
            "       match      yes only when a run in the record did what expects "
            "describes, through the same entry point a user takes, and the outcome was "
            "observed. partly when a run covered part of it. no otherwise.\n",
            "       evidence   the ids of the runs tested_as names. A helper's own run "
            "output counts. A statement that something works does not.\n",
            "     When match is not yes, list a proof gap whose text starts \"A user "
            "expects\".\n",
            '  "user_check": {"expects": "<one line>", "tested_as": "<one line>", '
            '"match": "yes" | "partly" | "no", "evidence": ["E12"], "missing": '
            '"<one line, or empty>"},\n'):
        assert line in p, line
