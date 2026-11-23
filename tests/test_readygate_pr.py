"""Ready check: pull-request facts. `gh` is stubbed on PATH."""
import json

from test_readygate_helpers import (
    INTENT_BLOCK, check_run, fake_gh, judge_cmd, make_transcript, pr_json,
    ready_check as rc, run_ready, ts, verdict)

PR = "https://github.com/example/app/pull/7"


def test_latest_run_per_check_wins():
    rollup = [
        check_run("unit", "FAILURE", started=ts(10)),
        check_run("unit", "SUCCESS", started=ts(20)),
        check_run("lint", "SUCCESS", started=ts(20)),
        check_run("lint", "FAILURE", started=ts(25)),
    ]
    checks, green = rc.check_facts(rollup)
    states = {c["name"]: c["state"] for c in checks["latest"]}
    assert states == {"unit": "success", "lint": "failure"}
    assert (checks["success"], checks["failure"], checks["pending"]) == (1, 1, 0)
    assert green is False


def test_pending_and_status_contexts():
    rollup = [check_run("build", None, status="IN_PROGRESS"),
              {"__typename": "StatusContext", "context": "deploy/preview",
               "state": "SUCCESS", "createdAt": ts(5)}]
    checks, green = rc.check_facts(rollup)
    assert (checks["success"], checks["failure"], checks["pending"]) == (1, 0, 1)
    assert green is False


def test_green_needs_at_least_one_check():
    assert rc.check_facts([])[1] is False
    assert rc.check_facts([check_run("unit")])[1] is True


def _session(tmp_path):
    return make_transcript(tmp_path / "t.jsonl", [
        ("user", "Add export.", 0),
        ("edit", "/repo/src/export.py", 2),
        ("bash", "./export.sh --real", True, "wrote out.csv (12 rows)", 3),
    ])


def test_pr_is_fetched_and_reaches_the_judge(tmp_path):
    pr = pr_json([check_run("unit")],
                 reviews=[{"author": {"login": "rev"}, "state": "COMMENTED",
                           "submittedAt": ts(4), "body": "r" * 3000 + "TAIL"}],
                 body=INTENT_BLOCK + "\n" + "b" * 20000)
    gh = fake_gh(tmp_path, pr)
    seen = tmp_path / "seen.txt"
    cmd = judge_cmd(tmp_path, verdict(evidence=["E1"]), capture=seen)
    out = tmp_path / "r.json"
    r = run_ready(["--transcript", _session(tmp_path), "--pr", PR,
                   "--judge-cmd", cmd, "--out", out], tmp_path / "data", gh)
    assert r.returncode == 0, r.stdout + r.stderr
    args = (tmp_path / "gh-args.txt").read_text()
    assert args.startswith("pr view %s --json " % PR)
    for field in rc.PR_FIELDS.split(","):
        assert field in args
    prompt = seen.read_text()
    assert "TITLE: Add export" in prompt
    assert "r" * 3000 + "TAIL" in prompt, "review cut below its cap"
    assert "b" * 20000 in prompt, "body cut below GitHub's limit"
    assert "characters are left out" not in prompt
    facts = json.loads(out.read_text())["facts"]
    assert facts["checks_green"] is True
    assert facts["merge_state"] == {"mergeStateStatus": "CLEAN",
                                    "mergeable": "MERGEABLE"}


def test_gh_failure_degrades_without_crashing(tmp_path):
    gh = fake_gh(tmp_path, fail=True)
    seen = tmp_path / "seen.txt"
    out = tmp_path / "r.json"
    cmd = judge_cmd(tmp_path, verdict(status="not_yet", next_step={
        "missing": "m", "action": "a", "done_when": "d"}), capture=seen)
    r = run_ready(["--transcript", _session(tmp_path), "--pr", PR,
                   "--judge-cmd", cmd, "--out", out], tmp_path / "data", gh)
    assert r.returncode == 1, r.stdout + r.stderr
    res = json.loads(out.read_text())
    assert "Bad credentials" in res["facts"]["pr_error"]
    assert res["facts"]["checks_green"] is False
    assert "could not read %s" % PR in seen.read_text()


def test_gh_failure_never_lets_ready_through(tmp_path):
    gh = fake_gh(tmp_path, fail=True)
    out = tmp_path / "r.json"
    r = run_ready(["--transcript", _session(tmp_path), "--pr", PR, "--judge-cmd",
                   judge_cmd(tmp_path, verdict(evidence=["E1"])), "--out", out],
                  tmp_path / "data", gh)
    assert r.returncode == 1
    res = json.loads(out.read_text())
    assert res["blockers"] == ["undocumented_gaps", "mechanical"]
    assert "gh pr view" in res["also_open"][0]
    assert res["facts"]["intent_stated"] is False
