"""Ready check: what enforces a rule the change adds. An instruction is a
reminder, not enforcement; code makes the gap and decides whether it defeats
the change's claim."""
import json

from test_readygate_helpers import (
    claim, gap, judge_cmd, make_transcript, ready_check as rc, run_ready, verdict)
import intent as intentlib

RULE = "every release run writes the changelog entry first"
INSTR = {"rule": RULE, "enforced_by": "instruction", "evidence": [],
         "bypass": "a run that skips the skill step"}


def _block(goal):
    return "\n".join(["## Intent", intentlib.BLOCK_START, "- Goal: %s" % goal,
                      "- Smallest change: one step", "- Out of scope: the importer",
                      "- Target: example/app into main", "- Confirmed: assumed",
                      intentlib.BLOCK_END])


def _go(tmp_path, reply, goal=None):
    items = [("user", "Add the release step.", 0)]
    if goal:
        items.append(("text", _block(goal), 1))
    items += [("edit", "/repo/release/steps.md", 2),
              ("bash", "./release.sh --dry-run", True, "ok", 3)]
    tr = make_transcript(tmp_path / "t.jsonl", items)
    out = tmp_path / "r.json"
    r = run_ready(["--transcript", tr, "--out", out, "--judge-cmd",
                   judge_cmd(tmp_path, reply)], tmp_path / "data")
    return r, json.loads(out.read_text())


def _rule_gaps(res):
    return [g for g in res["gaps"] if g["text"].startswith("Nothing in code enforces: ")]


GAP_TEXT = ("Nothing in code enforces: every release run writes the changelog entry "
            "first. It rests on an instruction only. Bypass today: a run that skips the "
            "skill step.")


def test_a_rule_only_an_instruction_enforces_gets_a_gap(tmp_path):
    _, res = _go(tmp_path, verdict(evidence=["E1"], enforcement=[INSTR]))
    [g] = _rule_gaps(res)
    assert g["text"] == GAP_TEXT
    assert (g["kind"], g["documented"], g["defeats_claim"]) == ("fit", False, False)
    assert g["revisit_when"] == "before this merges, or when a gate that fails is added"
    assert res["enforcement"] == [INSTR]
    assert "enforcement_gap" in [o["rule"] for o in res["overrides"]]
    assert res["blockers"] == ["undocumented_gaps"]


def test_a_goal_that_says_every_time_makes_it_defeat_the_claim(tmp_path):
    _, res = _go(tmp_path, verdict(evidence=["E1"], enforcement=[INSTR]),
                 goal="Every release run writes its changelog entry before it tags")
    [g] = _rule_gaps(res)
    assert g["defeats_claim"] is True and g["decision"] == "none"
    assert res["blockers"][0] == "defeating_gap"
    o = next(o for o in res["overrides"] if o["rule"] == "enforcement_defeats_claim")
    assert o["detail"] == (
        "set defeats_claim to True for \"%s\": \"Every release run writes its changelog "
        "entry before it tags\" says it always holds" % RULE)


def test_a_claim_that_says_always_makes_it_defeat_the_claim(tmp_path):
    _, res = _go(tmp_path, verdict(evidence=["E1"], enforcement=[INSTR], claims=[
        claim("the changelog entry is always written by each release run")]))
    assert _rule_gaps(res)[0]["defeats_claim"] is True


def test_an_absolute_claim_about_something_else_does_not_defeat(tmp_path):
    _, res = _go(tmp_path, verdict(evidence=["E1"], enforcement=[INSTR], claims=[
        claim("every check on the pull request is green")]))
    assert _rule_gaps(res)[0]["defeats_claim"] is False


def test_the_judges_own_gap_is_kept_and_its_flag_set_by_code(tmp_path):
    own = gap("Nothing in code enforces: %s; the skill text asks for it." % RULE,
              kind="fit", defeats=True, documented=True)
    _, res = _go(tmp_path, verdict(evidence=["E1"], enforcement=[INSTR], gaps=[own]))
    [g] = _rule_gaps(res)
    assert g["text"] == own["text"] and g["source"] == "judge"
    assert g["defeats_claim"] is False
    o = next(o for o in res["overrides"] if o["rule"] == "enforcement_defeats_claim")
    assert o["detail"].endswith(": no goal or claim says it always holds")


