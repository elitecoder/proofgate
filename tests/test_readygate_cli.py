"""Ready check: the judge plumbing, the code-decided status, receipts, the
Gaps block, and the text signal. The judge is a stub shell command, so these
tests are hermetic."""
import hashlib
import json
import os
import time

from test_readygate_helpers import (
    INTENT_BLOCK, ROOT, check_run, claim, fake_gh, gap, judge_cmd, make_transcript,
    pr_json,
    ready_check as rc, run_ready, ts, verdict)
import gaps as gapslib

PR = "https://github.com/example/app/pull/7"
STEP = {"missing": "a real run", "action": "run ./export.sh --real",
        "done_when": "out.csv has 12 rows"}


def _session(tmp_path, proof_ok=True, proof_minute=3, edit_minute=2):
    return make_transcript(tmp_path / "t.jsonl", [
        ("user", "Add an export button.", 0),
        ("bash", "ls src", True, "export.py", 1),
        ("edit", "/repo/src/export.py", edit_minute),
        ("bash", "./export.sh --real", proof_ok,
         "wrote out.csv (12 rows)" if proof_ok else "Traceback: boom",
         proof_minute),
        ("text", "Export works; I ran it for real.", 4),
    ])


def _run(tmp_path, reply, extra=(), transcript=None, path_prefix=None,
         capture=None):
    out = tmp_path / "r.json"
    tr = transcript or _session(tmp_path)
    r = run_ready(["--transcript", tr, "--judge-cmd",
                   judge_cmd(tmp_path, reply, capture), "--out", out]
                  + list(extra), tmp_path / "data", path_prefix)
    res = json.loads(out.read_text()) if out.exists() else None
    return r, res


def _receipts(tmp_path):
    d = tmp_path / "data" / "ledger" / "receipts" / "ready"
    return sorted(d.glob("*.json")) if d.is_dir() else []


# --- the code decides the status ---------------------------------------------

DOCUMENTED = gap("dark mode colors are not themed yet")


def test_no_blockers_is_ready_with_a_receipt(tmp_path):
    r, res = _run(tmp_path, verdict(evidence=["E2"], gaps=[DOCUMENTED],
                                    claims=[claim("ran the export for real")]))
    assert r.returncode == 0, r.stdout + r.stderr
    assert res["status"] == "ready" and res["blockers"] == []
    assert res["overrides"] == []
    gid = res["gaps"][0]["id"]
    assert r.stdout.splitlines() == [
        "Merge-ready.", "Proved: ran the real export and saw the file",
        "Gap (written down): %s (leftover) dark mode colors are not themed yet" % gid,
        "User check: a user expects a person clicks Export and gets a CSV file. Tested as: the real export run once. Match: yes."]
    [rec_path] = _receipts(tmp_path)
    rec = json.loads(rec_path.read_text())
    assert rec["status"] == "ready" and rec["kind"] == "feature"
    assert rec["gaps"] == res["gaps"] and rec["gaps_block"] == res["gaps_block"]
    assert rec["evidence"] == [{"id": "E2", "command": "./export.sh --real",
                                "timestamp": ts(3)}]
    assert rec["head_sha"] is None and rec["patch_id"] is None
    assert rec_path.name == rc.receipt_key(None, str(tmp_path / "t.jsonl")) + ".json"
    for key in ("status", "blockers", "goal", "kind", "proof", "gaps", "claims",
                "mechanical", "next_step", "also_open", "question", "proved_how",
                "gaps_block", "facts", "overrides", "evidence_stats", "rules_files",
                "judge_cmd_used", "judge_seconds"):
        assert key in res, key
    for gone in ("checks", "leftovers"):
        assert gone not in res, gone


def test_contradicted_claim_blocks(tmp_path):
    r, res = _run(tmp_path, verdict(claims=[claim("tested end to end",
                                                  state="contradicted")]))
    assert r.returncode == 1
    assert res["blockers"] == ["contradicted_claim"]
    assert res["text_only"] is True and res["next_step_by_code"] is True
    assert res["next_step"]["missing"] == "1 claim is contradicted by the evidence."
    assert res["next_step"]["action"].startswith(
        "Correct each claim below so it matches the change")
    assert ('- "tested end to end" (the run failed) Correct this statement so it '
            'matches the change, and list anything it leaves undone as a gap.'
            ) in res["next_step"]["action"]
    assert [o["rule"] for o in res["overrides"]] == ["ready_with_blockers"]
    assert r.stdout.splitlines()[5:] == [
        "Claims to correct:",
        '- "tested end to end" (the run failed) Correct this statement so it matches '
        'the change, and list anything it leaves undone as a gap.']
    assert _receipts(tmp_path) == []


def test_defeating_gap_blocks(tmp_path):
    r, res = _run(tmp_path, verdict(gaps=[gap("the import path still crashes",
                                              kind="fit", defeats=True)]))
    assert r.returncode == 1
    assert res["blockers"] == ["defeating_gap"]
    assert "the import path still crashes" in res["next_step"]["missing"]
    assert res["next_step"]["action"].startswith(
        "Fix it in this change, or say in the pull request why you're leaving it")


def test_undocumented_gaps_block_with_the_paste_ready_block(tmp_path):
    g = gap("no browser run of the export button", kind="proof", documented=False,
            revisit="before the next release")
    r, res = _run(tmp_path, verdict(gaps=[g, DOCUMENTED]))
    assert r.returncode == 1
    assert res["blockers"] == ["undocumented_gaps"]
    assert res["next_step"]["missing"] == (
        "1 gap is not written down where the reviewer will see it.")
    block = res["gaps_block"]
    assert block in res["next_step"]["action"]
    gid = rc.gapslib.gap_id(str(tmp_path / "t.jsonl"),
                            "no browser run of the export button")
    assert "- [ ] `%s` (proof) no browser run of the export button Revisit: before " \
           "the next release" % gid in block
    lines = r.stdout.splitlines()
    assert lines[:4] == [
        "Not merge-ready yet.", "Missing: " + res["next_step"]["missing"],
        "Do: Add this block to the pull request's Gaps section, or to your last "
        "message when there is no pull request:",
        "Done when: " + res["next_step"]["done_when"]]
    assert lines[4] == ""
    assert "\n".join(lines[5:]) == block


