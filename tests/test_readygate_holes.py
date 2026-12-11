"""Ready check: a known hole in the fix. The judge reports whether the session
declined to fix it or a person accepted it; code decides where it goes."""
import json
import os
import subprocess
import time
from datetime import datetime, timezone

from test_readygate_helpers import (
    ROOT, check_run, claim, fake_gh, gap, judge_cmd, make_transcript, pr_json,
    ready_check as rc, run_ready, verdict)
import gaps as gapslib

PR = "https://github.com/example/app/pull/7"
QUESTION_END = ("Do you accept this and track it, or should it be fixed in this pull "
                "request?")


def hole(text, decision, reason="", evidence="", documented=True, **over):
    g = gap(text, kind="fit", defeats=True, documented=documented)
    g.update(decision=decision, decision_reason=reason, decision_evidence=evidence, **over)
    return g


def _go(tmp_path, reply, extra=(), gh=None):
    tr = make_transcript(tmp_path / "t.jsonl", [
        ("user", "Add export.", 0), ("edit", "/repo/src/export.py", 1),
        ("bash", "./export.sh --real", True, "wrote out.csv", 2)])
    out = tmp_path / "r.json"
    r = run_ready(["--transcript", tr, "--out", out, "--judge-cmd",
                   judge_cmd(tmp_path, reply)] + list(extra), tmp_path / "data", gh)
    return r, json.loads(out.read_text())


DECLINED = hole("a retry can still write the row twice", "declined",
                "the retry rework is tracked in a follow-up ticket", "E1", revisit_when="later")


def test_a_declined_hole_with_nothing_else_asks_the_person(tmp_path):
    r, res = _go(tmp_path, verdict(evidence=["E1"], status="not_yet", gaps=[DECLINED]))
    assert r.returncode == 3, r.stdout + r.stderr
    assert res["status"] == "needs_you"
    assert res["blockers"] == ["hole_needs_person"]
    gid = res["gaps"][0]["id"]
    assert res["question"] == (
        "%s is left open in the fix: a retry can still write the row twice. The session "
        "left it because: the retry rework is tracked in a follow-up ticket (E1). %s"
        % (gid, QUESTION_END))
    assert res["next_step"] is None
    assert r.stdout.splitlines() == ["Needs a person.", "Blocker: hole_needs_person",
                                     "Question: %s" % res["question"],
                                     rc.user_check_line(res["user_check"])]


def test_a_declined_hole_waits_behind_the_agents_steps(tmp_path):
    undoc = gap("no browser run", kind="proof", documented=False)
    r, res = _go(tmp_path, verdict(evidence=["E1"], status="not_yet", gaps=[DECLINED, undoc]))
    assert r.returncode == 1
    assert res["status"] == "not_yet"
    assert res["blockers"] == ["undocumented_gaps", "hole_needs_person"]
    assert res["next_step"]["missing"] == (
        "1 gap is not written down where the reviewer will see it.")
    assert res["question"].endswith(QUESTION_END)
    assert r.stdout.splitlines()[-1] == (
        "Then a person decides (hole_needs_person): %s" % res["question"])
    assert any(o["rule"] == "hole_question_after_agent_steps" for o in res["overrides"])


def test_a_failing_check_keeps_a_declined_hole_waiting(tmp_path):
    gh = fake_gh(tmp_path, pr_json([check_run("unit", "FAILURE")]))
    _, res = _go(tmp_path, verdict(evidence=["E1"], status="not_yet", gaps=[DECLINED]), ["--pr", PR], gh)
    assert res["status"] == "not_yet"
    assert res["blockers"] == ["mechanical", "hole_needs_person"]


def test_the_judges_own_question_still_carries_the_hole_blocker(tmp_path):
    _, res = _go(tmp_path, verdict(evidence=["E1"], status="needs_you", question="Ship behind a flag?",
                                   gaps=[DECLINED, gap("x", defeats=True)]))
    assert res["status"] == "needs_you"
    assert res["blockers"] == ["defeating_gap", "hole_needs_person"]
    assert res["question"].endswith(QUESTION_END)