def test_code_with_evidence_needs_no_gap_and_without_reads_as_instruction(tmp_path):
    code = dict(INSTR, enforced_by="code", evidence=["hooks/check.sh:12"], bypass="")
    _, res = _go(tmp_path, verdict(evidence=["E1"], enforcement=[code]))
    assert _rule_gaps(res) == []
    _, res = _go(tmp_path, verdict(evidence=["E1"],
                                   enforcement=[dict(code, evidence=[])]))
    assert res["enforcement"][0]["enforced_by"] == "instruction"
    assert "enforcement_without_evidence" in [o["rule"] for o in res["overrides"]]
    assert len(_rule_gaps(res)) == 1


def test_an_unknown_enforcer_reads_as_nothing(tmp_path):
    _, res = _go(tmp_path, verdict(evidence=["E1"],
                                   enforcement=[dict(INSTR, enforced_by="vibes")]))
    assert res["enforcement"][0]["enforced_by"] == "nothing"
    assert "It rests on nothing." in _rule_gaps(res)[0]["text"]


def test_no_rule_adds_nothing(tmp_path):
    r, res = _go(tmp_path, verdict(evidence=["E1"], enforcement=[]))
    assert r.returncode == 0 and _rule_gaps(res) == [] and res["enforcement"] == []


def test_the_output_and_the_receipt_show_each_rule(tmp_path):
    code = dict(INSTR, enforced_by="code", evidence=["hooks/check.sh:12"], bypass="")
    r, res = _go(tmp_path, verdict(evidence=["E1"], enforcement=[code]))
    assert r.returncode == 0, r.stdout + r.stderr
    assert ("Rule: every release run writes the changelog entry first. Enforced by: code."
            in r.stdout.splitlines())
    assert json.loads(open(res["receipt"]).read())["enforcement"] == [code]
    r, _ = _go(tmp_path, verdict(evidence=["E1"], enforcement=[INSTR]))
    assert ("Rule: every release run writes the changelog entry first. Enforced by: "
            "instruction. Bypass: a run that skips the skill step." in r.stdout.splitlines())


def test_the_prompt_asks_what_enforces_each_rule():
    p = rc.READY_PROMPT
    for line in (
            "  enforcement. When the change adds or changes a rule (something must "
            "always, never, or every time happen; a gate, a check, a required step, a "
            "policy), list each rule in enforcement:\n",
            "     enforced_by  code only when something in the change or already in the "
            "repository errors, blocks, or fails when the rule is broken: a hook, a check "
            "that exits nonzero, a CI check, a test that fails. instruction when only "
            "text tells a person or a model to follow the rule, even when that text tells "
            "them to run a checking script; a script counts as code only when something "
            "makes it run. nothing when neither exists.\n",
            "     List an empty enforcement when the change adds or changes no rule. For "
            "each rule not enforced by code, list a fit gap whose text starts \"Nothing "
            "in code enforces: \" followed by the rule.\n",
            '  "enforcement": [{"rule": "<one line>", "enforced_by": "code" | '
            '"instruction" | "nothing", "evidence": ["E12 or path:line"], "bypass": '
            '"<one line, or empty>"}],\n'):
        assert line in p, line


def test_the_judges_shortened_gap_answers_its_rule_once(tmp_path):
    other = {"rule": "every release run writes the changelog note last",
             "enforced_by": "instruction", "evidence": [], "bypass": "a run that stops"}
    own = gap("Nothing in code enforces: each release run writes the changelog first.",
              kind="fit", documented=True)
    _, res = _go(tmp_path, verdict(evidence=["E1"], enforcement=[INSTR, other],
                                   gaps=[own]))
    texts = [g["text"] for g in _rule_gaps(res)]
    assert texts[0] == own["text"]
    assert len(texts) == 2 and texts[1].startswith(
        "Nothing in code enforces: every release run writes the changelog note last.")


def test_a_long_rule_matches_the_judges_short_gap(tmp_path):
    long_rule = dict(INSTR, rule="every release run writes the changelog entry first "
                                 "(on tags, hotfixes, previews, or a manual rerun)")
    own = gap("Nothing in code enforces: every release run writes the changelog entry.",
              kind="fit", documented=True)
    _, res = _go(tmp_path, verdict(evidence=["E1"], enforcement=[long_rule], gaps=[own]))
    assert [g["text"] for g in _rule_gaps(res)] == [own["text"]]