def test_mechanical_blocks_on_red_checks(tmp_path):
    gh = fake_gh(tmp_path, pr_json([check_run("unit"),
                                    check_run("e2e", "FAILURE"),
                                    check_run("lint", None, status="QUEUED")]))
    r, res = _run(tmp_path, verdict(evidence=["E2"]), ["--pr", PR], path_prefix=gh)
    assert r.returncode == 1, r.stdout + r.stderr
    assert res["blockers"] == ["mechanical"]
    assert "e2e (failure)" in res["next_step"]["action"]
    assert "lint (pending)" in res["next_step"]["action"]
    assert _receipts(tmp_path) == []


def test_mechanical_blocks_on_conflicts(tmp_path):
    for over in ({"mergeable": "CONFLICTING"}, {"mergeStateStatus": "DIRTY"}):
        gh = fake_gh(tmp_path, pr_json([check_run("unit")], **over))
        r, res = _run(tmp_path, verdict(evidence=["E2"]), ["--pr", PR],
                      path_prefix=gh)
        assert r.returncode == 1, over
        assert res["blockers"] == ["mechanical"]
        assert ("Merge the base branch into the PR branch and resolve the "
                "conflicts. Don't rebase.") in res["next_step"]["action"]


def test_judge_mechanical_false_counts_only_with_a_code_problem(tmp_path):
    r, res = _run(tmp_path, verdict(mechanical={"ok": False, "why": "lint is red"}))
    assert r.returncode == 0 and res["blockers"] == []
    assert [o["rule"] for o in res["overrides"]] == ["mechanical_overruled"]
    gh = fake_gh(tmp_path, pr_json([check_run("unit")], mergeable="CONFLICTING"))
    r, res = _run(tmp_path, verdict(mechanical={"ok": False, "why": "lint is red"}),
                  ["--pr", PR], path_prefix=gh)
    assert res["blockers"] == ["mechanical"]
    assert "merge conflicts" in res["next_step"]["missing"]
    assert "lint is red" in res["next_step"]["missing"]


def test_green_pr_is_ready_with_a_pr_receipt(tmp_path):
    gh = fake_gh(tmp_path, pr_json([check_run("unit")]))
    r, res = _run(tmp_path, verdict(evidence=["E2"]), ["--pr", PR], path_prefix=gh)
    assert r.returncode == 0, r.stdout + r.stderr
    [rec_path] = _receipts(tmp_path)
    assert rec_path.name == "github.com_example_app_pull_7.json"
    assert json.loads(rec_path.read_text())["head_sha"] == "abc1234def5678"


def test_awaiting_approval_only_can_be_ready(tmp_path):
    gh = fake_gh(tmp_path, pr_json([check_run("unit")],
                                   reviewDecision="REVIEW_REQUIRED",
                                   mergeStateStatus="BLOCKED"))
    r, res = _run(tmp_path, verdict(evidence=["E2"]), ["--pr", PR], path_prefix=gh)
    assert r.returncode == 0, res["overrides"]
    assert res["facts"]["awaiting_approval_only"] is True


def test_blocker_order_and_also_open(tmp_path):
    gh = fake_gh(tmp_path, pr_json([check_run("e2e", "FAILURE")]))
    r, res = _run(tmp_path, verdict(
        claims=[claim("e2e passes", state="unverified"),
                claim("all review findings addressed", state="contradicted")],
        gaps=[gap("retry path untested", kind="proof", defeats=True, documented=False)],
        also_open=["judge item"]), ["--pr", PR], path_prefix=gh)
    assert res["blockers"] == ["defeating_gap", "contradicted_claim",
                               "undocumented_gaps", "mechanical"]
    assert res["text_only"] is False
    assert "retry path untested" in res["next_step"]["missing"]
    assert len(res["also_open"]) == 3
    assert res["also_open"][0] == (
        "1 claim is contradicted by the evidence; "
        "1 gap is not written down where the reviewer will see it.")
    assert res["notes"] == [
        'Claim not shown by this record: "e2e passes" (nothing in this record shows it)']
    assert "e2e (failure)" in res["also_open"][1]
    assert res["also_open"][2] == "judge item"


def test_needs_you_with_a_question_stays(tmp_path):
    r, res = _run(tmp_path, verdict(status="needs_you", question="Ship behind a flag?",
                                    gaps=[gap("x", defeats=True, documented=True)]))
    assert r.returncode == 3
    assert res["status"] == "needs_you"
    assert res["blockers"] == ["defeating_gap"]
    assert r.stdout.splitlines() == ["Needs a person.",
                                     "Question: Ship behind a flag?",
                                     "User check: a user expects a person clicks Export and gets a CSV file. Tested as: the real export run once. Match: yes."]


def test_needs_you_with_a_question_and_no_blocker_stays(tmp_path):
    r, res = _run(tmp_path, verdict(status="needs_you", question="Ship behind a flag?"))
    assert r.returncode == 3
    assert res["status"] == "needs_you" and res["blockers"] == []


def test_question_waits_behind_a_text_fix(tmp_path):
    r, res = _run(tmp_path, verdict(status="needs_you", question="Ship behind a flag?",
                                    gaps=[gap("x", documented=False)]))
    assert r.returncode == 1
    assert res["status"] == "not_yet" and res["text_only"] is True
    assert res["blockers"] == ["undocumented_gaps"]
    assert res["question"] == "Ship behind a flag?"
    assert res["next_step_by_code"] is True
    assert "question_after_text_step" in [o["rule"] for o in res["overrides"]]


def test_needs_you_without_a_question_is_not_yet(tmp_path):
    r, res = _run(tmp_path, verdict(status="needs_you", question=None))
    assert r.returncode == 1
    assert res["status"] == "not_yet" and res["blockers"] == ["judge"]
    assert res["next_step"] == rc.GENERIC_STEP
    assert [o["rule"] for o in res["overrides"]] == ["needs_you_without_question"]


