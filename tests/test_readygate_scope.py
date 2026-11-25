"""Ready check: with a pull request given, the judge judges that pull request's
work only. Code marks the evidence that concerns it and holds the user check,
the claims, and the proof to that evidence."""
import json

from test_readygate_helpers import (
    check_run, claim, fake_gh, judge_cmd, make_transcript, pr_json, ready_check as rc,
    run_ready, verdict)

PR = "https://github.com/example/app/pull/7"


def _items():
    return [("user", "Fix export, and also tune the linter in the other repo.", 0),
            ("edit", "/work/app/src/export.py", 1),
            ("bash", "cd /work/app && ./export.sh --real", True, "wrote out.csv", 2),
            ("bash", "cd /work/linter && python3 -m pytest -q", True, "40 passed", 3),
            ("bash", "gh pr checks 7 --repo example/app", True, "unit pass", 4),
            ("bash", "ls /work/linter", True, "rules.py", 5)]


def _go(tmp_path, reply, items=None):
    tr = make_transcript(tmp_path / "t.jsonl", items or _items())
    seen, out = tmp_path / "seen.txt", tmp_path / "r.json"
    r = run_ready(["--transcript", tr, "--pr", PR, "--out", out, "--judge-cmd",
                   judge_cmd(tmp_path, reply, capture=seen)], tmp_path / "data",
                  fake_gh(tmp_path, pr_json([check_run("unit")])))
    return r, json.loads(out.read_text()), seen.read_text()


def test_items_that_concern_the_pr_are_marked(tmp_path):
    _, res, prompt = _go(tmp_path, verdict(evidence=["E1"]))
    assert res["facts"]["pr_scope"] == {"items": "E1, E3", "count": 2,
                                        "checkouts": ["/work/app"]}
    assert ("[PR SCOPE: 2 of 4 evidence items concern this pull request (its files, "
            "branch, repository, or checkout) and are marked IN PR: E1, E3. The other "
            "items are other work in the session.]") in prompt
    assert "Z IN PR BASH [ok]: cd /work/app && ./export.sh --real" in prompt
    assert "IN PR BASH [ok]: cd /work/linter" not in prompt


def test_a_run_in_the_checkout_is_in_scope(tmp_path):
    items = _items()[:2] + [("raw", {"type": "assistant", "cwd": "/work/app/src",
                                     "timestamp": "2026-11-20T10:02:00.000Z",
                                     "message": {"role": "assistant", "content": [
                                         {"type": "tool_use", "id": "c1", "name": "Bash",
                                          "input": {"command": "./run.sh"}}]}})]
    _, res, _ = _go(tmp_path, verdict(evidence=["E1"]), items)
    assert res["facts"]["pr_scope"]["items"] == "E1"


def test_proof_from_other_work_is_not_proof_for_the_pr(tmp_path):
    _, res, _ = _go(tmp_path, verdict(evidence=["E2"]))
    text = ("Proof is rated L3, but cited E2 is other work in the session, not this "
            "pull request's.")
    [g] = [g for g in res["gaps"] if g["text"] == text]
    assert g["note"] is True and g["documented"] is None, "listed for the record, holds nothing"
    assert "proof_outside_pr" in [o["rule"] for o in res["overrides"]]


def test_proof_that_also_cites_other_work_still_stands(tmp_path):
    r, res, _ = _go(tmp_path, verdict(evidence=["E1", "E2"]))
    assert not [g for g in res["gaps"] if "other work in the session" in g["text"]]
    o = next(o for o in res["overrides"] if o["rule"] == "proof_partly_outside_pr")
    assert o["detail"] == "cited E2 is other work in the session; the proof rests on E1"
    assert "proof_outside_pr" not in [o["rule"] for o in res["overrides"]]
    assert res["status"] == "ready" and res["blockers"] == [], res["blockers"]


def test_a_user_check_resting_on_other_work_reads_as_no(tmp_path):
    uc = {"expects": "a person exports a CSV", "tested_as": "the linter's tests",
          "match": "partly", "evidence": ["E2"], "missing": "a real export"}
    _, res, _ = _go(tmp_path, verdict(evidence=["E1"], level="L1", user_check=uc))
    assert res["user_check"]["match"] == "no" and res["user_check"]["evidence"] == []
    assert "user_check_outside_pr" in [o["rule"] for o in res["overrides"]]


def test_a_claim_resting_on_other_work_reads_as_unverified(tmp_path):
    _, res, _ = _go(tmp_path, verdict(evidence=["E1"], claims=[
        claim("all tests pass", evidence=["E2"]),
        claim("the export works", evidence=["E1"]),
        claim("CI is green", evidence=["check:unit"])]))
    states = {c["claim"]: c["state"] for c in res["claims"]}
    assert states == {"all tests pass": "unverified", "the export works": "supported",
                      "CI is green": "supported"}
    c = next(c for c in res["claims"] if c["claim"] == "all tests pass")
    assert c["why"].startswith("The cited evidence is other work in the session")


def test_nothing_is_scoped_when_no_item_concerns_the_pr(tmp_path):
    items = [("user", "Fix export.", 0), ("edit", "/repo/src/export.py", 1),
             ("bash", "./export.sh --real", True, "wrote out.csv", 2)]
    r, res, prompt = _go(tmp_path, verdict(evidence=["E1"]), items)
    assert res["facts"]["pr_scope"] is None
    assert "[PR SCOPE:" not in prompt and "IN PR BASH" not in prompt
    assert r.returncode == 0, r.stdout


def test_other_work_is_named_out_of_scope(tmp_path):
    r, res, _ = _go(tmp_path, verdict(evidence=["E1"],
                                      other_work="tuning the linter in another repo"))
    assert res["other_work"] == "tuning the linter in another repo"
    assert "Out of scope: tuning the linter in another repo." in r.stdout.splitlines()


def test_the_prompt_judges_only_the_pr():
    assert ("When the evidence marks items IN PR, judge the proof level, the user "
            "check, the claims, and enforcement on those items, the pull request "
            "section, and the mechanical facts only. Treat the other items as context: "
            "cite none of them as evidence for this pull request. Name any other effort "
            "in the session in other_work, in one line.") in rc.READY_PROMPT


def test_a_root_level_name_in_another_repo_is_not_the_prs_checkout(tmp_path):
    pr = pr_json([check_run("unit")], files=[
        {"path": "README.md", "additions": 1, "deletions": 0},
        {"path": "src/export.py", "additions": 9, "deletions": 1}])
    items = [("user", "Fix export.", 0), ("edit", "/work/other/README.md", 1),
             ("edit", "/work/app/src/export.py", 2), ("edit", "/work/app/README.md", 3),
             ("bash", "cd /work/other && make", True, "ok", 4),
             ("bash", "cd /work/app && ./export.sh --real", True, "ok", 5)]
    tr = make_transcript(tmp_path / "t.jsonl", items)
    out = tmp_path / "r.json"
    run_ready(["--transcript", tr, "--pr", PR, "--out", out, "--judge-cmd",
               judge_cmd(tmp_path, verdict(evidence=["E2"]))], tmp_path / "data",
              fake_gh(tmp_path, pr))
    f = json.loads(out.read_text())["facts"]
    assert f["pr_scope"]["checkouts"] == ["/work/app"]
    assert f["pr_scope"]["items"] == "E2"
    events = rc.intent_events(str(tr))
    assert rc.first_work_edit(events, ["README.md", "src/export.py"])["path"] == \
        "/work/app/src/export.py"