def test_a_hole_with_no_decision_blocks_as_a_defeating_gap(tmp_path):
    for decision in ("none", "maybe", None):
        _, res = _go(tmp_path, verdict(evidence=["E1"], status="not_yet",
                                       gaps=[hole("the import still crashes", decision)]))
        assert res["blockers"] == ["defeating_gap"], decision
        assert res["gaps"][0]["decision"] == "none"
        assert "the import still crashes" in res["next_step"]["missing"]


def test_an_accepted_hole_written_down_does_not_block(tmp_path):
    g = hole("a retry can still write the row twice", "accepted",
             "a reviewer accepted it in a review reply", "review by rev, 2026-11-20",
             accepted_by="rev", accepted_on="2026-11-20")
    r, res = _go(tmp_path, verdict(evidence=["E1"], gaps=[g]))
    assert r.returncode == 0, r.stdout + r.stderr
    assert res["status"] == "ready" and res["blockers"] == []
    line = next(l for l in res["gaps_block"].splitlines() if res["gaps"][0]["id"] in l)
    assert ("a retry can still write the row twice Accepted: rev, 2026-11-20. "
            "Revisit: when the next release is cut") in line


def test_an_accepted_hole_not_written_down_is_a_text_fix(tmp_path):
    g = hole("a retry can still write the row twice", "accepted", "accepted by rev",
             documented=False, accepted_by="rev", accepted_on="2026-11-20")
    _, res = _go(tmp_path, verdict(evidence=["E1"], status="not_yet", gaps=[g]))
    assert res["blockers"] == ["undocumented_gaps"] and res["text_only"] is True
    assert "Accepted: rev, 2026-11-20." in res["next_step"]["action"]


def test_an_accepted_hole_still_contradicting_a_claim_is_a_text_fix(tmp_path):
    g = hole("a retry can still write the row twice", "accepted", "accepted by rev",
             accepted_by="rev", accepted_on="2026-11-20")
    _, res = _go(tmp_path, verdict(evidence=["E1"], status="not_yet", gaps=[g], claims=[
        claim("no row is ever written twice", state="contradicted")]))
    assert res["blockers"] == ["contradicted_claim"] and res["text_only"] is True


# --- the Gaps block -------------------------------------------------------------

def test_an_accepted_line_round_trips_and_keeps_its_id():
    g = {"id": gapslib.gap_id("s", "retry writes twice"), "kind": "fit",
         "text": "retry writes twice", "revisit_when": "ticket 12 closes",
         "accepted_by": "a reviewer", "accepted_on": "2026-11-20"}
    [got] = gapslib.parse(gapslib.render_block([g]))["gaps"]
    assert got == {"id": g["id"], "checked": False, "kind": "fit",
                   "text": "retry writes twice", "revisit_when": "ticket 12 closes",
                   "accepted_by": "a reviewer", "accepted_on": "2026-11-20"}
    assert gapslib.gap_id("s", got["text"]) == g["id"]