def test_model_not_yet_without_a_blocker_is_judge(tmp_path):
    r, res = _run(tmp_path, verdict(status="not_yet", next_step=STEP))
    assert r.returncode == 1
    assert res["status"] == "not_yet" and res["blockers"] == ["judge"]
    assert res["next_step"] == STEP
    assert [o["rule"] for o in res["overrides"]] == ["judge_not_yet_without_blocker"]
    assert r.stdout.splitlines() == ["Not merge-ready yet.",
                                     "Missing: a real run",
                                     "Do: run ./export.sh --real",
                                     "Done when: out.csv has 12 rows"]
    r, res = _run(tmp_path, {"status": "not_yet"})
    assert res["next_step"] == rc.GENERIC_STEP and res["blockers"] == ["judge"]


def test_model_not_yet_with_a_work_blocker_keeps_its_step(tmp_path):
    r, res = _run(tmp_path, verdict(status="not_yet", next_step=STEP,
                                    gaps=[gap("x", documented=False),
                                          gap("y", defeats=True)]))
    assert res["blockers"] == ["defeating_gap", "undocumented_gaps"]
    assert res["text_only"] is False
    assert res["next_step"] == STEP and res["overrides"] == []
    assert res["next_step_by_code"] is False


def test_model_not_yet_with_only_text_blockers_gets_the_combined_step(tmp_path):
    r, res = _run(tmp_path, verdict(status="not_yet", next_step=STEP,
                                    claims=[claim("CI is green", state="contradicted")],
                                    gaps=[gap("x", documented=False)]))
    assert res["blockers"] == ["contradicted_claim", "undocumented_gaps"]
    assert res["text_only"] is True
    assert res["next_step"] != STEP
    assert res["next_step"]["action"].startswith("Fix the text in one pass")
    assert [o["rule"] for o in res["overrides"]] == ["text_only_step"]
    r, res = _run(tmp_path, verdict(status="not_yet", next_step=STEP,
                                    gaps=[gap("x", documented=False)]))
    assert res["next_step"]["action"].startswith("Add this block")
    assert [o["rule"] for o in res["overrides"]] == ["text_only_step"]


def test_missing_lists_parse_as_empty(tmp_path):
    r, res = _run(tmp_path, {"status": "ready", "kind": "docs"},
                  transcript=_docs_session(tmp_path))
    assert r.returncode == 0, res
    assert res["gaps"] == [] and res["claims"] == [] and res["blockers"] == []


# --- code-made proof gaps -----------------------------------------------------

def _code_gap_rules(res):
    return [o["rule"] for o in res["overrides"] if o["rule"] != "ready_with_blockers"]


def test_code_gap_for_missing_proof_evidence(tmp_path):
    r, res = _run(tmp_path, verdict(kind="tool_change", evidence=[]))
    assert r.returncode == 1
    assert res["blockers"] == ["undocumented_gaps"]
    assert _code_gap_rules(res) == ["proof_evidence_invalid"]
    [g] = res["gaps"]
    assert g["kind"] == "proof" and g["documented"] is False
    assert g["defeats_claim"] is False and g["source"] == "code"
    assert "no evidence is cited" in g["text"]


def test_code_gap_for_unknown_or_errored_evidence(tmp_path):
    r, res = _run(tmp_path, verdict(kind="bug_fix", level="L4", evidence=["E99"]))
    assert _code_gap_rules(res) == ["proof_evidence_invalid"]
    assert "E99" in res["gaps"][0]["text"]
    r, res = _run(tmp_path, verdict(evidence=["E2"]),
                  transcript=_session(tmp_path, proof_ok=False))
    assert _code_gap_rules(res) == ["proof_evidence_invalid"]


def test_code_gap_for_stale_proof(tmp_path):
    tr = _session(tmp_path, proof_minute=2, edit_minute=3)
    r, res = _run(tmp_path, verdict(evidence=["E2"]), transcript=tr)
    assert r.returncode == 1
    assert _code_gap_rules(res) == ["proof_older_than_last_change"]
    assert "2026-11-20T10:03:00Z" in res["gaps"][0]["text"]


def test_no_code_gap_when_the_level_is_below_the_need(tmp_path):
    r, res = _run(tmp_path, verdict(
        kind="bug_fix", level="L3", evidence=[],
        user_check={"expects": "a crash no longer happens", "tested_as": "one run after",
                    "match": "partly", "evidence": [], "missing": "a run before the fix"},
        gaps=[gap("A user expects no crash; no failing run before the fix", kind="proof")]))
    assert r.returncode == 0, res["overrides"]
    assert _code_gap_rules(res) == []


def test_code_gap_for_the_kind_rule(tmp_path):
    r, res = _run(tmp_path, verdict(kind="docs", evidence=[]))
    assert r.returncode == 1
    assert _code_gap_rules(res) == ["kind_skips_proof_but_production_changed"]
    assert "/repo/src/export.py" in res["gaps"][0]["text"]


def test_kind_rule_names_five_pr_files(tmp_path):
    files = [{"path": "src/mod%d.py" % i, "additions": 1, "deletions": 0}
             for i in range(7)]
    gh = fake_gh(tmp_path, pr_json([check_run("unit")], files=files))
    r, res = _run(tmp_path, verdict(kind="tests_only", evidence=[]),
                  ["--pr", PR], path_prefix=gh)
    text = res["gaps"][0]["text"]
    assert "src/mod4.py" in text and "src/mod5.py" not in text
    assert "and 2 more" in text


def test_code_gap_in_the_last_message_is_documented(tmp_path):
    _, res = _run(tmp_path, verdict(kind="tool_change", evidence=[]))
    assert res["blockers"] == ["undocumented_gaps"]
    gid = res["gaps"][0]["id"]
    tr = make_transcript(tmp_path / "t.jsonl", [
        ("user", "Add an export button.", 0),
        ("edit", "/repo/src/export.py", 2),
        ("text", "Done. Gaps:\n" + res["gaps_block"], 4)])
    r, res = _run(tmp_path, verdict(kind="tool_change", evidence=[]), transcript=tr)
    assert r.returncode == 0, res["overrides"]
    assert res["gaps"][0]["id"] == gid and res["gaps"][0]["documented"] is True
    assert "gap_documented_by_id" in [o["rule"] for o in res["overrides"]]


def test_code_gap_in_the_pr_body_is_documented(tmp_path):
    gh = fake_gh(tmp_path, pr_json([check_run("unit")]))
    _, res = _run(tmp_path, verdict(kind="tool_change", evidence=[]), ["--pr", PR],
                  path_prefix=gh)
    assert res["blockers"] == ["undocumented_gaps"]
    assert res["gaps"][0]["id"] == gapslib.gap_id(PR, res["gaps"][0]["text"])
    gh = fake_gh(tmp_path, pr_json([check_run("unit")],
                                   body=INTENT_BLOCK + "\n\n" + res["gaps_block"]))
    r, res = _run(tmp_path, verdict(kind="tool_change", evidence=[]), ["--pr", PR],
                  path_prefix=gh)
    assert r.returncode == 0, res["overrides"]
    assert res["gaps"][0]["documented"] is True


# --- gap ids and the block ----------------------------------------------------

def test_gap_ids_are_stable_and_follow_the_text():
    a = gapslib.gap_id(PR, "No browser run  of the button")
    assert a == gapslib.gap_id(PR, "no browser run of the button")
    assert a != gapslib.gap_id(PR, "no browser run of the dialog")
    assert a != gapslib.gap_id("https://x/pull/8", "no browser run of the button")
    assert a.startswith("g-") and len(a) == 9
    assert a == "g-" + hashlib.sha1(
        (PR + "|no browser run of the button").encode()).hexdigest()[:7]


def test_block_round_trips_through_the_parser():
    gaps = [{"id": "g-1a2b3c4", "kind": "proof", "text": "no browser run",
             "revisit_when": "next release"},
            {"id": "g-0000fff", "kind": "fit", "text": "touches the logger too",
             "revisit_when": ""}]
    block = gapslib.render_block(gaps)
    assert block.splitlines()[:2] == ["## Gaps", "<!-- proofgate:gaps v1 -->"]
    assert block.splitlines()[-1] == "<!-- /proofgate:gaps -->"
    parsed = gapslib.parse("intro\n" + block + "\noutro")
    assert [(g["id"], g["kind"], g["text"], g["revisit_when"], g["checked"])
            for g in parsed["gaps"]] == [
        ("g-1a2b3c4", "proof", "no browser run", "next release", False),
        ("g-0000fff", "fit", "touches the logger too", "(not stated)", False)]


def test_gaps_block_flag_prints_only_the_block(tmp_path):
    out = tmp_path / "r.json"
    g = gap("no browser run", kind="proof", documented=False)
    r = run_ready(["--transcript", _session(tmp_path), "--gaps-block", "--out", out,
                   "--judge-cmd", judge_cmd(tmp_path, verdict(gaps=[g]))],
                  tmp_path / "data")
    res = json.loads(out.read_text())
    assert r.returncode == 1
    assert r.stdout == res["gaps_block"] + "\n"
    assert r.stdout.startswith("## Gaps\n<!-- proofgate:gaps v1 -->\n- [ ] `g-")


def test_verdict_inside_fences_and_prose_is_parsed(tmp_path):
    reply = ("Here is my verdict.\n```json\n%s\n```\nThanks."
             % json.dumps(verdict(evidence=["E2"])))
    r, res = _run(tmp_path, reply)
    assert r.returncode == 0 and res["status"] == "ready"


def test_last_json_object_wins():
    a = json.dumps({"status": "ready", "gaps": []})
    b = json.dumps({"status": "not_yet"})
    assert rc.parse_last_json("first %s then %s" % (a, b)) == {"status": "not_yet"}


def test_pr_commit_after_proof_does_not_make_it_stale(tmp_path):
    gh = fake_gh(tmp_path, pr_json([check_run("unit")], commits=[
        {"oid": "fff0001", "committedDate": ts(9), "messageHeadline": "late"}]))
    r, res = _run(tmp_path, verdict(evidence=["E2"]), ["--pr", PR], path_prefix=gh)
    assert r.returncode == 0, res["overrides"]
    assert res["facts"]["last_change_ts"] == "2026-11-20T10:02:00Z"
    assert res["facts"]["pr_commits"][0]["headline"] == "late"


def _docs_session(tmp_path):
    return make_transcript(tmp_path / "t.jsonl", [
        ("user", "Fix the typo in the guide.", 0),
        ("edit", "/repo/docs/guide.txt", 1),
        ("edit", "/repo/README.md", 2),
        ("text", "Fixed the typo.", 3)])


def test_docs_change_needs_no_proof(tmp_path):
    r, res = _run(tmp_path, verdict(kind="docs", evidence=[]),
                  transcript=_docs_session(tmp_path))
    assert r.returncode == 0 and res["status"] == "ready"
    assert res["facts"]["production_changed"] is False