def _ago(days):
    return datetime.fromtimestamp(time.time() - days * 86400 - 3600,
                                  timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_pg_gaps_shows_accepted_gaps_as_accepted(tmp_path):
    body = "\n".join(["## Gaps", gapslib.BLOCK_START,
                      "- [ ] `g-aaaaaaa` (fit) retry writes twice Accepted: rev, "
                      "2026-11-20. Revisit: ticket 12 closes",
                      "- [ ] `g-bbbbbbb` (proof) no browser run Revisit: next release",
                      gapslib.BLOCK_END])
    prs = [{"number": 4, "title": "t", "url": "https://x/pull/4", "mergedAt": _ago(3),
            "body": body}]
    env = dict(os.environ)
    env["PATH"] = str(fake_gh(tmp_path, prs)) + os.pathsep + env.get("PATH", "")

    def run(*args):
        return subprocess.run(["sh", str(ROOT / "bin" / "pg-gaps")] + list(args),
                              capture_output=True, text=True, env=env, timeout=60).stdout

    rows = json.loads(run("list", "--repo", "o/r", "--json"))
    assert [(r["id"], r["accepted_by"], r["accepted_on"]) for r in rows] == [
        ("g-aaaaaaa", "rev", "2026-11-20"), ("g-bbbbbbb", None, None)]
    assert rows[0]["text"] == "retry writes twice"
    assert run("list", "--repo", "o/r").splitlines()[0] == (
        "g-aaaaaaa  3d  #4  (fit)  ACCEPTED by rev on 2026-11-20  retry writes twice  "
        "Revisit: ticket 12 closes")
    assert json.loads(run("digest", "--repo", "o/r", "--json"))["accepted"] == 1
    assert "Accepted holes (open, tracked): 1" in run("digest", "--repo", "o/r")


def test_the_prompt_defines_each_decision():
    for line in (
            "  For each gap with defeats_claim true, also give its decision:\n",
            "     declined  the session or the pull request author chose not to fix it and "
            "says so in the record, the pull request text, or a review-thread reply (a "
            "trade-off, a deferral to a ticket, a refusal).\n",
            "     accepted  a person accepted it after it was raised: a user message in the "
            "record, or a pull request comment or review by a human. The session, a "
            "helper, or a bot never counts.\n",
            "     none      neither.\n",
            "A gap a person accepted is documented only when the Gaps section lists it with "
            "who accepted it and a revisit trigger or ticket."):
        assert line in rc.READY_PROMPT, line



def test_a_declined_hole_on_record_merges_as_a_written_gap(tmp_path):
    on_record = hole("a retry can still write the row twice", "declined",
                     "tracked for the next release", "E1",
                     revisit_when="when the retry rework ships")
    r, res = _go(tmp_path, verdict(evidence=["E1"], gaps=[on_record]))
    assert r.returncode == 0, r.stdout
    assert res["status"] == "ready" and res["blockers"] == []
    assert "hole_on_record" in [o["rule"] for o in res["overrides"]]


def test_a_declined_hole_off_record_still_asks_the_person(tmp_path):
    cases = [
        (dict(documented=False, revisit_when="when the rework ships"), [],
         "it isn't written in the pull request text"),
        (dict(revisit_when="later"), [], "it has no ticket or revisit trigger"),
        (dict(revisit_when="tracked in ABC-77"), [],
         "its ticket ABC-77 isn't in the pull request text"),
        (dict(revisit_when="when the rework ships"),
         [claim("a retry never writes the row twice", state="contradicted")],
         "the claim \"a retry never writes the row twice\" still contradicts it"),
    ]
    for over, claims, why in cases:
        g = hole("a retry can still write the row twice", "declined", "deferred", "E1", **over)
        _, res = _go(tmp_path, verdict(evidence=["E1"], status="not_yet", gaps=[g],
                                       claims=claims))
        assert "hole_needs_person" in res["blockers"], why
        detail = next(o["detail"] for o in res["overrides"] if o["rule"] == "hole_off_record")
        assert detail.endswith("needs a person: " + why), detail


def test_a_ticket_the_pr_text_names_puts_the_hole_on_record(tmp_path):
    g = hole("a retry can still write the row twice", "declined", "deferred", "E1",
             revisit_when="tracked in ABC-77")
    tr = make_transcript(tmp_path / "t.jsonl", [
        ("user", "Add export.", 0), ("edit", "/repo/src/export.py", 1),
        ("bash", "./export.sh --real", True, "wrote out.csv", 2),
        ("text", "Known hole: retries, tracked in ABC-77.", 3)])
    out = tmp_path / "r.json"
    run_ready(["--transcript", tr, "--out", out, "--judge-cmd",
               judge_cmd(tmp_path, verdict(evidence=["E1"], gaps=[g]))], tmp_path / "data")
    assert json.loads(out.read_text())["blockers"] == []