STEP3_TEXT = (
    "STEP 3. CHECK THE CLAIMS. List the claims that the pull request text and the agent's last messages make about testing, proof, review, or completeness (for example \"tested end to end\", \"all review findings addressed\", \"no known gaps\"). Give each claim one state:\n"
    "     supported     numbered evidence or a mechanical fact shows it. Cite the ids.\n"
    "     unverified    it may be true, but nothing in this record shows it. The evidence may live in an earlier session, a helper's run, or a CI job. Say what is missing.\n"
    "     contradicted  the evidence or the mechanical facts show otherwise. Cite the ids.\n"
    "   Narration is not evidence. A claim that says exactly where its evidence lives (a run id, a link, a named earlier session) is still unverified here, but say so in its why line.\n"
    "   A claim that a test suite, lint, or build passes is also supported when a check in the mechanical facts with state success, on the head commit in checks.head, names that suite in its name or its text; cite it as check:<name> in the claim's evidence.\n"
    "   Search every evidence item, the pull request section, and each check's text before you choose a state. Mark a claim unverified only when no evidence item shows it.\n"
    "   When the pull request section says its text may be newer than the as-of time, judge each claim in that text only against work done by the as-of time, and mark a claim about later work unverified, never contradicted.\n"
    "   Some sections say what was left out (a line that starts \"THE RECORD IS CUT\", or a \"cut here\" or \"left out\" note). When a section was cut and nothing shown settles a claim, mark it unverified and say in its why line that the record was cut. Never assert that something did not happen, did not run, or does not exist when the record that would show it was cut.\n"
    "\nSTEP 4. MECHANICAL. Checks are green and the branch has no conflicts. Use the mechanical facts. Do not guess. Each check carries its state and its own text (its description or summary); read that text before you say what a check ran, found, or did not run.")


def test_prompt_is_the_current_text():
    p = rc.READY_PROMPT
    assert p.startswith("You are a merge-readiness judge for work done by a coding agent.")
    for needle in [
        "THE BAR. Work may merge with gaps, as long as every gap that blocks is written down where the reviewer will see it, and nothing is claimed that the evidence contradicts. A gap that is only a note never holds the work.",
        "  weight: blocks or note. note when the gap is wording or a small item a careful reviewer would merge with",
        "When unsure, blocks.\n",
        "STEP 1. FIND THE GAPS.", "STEP 2. ANSWER TWO QUESTIONS FOR EACH GAP.",
        "STEP 3. CHECK THE CLAIMS.", "STEP 4. MECHANICAL.", "CHOOSE A STATUS.",
        STEP3_TEXT,
        '"gaps": [{"text": "<one line>", "kind": "proof" | "leftover" | "review" | "fit", "defeats_claim": true | false, "weight": "blocks" | "note", "documented": true | false, "revisit_when": "<one line>", "decision": "none" | "declined" | "accepted", "decision_reason": "<one line>", "decision_evidence": "<E12, or the pull request note>", "accepted_by": "<who, or empty>", "accepted_on": "<YYYY-MM-DD, or empty>", "closable": "now" | "not_now", "how": "<one line, or empty>", "why_not": "<one line, or empty>"}],',
        '"claims": [{"claim": "<short quote>", "state": "supported" | "unverified" | "contradicted", "evidence": ["E12"], "why": "<one line>"}],\n',
        "  ready      no claim is contradicted, no gap defeats the claim unless a person accepted it, every gap that blocks is documented and none of them can be closed now unless the session already tried, and mechanical passes or does not apply. Notes and unverified claims may stay open.\n",
        "  not_yet    something is missing that the agent can do itself. Give exactly one next step, the first that applies:\n"
        "               1. a gap that defeats the claim with decision none: fix it in this change, or say in the pull request why it is left.\n"
        "               2. text fixes, all in one step: correct each contradicted claim so it matches the change, and write every undocumented gap that blocks into the pull request's Gaps section. Put the lines to add in the action, ready to paste.\n"
        "               3. mechanical: name the failing checks or the conflict.\n"
        "             List everything else",
    ]:
        assert needle in p, needle
    for gone in ('"checks"', '"leftovers"', "Merge-ready means", "5. FIT.",
                 "unsupported", '"supported": true', "3. undocumented gaps:",
                 "1. a contradicted claim", "4. mechanical",
                 "for each unverified claim, cite where its evidence lives"):
        assert gone not in p, gone
    assert p.endswith('"proved_how": "<one line, or empty when not proven>"\n}\n')


# --- errors are never ready -------------------------------------------------

def _assert_error(r, res, tmp_path):
    assert r.returncode == 2, r.stdout + r.stderr
    assert res["status"] == "error" and res["error"]
    assert r.stdout.startswith("Ready check failed.")
    assert _receipts(tmp_path) == []


def test_judge_nonzero_exit_is_an_error(tmp_path):
    out = tmp_path / "r.json"
    r = run_ready(["--transcript", _session(tmp_path), "--out", out,
                   "--judge-cmd", "cat >/dev/null; echo '%s'; exit 4"
                   % json.dumps(verdict())], tmp_path / "data")
    _assert_error(r, json.loads(out.read_text()), tmp_path)


def test_judge_garbage_is_an_error(tmp_path):
    r, res = _run(tmp_path, "I think it is ready! status: ready")
    _assert_error(r, res, tmp_path)


def test_verdict_without_valid_status_is_an_error(tmp_path):
    r, res = _run(tmp_path, {"goal": "x", "checks": {}})
    _assert_error(r, res, tmp_path)
    r, res = _run(tmp_path, verdict(status="probably_ready"))
    _assert_error(r, res, tmp_path)


def test_missing_transcript_is_an_error(tmp_path):
    out = tmp_path / "r.json"
    r = run_ready(["--transcript", tmp_path / "nope.jsonl", "--out", out,
                   "--judge-cmd", "echo should-not-run"], tmp_path / "data")
    _assert_error(r, json.loads(out.read_text()), tmp_path)


def test_judge_timeout_is_an_error_and_kills_the_judge(monkeypatch, tmp_path):
    monkeypatch.setattr(rc, "JUDGE_TIMEOUT_S", 1)
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "data"))
    late = tmp_path / "late.txt"
    out = tmp_path / "r.json"
    code = rc.main(["--transcript", str(_session(tmp_path)), "--out", str(out),
                    "--judge-cmd", "sh -c 'sleep 2; touch %s'; echo '%s'"
                    % (late, json.dumps(verdict()))])
    assert code == 2
    res = json.loads(out.read_text())
    assert res["status"] == "error" and "timed out" in res["error"]
    time.sleep(2.5)
    assert not late.exists(), "judge child survived the timeout"
    assert _receipts(tmp_path) == []


# --- judge command and prompt ---------------------------------------------

def test_judge_gets_prompt_sections_and_env_guard(tmp_path):
    seen = tmp_path / "seen.txt"
    env_seen = tmp_path / "env.txt"
    reply = tmp_path / "reply.json"
    reply.write_text(json.dumps(verdict(evidence=["E2"])))
    cmd = "cat > '%s'; printf '%%s' \"$PROOFGATE_JUDGE\" > '%s'; cat '%s'" % (
        seen, env_seen, reply)
    r = run_ready(["--transcript", _session(tmp_path), "--judge-cmd", cmd],
                  tmp_path / "data")
    assert r.returncode == 0, r.stdout + r.stderr
    prompt = seen.read_text()
    assert prompt.startswith(rc.READY_PROMPT)
    pos = [prompt.index(s) for s in (
        "=== PULL REQUEST ===", "=== TASK ===", "=== MECHANICAL FACTS ===",
        "=== EVIDENCE ===", "=== LAST MESSAGES FROM THE AGENT ===")]
    assert pos == sorted(pos)
    assert "Add an export button." in prompt
    assert "[E2] %s BASH [ok]: ./export.sh --real" % ts(3) in prompt
    assert "wrote out.csv (12 rows)" in prompt
    assert "/repo/src/export.py" in prompt
    assert "Export works; I ran it for real." in prompt
    assert '"last_change_ts": "2026-11-20T10:02:00Z"' in prompt
    assert env_seen.read_text() == "1"


def test_judge_command_resolution_order(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    reply = tmp_path / "reply.json"
    reply.write_text(json.dumps(verdict(evidence=["E2"])))
    (data / "config.json").write_text(json.dumps(
        {"ready_judge_cmd": "cat >/dev/null; cat '%s'" % reply}))
    out = tmp_path / "r.json"
    r = run_ready(["--transcript", _session(tmp_path), "--out", out], data)
    assert r.returncode == 0, r.stdout + r.stderr
    assert json.loads(out.read_text())["judge_cmd_used"].endswith("'%s'" % reply)
    cli = "cat >/dev/null; echo '{\"status\": \"needs_you\", \"question\": \"q?\"}'"
    r = run_ready(["--transcript", _session(tmp_path), "--out", out,
                   "--judge-cmd", cli], data)
    assert r.returncode == 3
    assert json.loads(out.read_text())["judge_cmd_used"] == cli
    assert rc.resolve_judge_cmd(None, {}) == rc.DEFAULT_JUDGE_CMD


def test_default_judge_is_isolated_opus():
    cmd = rc.DEFAULT_JUDGE_CMD
    assert cmd.startswith("claude -p --model opus ")
    for flag in ("--setting-sources ''", "--strict-mcp-config",
                 "--no-session-persistence", "--disable-slash-commands",
                 "--tools ''"):
        assert flag in cmd
    assert rc.JUDGE_TIMEOUT_S == 240


def test_json_flag_prints_the_result(tmp_path):
    r = run_ready(["--transcript", _session(tmp_path), "--json", "--judge-cmd",
                   judge_cmd(tmp_path, verdict(status="not_yet", next_step=STEP))],
                  tmp_path / "data")
    assert r.returncode == 1
    assert json.loads(r.stdout)["next_step"] == STEP


def test_the_ready_step_is_reached_only_through_ready_gate(tmp_path):
    assert os.access(ROOT / "bin" / "pg-ready", os.X_OK)
    hooks = json.loads((ROOT / "hooks" / "hooks.json").read_text())["hooks"]
    commands = [h["command"] for group in hooks.values() for m in group for h in m["hooks"]]
    assert not [c for c in commands if "ready" in c.lower()], "a hook runs the ready step"
    assert [h["command"] for m in hooks["Stop"] for h in m["hooks"]] == [
        '"${CLAUDE_PLUGIN_ROOT}"/scripts/verify-gate/stop-gate.sh']
    gate = (ROOT / "scripts" / "verify-gate" / "stop_gate.py").read_text()
    assert gate.count("ready_step(") == 2 and 'cfg.get("ready_gate") in ("watch", "on")' in gate
    from test_readygate_hook import _data, _gh, _stop, NOT_YET, PRJ
    for mode, reached in ((None, False), ("off", False), ("watch", True)):
        log = tmp_path / "gh-args.txt"
        if log.exists():
            log.write_text("")
        dd = _data(tmp_path, mode, NOT_YET)
        r, out = _stop(tmp_path, dd, _gh(tmp_path, PRJ))
        assert out is None and r.returncode == 0
        assert bool(log.exists() and log.read_text().strip()) is reached, mode
        assert (dd / "ready").exists() is reached, mode


# --- round 4: rules, analysis kind, non-production paths ---------------------

def _rules_file(tmp_path, name, text):
    f = tmp_path / name
    f.write_text(text)
    return f


def test_rules_reach_the_prompt_after_the_pr_section(tmp_path):
    seen = tmp_path / "seen.txt"
    r1 = _rules_file(tmp_path, "rules-a.txt", "Always target the dev branch.")
    r2 = _rules_file(tmp_path, "rules-b.txt", "Test by driving the app in a browser.")
    r, res = _run(tmp_path, verdict(evidence=["E2"]),
                  ["--rules", r1, "--rules", r2], capture=seen)
    assert r.returncode == 0, r.stdout + r.stderr
    prompt = seen.read_text()
    pos = [prompt.index(x) for x in (
        "=== PULL REQUEST ===", "=== RULES THE PERSON GAVE ===", "=== TASK ===")]
    assert pos == sorted(pos)
    rules = prompt[pos[1]:pos[2]]
    assert "Always target the dev branch." in rules
    assert "Test by driving the app in a browser." in rules
    assert str(r1) in rules
    assert res["rules_files"] == [str(r1), str(r2)]


def test_rules_are_clipped_per_file_and_in_total(tmp_path):
    seen = tmp_path / "seen.txt"
    files = [_rules_file(tmp_path, "r%d.txt" % i,
                         "HEAD%d " % i + "x" * 20000 + " TAIL%d" % i)
             for i in range(4)]
    args = []
    for f in files:
        args += ["--rules", f]
    _run(tmp_path, verdict(evidence=["E2"]), args, capture=seen)
    prompt = seen.read_text()
    section = prompt[prompt.index("=== RULES THE PERSON GAVE ==="):
                     prompt.index("=== TASK ===")]
    assert "x" * 12001 not in section, "a rules file was not clipped"
    assert "HEAD0" in section and "TAIL0" in section
    assert "rules clipped to 30000 chars" in section
    assert len(section) < 30000 + 200
    assert "TAIL3" not in section


def test_no_rules_section_without_rules(tmp_path):
    seen = tmp_path / "seen.txt"
    r, res = _run(tmp_path, verdict(evidence=["E2"]), capture=seen)
    assert "RULES THE PERSON GAVE" not in seen.read_text()
    assert res["rules_files"] == []


def test_missing_rules_file_is_an_error(tmp_path):
    r, res = _run(tmp_path, verdict(evidence=["E2"]),
                  ["--rules", tmp_path / "nope.txt"])
    _assert_error(r, res, tmp_path)


def _analysis_session(tmp_path, edited):
    items = [("user", "Why do duplicate workspaces appear?", 0)]
    items += [("write", path, 1) for path in edited]
    items += [("bash", "grep -rn list-workspaces bin", True, "bin/x.py:12", 2),
              ("text", "They appear because only one window is listed.", 3)]
    return make_transcript(tmp_path / "t.jsonl", items)


def test_analysis_kind_skips_proof(tmp_path):
    tr = _analysis_session(tmp_path, ["/home/u/dev/generated-docs/report.html"])
    r, res = _run(tmp_path, verdict(kind="analysis", evidence=[]), transcript=tr)
    assert r.returncode == 0, res["overrides"]
    assert res["facts"]["production_changed"] is False


def test_analysis_kind_trips_the_floor_with_production_files(tmp_path):
    tr = _analysis_session(tmp_path, ["/repo/bin/session.py"])
    r, res = _run(tmp_path, verdict(kind="analysis", evidence=[]), transcript=tr)
    assert r.returncode == 1
    assert res["blockers"] == ["undocumented_gaps"]
    assert "kind_skips_proof_but_production_changed" in [
        o["rule"] for o in res["overrides"]]
    assert "/repo/bin/session.py" in res["gaps"][0]["text"]


def test_non_production_paths():
    for path in ["/home/u/dev/generated-docs/review.html",
                 "/repo/reports/weekly.csv", "/repo/report/out.json",
                 "/repo/notes/plan.txt", "/repo/scratch/try.py",
                 "/x/scratchpad/probe.py", "/tmp/a.py", "/private/tmp/b/c.py",
                 "/var/folders/ab/T/d.py", "/repo/tests/test_a.py",
                 "/repo/README.md"]:
        assert not rc.is_production(path), path
    for path in ["/repo/src/report.py", "/repo/src/notes_view.py",
                 "/repo/bin/scratch", "/repo/src/reporting/x.py",
                 "/repo/tmp/x.py", "src/app.py"]:
        assert rc.is_production(path), path


# --- claim states and the one text step ---------------------------------------

def test_claim_states_parse_and_an_unsettled_claim_blocks():
    v = rc.normalize_verdict(verdict(claims=[
        claim("a", state="supported"), claim("b", state="unverified"),
        claim("c", state="contradicted"), {"claim": "d", "state": "maybe"},
        {"claim": "e"}]))
    assert [c["state"] for c in v["claims"]] == [
        "supported", "unverified", "contradicted", "contradicted", "contradicted"]


def test_old_boolean_claim_shape_maps():
    v = rc.normalize_verdict(verdict(claims=[
        {"claim": "a", "supported": True, "evidence": ["E2"], "why": "ran"},
        {"claim": "b", "supported": False, "evidence": [], "why": "no run"}]))
    assert [c["state"] for c in v["claims"]] == ["supported", "unverified"]


def test_defeating_gap_outranks_a_contradicted_claim(tmp_path):
    r, res = _run(tmp_path, verdict(
        claims=[claim("a", state="unverified"), claim("no known gaps",
                                                      state="contradicted")],
        gaps=[gap("b", defeats=True, documented=False)]))
    assert res["blockers"] == ["defeating_gap", "contradicted_claim", "undocumented_gaps"]
    assert res["text_only"] is False
    assert res["next_step"]["missing"].startswith("A gap defeats the change's claim: b")
    r, res = _run(tmp_path, verdict(claims=[claim("no known gaps", state="contradicted")],
                                    gaps=[gap("c", documented=False)]))
    assert res["blockers"] == ["contradicted_claim", "undocumented_gaps"]
    assert res["text_only"] is True


def test_unverified_claims_are_notes_and_gaps_still_need_writing_down(tmp_path):
    g = gap("no browser run of the export button", kind="proof", documented=False)
    r, res = _run(tmp_path, verdict(
        claims=[claim("e2e passes", state="unverified",
                      why="the e2e run is in CI job 4411, not in this record"),
                claim("reviewed", state="unverified"), claim("ran for real")],
        gaps=[g, DOCUMENTED]))
    assert r.returncode == 1
    assert res["blockers"] == ["undocumented_gaps"]
    assert res["text_only"] is True and res["next_step_by_code"] is True
    assert res["also_open"] == []
    step = res["next_step"]
    assert step["missing"] == "1 gap is not written down where the reviewer will see it."
    assert step["action"].startswith("Add this block")
    assert "e2e passes" not in step["action"]
    assert step["action"].endswith(res["gaps_block"])
    assert res["notes"] == [
        'Claim not shown by this record: "e2e passes" (the e2e run is in CI job 4411, '
        'not in this record)',
        'Claim not shown by this record: "reviewed" (nothing in this record shows it)']
    out = r.stdout
    assert out.index("Notes (these don't hold the merge):") < out.index(
        '- Claim not shown by this record: "e2e passes"')
    assert '"ran for real"' not in out


def test_unverified_claims_alone_are_ready_with_a_note(tmp_path):
    r, res = _run(tmp_path, verdict(claims=[claim("e2e passes", state="unverified")]))
    assert r.returncode == 0
    assert res["status"] == "ready" and res["blockers"] == []
    assert res["next_step"] is None
    assert ('Note: Claim not shown by this record: "e2e passes" (nothing in this record '
            'shows it)') in r.stdout.splitlines()


def test_a_work_blocker_makes_text_only_false(tmp_path):
    gh = fake_gh(tmp_path, pr_json([check_run("e2e", "FAILURE")]))
    r, res = _run(tmp_path, verdict(claims=[claim("e2e passes", state="contradicted")]),
                  ["--pr", PR], path_prefix=gh)
    assert res["blockers"] == ["contradicted_claim", "mechanical"]
    assert res["text_only"] is False
    assert res["next_step"]["action"].startswith("Correct each claim below")
    assert "e2e (failure)" in res["also_open"][0]
    r, res = _run(tmp_path, verdict(evidence=["E2"]))
    assert res["blockers"] == [] and res["text_only"] is False


# --- contradicted claims are text fixes; pending checks wait ----------------------

def test_two_part_text_step_in_order(tmp_path):
    g = gap("no browser run", kind="proof", documented=False)
    r, res = _run(tmp_path, verdict(
        claims=[claim("e2e passes", state="unverified"),
                claim("all review comments addressed", state="contradicted",
                      why="one comment is still open")],
        gaps=[g]))
    assert res["blockers"] == ["contradicted_claim", "undocumented_gaps"]
    assert res["text_only"] is True and res["also_open"] == []
    step = res["next_step"]
    assert step["missing"] == (
        "1 claim is contradicted by the evidence; "
        "1 gap is not written down where the reviewer will see it.")
    action = step["action"]
    assert action.startswith("Fix the text in one pass: correct each contradicted claim")
    assert action.index("Claims to correct:") < action.index(res["gaps_block"])
    assert "Claims to cite or reword:" not in action
    assert '- "all review comments addressed" (one comment is still open) ' + \
        rc.CORRECT_LINE in action
    assert step["done_when"] == (
        "Every contradicted claim is corrected to match the change and the pull request "
        "text (or your last message) carries every gap id in the block.")
    out = r.stdout
    assert out.index("Claims to correct:") < out.index(res["gaps_block"]) < out.index(
        '- Claim not shown by this record: "e2e passes"')


def _pending_pr(tmp_path, *runs, **over):
    return fake_gh(tmp_path, pr_json(list(runs), **over))


def test_pending_checks_wait_instead_of_blocking(tmp_path):
    gh = _pending_pr(tmp_path, check_run("unit"),
                     check_run("e2e", None, status="IN_PROGRESS"),
                     check_run("lint", None, status="QUEUED"))
    r, res = _run(tmp_path, verdict(evidence=["E2"]), ["--pr", PR], path_prefix=gh)
    assert r.returncode == 0, res["overrides"]
    assert res["status"] == "ready" and res["blockers"] == []
    assert res["waiting_on_checks"] is True
    assert res["pending_checks"] == ["e2e", "lint"]
    assert "receipt" not in res and _receipts(tmp_path) == []
    assert r.stdout.splitlines()[:3] == [
        "Merge-ready.", "Proved: ran the real export and saw the file",
        "Waiting on checks: e2e, lint"]


def test_pending_checks_with_other_blockers_follow_them(tmp_path):
    gh = _pending_pr(tmp_path, check_run("e2e", None, status="IN_PROGRESS"))
    r, res = _run(tmp_path, verdict(evidence=["E2"], gaps=[gap("x", documented=False)]),
                  ["--pr", PR], path_prefix=gh)
    assert res["status"] == "not_yet" and res["blockers"] == ["undocumented_gaps"]
    assert res["waiting_on_checks"] is True


def test_green_checks_write_the_receipt_and_do_not_wait(tmp_path):
    gh = _pending_pr(tmp_path, check_run("unit"))
    r, res = _run(tmp_path, verdict(evidence=["E2"]), ["--pr", PR], path_prefix=gh)
    assert r.returncode == 0
    assert res["waiting_on_checks"] is False and res["pending_checks"] == []
    assert len(_receipts(tmp_path)) == 1
    assert "Waiting on checks" not in r.stdout


def test_a_failing_check_still_blocks(tmp_path):
    gh = _pending_pr(tmp_path, check_run("unit", "FAILURE"),
                     check_run("e2e", None, status="IN_PROGRESS"))
    r, res = _run(tmp_path, verdict(evidence=["E2"]), ["--pr", PR], path_prefix=gh)
    assert r.returncode == 1 and res["blockers"] == ["mechanical"]
    assert res["waiting_on_checks"] is False
    assert "unit (failure)" in res["next_step"]["missing"]
    assert "e2e (pending)" in res["next_step"]["missing"]


def test_unreadable_checks_still_block(tmp_path):
    gh = fake_gh(tmp_path, fail=True)
    r, res = _run(tmp_path, verdict(evidence=["E2"]), ["--pr", PR], path_prefix=gh)
    assert "mechanical" in res["blockers"] and res["waiting_on_checks"] is False
    assert _receipts(tmp_path) == []


def test_judge_mechanical_false_is_overruled_on_pending_and_on_green(tmp_path):
    for runs in ([check_run("unit"), check_run("e2e", None, status="IN_PROGRESS")],
                 [check_run("unit")]):
        gh = _pending_pr(tmp_path, *runs)
        r, res = _run(tmp_path, verdict(evidence=["E2"], mechanical={
            "ok": False, "why": "e2e has not finished"}), ["--pr", PR], path_prefix=gh)
        assert r.returncode == 0, res["overrides"]
        assert res["status"] == "ready" and res["blockers"] == []
        assert "mechanical_overruled" in [o["rule"] for o in res["overrides"]]
