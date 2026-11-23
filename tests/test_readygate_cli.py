"""Ready check: the judge plumbing, the mechanical floor, receipts, and the
text signal. The judge is a stub shell command, so these tests are hermetic."""
import json
import os
import time

from test_readygate_helpers import (
    ROOT, check_run, fake_gh, judge_cmd, make_transcript, pr_json,
    ready_check as rc, run_ready, ts, verdict)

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


# --- happy path -----------------------------------------------------------

def test_ready_exits_0_and_writes_a_receipt(tmp_path):
    r, res = _run(tmp_path, verdict(evidence=["E2"], leftovers=[
        {"item": "dark mode colors", "goal_test": "pass",
         "why": "styling, not export"}]))
    assert r.returncode == 0, r.stdout + r.stderr
    assert res["status"] == "ready" and res["overrides"] == []
    assert r.stdout.splitlines() == [
        "Merge-ready.", "Proved: ran the real export and saw the file",
        "Leftover: dark mode colors (different problem: styling, not export)"]
    [rec_path] = _receipts(tmp_path)
    rec = json.loads(rec_path.read_text())
    assert rec["status"] == "ready" and rec["kind"] == "feature"
    assert rec["evidence"] == [{"id": "E2", "command": "./export.sh --real",
                                "timestamp": ts(3)}]
    assert rec["head_sha"] is None and rec["patch_id"] is None
    assert rec_path.name == rc.receipt_key(None, str(tmp_path / "t.jsonl")) + ".json"
    for key in ("status", "goal", "kind", "checks", "leftovers", "next_step",
                "question", "proved_how", "facts", "overrides",
                "judge_cmd_used", "evidence_stats"):
        assert key in res, key


def test_docs_change_needs_no_proof(tmp_path):
    tr = make_transcript(tmp_path / "t.jsonl", [
        ("user", "Fix the typo in the guide.", 0),
        ("edit", "/repo/docs/guide.txt", 1),
        ("edit", "/repo/README.md", 2),
        ("text", "Fixed the typo.", 3)])
    r, res = _run(tmp_path, verdict(kind="docs", evidence=[]), transcript=tr)
    assert r.returncode == 0 and res["status"] == "ready"
    assert res["facts"]["production_changed"] is False


def test_verdict_inside_fences_and_prose_is_parsed(tmp_path):
    reply = ("Here is my verdict.\n```json\n%s\n```\nThanks."
             % json.dumps(verdict(evidence=["E2"])))
    r, res = _run(tmp_path, reply)
    assert r.returncode == 0 and res["status"] == "ready"


def test_last_json_object_wins():
    a = json.dumps({"status": "ready", "checks": {"proof": {"evidence": []}}})
    b = json.dumps({"status": "not_yet"})
    assert rc.parse_last_json("first %s then %s" % (a, b)) == {"status": "not_yet"}


# --- mechanical floor -----------------------------------------------------

def test_floor_failing_checks_downgrade_ready(tmp_path):
    gh = fake_gh(tmp_path, pr_json([check_run("unit"),
                                    check_run("e2e", "FAILURE"),
                                    check_run("lint", None, status="QUEUED")]))
    r, res = _run(tmp_path, verdict(evidence=["E2"]), ["--pr", PR],
                  path_prefix=gh)
    assert r.returncode == 1, r.stdout + r.stderr
    assert res["status"] == "not_yet"
    assert [o["rule"] for o in res["overrides"]] == ["checks_not_green"]
    assert "e2e (failure)" in res["next_step"]["action"]
    assert "lint (pending)" in res["next_step"]["action"]
    assert _receipts(tmp_path) == []


def test_floor_green_checks_allow_ready_with_pr_receipt(tmp_path):
    gh = fake_gh(tmp_path, pr_json([check_run("unit")]))
    r, res = _run(tmp_path, verdict(evidence=["E2"]), ["--pr", PR],
                  path_prefix=gh)
    assert r.returncode == 0, r.stdout + r.stderr
    [rec_path] = _receipts(tmp_path)
    assert rec_path.name == "github.com_example_app_pull_7.json"
    assert json.loads(rec_path.read_text())["head_sha"] == "abc1234def5678"


def test_floor_empty_proof_evidence(tmp_path):
    r, res = _run(tmp_path, verdict(kind="tool_change", evidence=[]))
    assert r.returncode == 1
    assert [o["rule"] for o in res["overrides"]] == ["proof_evidence_invalid"]
    assert res["next_step"]["missing"]
    assert _receipts(tmp_path) == []


def test_floor_unknown_evidence_id(tmp_path):
    r, res = _run(tmp_path, verdict(kind="bug_fix", evidence=["E99"]))
    assert r.returncode == 1
    assert [o["rule"] for o in res["overrides"]] == ["proof_evidence_invalid"]
    assert "E99" in res["overrides"][0]["detail"]


def test_floor_errored_evidence(tmp_path):
    r, res = _run(tmp_path, verdict(evidence=["E2"]),
                  transcript=_session(tmp_path, proof_ok=False))
    assert r.returncode == 1
    assert [o["rule"] for o in res["overrides"]] == ["proof_evidence_invalid"]


def test_floor_proof_older_than_last_change(tmp_path):
    tr = _session(tmp_path, proof_minute=2, edit_minute=3)
    r, res = _run(tmp_path, verdict(evidence=["E2"]), transcript=tr)
    assert r.returncode == 1
    assert [o["rule"] for o in res["overrides"]] == ["proof_older_than_last_change"]
    assert "2026-11-20T10:03:00Z" in res["next_step"]["missing"]
    assert "E2" in res["next_step"]["action"]


def test_pr_commit_after_proof_does_not_make_it_stale(tmp_path):
    gh = fake_gh(tmp_path, pr_json([check_run("unit")], commits=[
        {"oid": "fff0001", "committedDate": ts(9), "messageHeadline": "late"}]))
    r, res = _run(tmp_path, verdict(evidence=["E2"]), ["--pr", PR],
                  path_prefix=gh)
    assert r.returncode == 0, res["overrides"]
    assert res["facts"]["last_change_ts"] == "2026-11-20T10:02:00Z"
    assert res["facts"]["pr_commits"][0]["headline"] == "late"


def test_floor_never_touches_not_yet_or_needs_you(tmp_path):
    r, res = _run(tmp_path, verdict(status="needs_you", evidence=[],
                                    question="Ship behind a flag?"))
    assert r.returncode == 3 and res["overrides"] == []
    assert r.stdout.splitlines() == ["Needs a person.",
                                     "Question: Ship behind a flag?"]


def test_not_yet_without_next_step_gets_a_generic_step(tmp_path):
    r, res = _run(tmp_path, {"status": "not_yet"})
    assert r.returncode == 1
    assert res["next_step"] == rc.GENERIC_STEP
    assert [o["rule"] for o in res["overrides"]] == ["not_yet_without_next_step"]


def test_not_yet_text_signal(tmp_path):
    r, _ = _run(tmp_path, verdict(status="not_yet", next_step=STEP))
    assert r.returncode == 1
    assert r.stdout.splitlines() == ["Not merge-ready yet.",
                                     "Missing: a real run",
                                     "Do: run ./export.sh --real",
                                     "Done when: out.csv has 12 rows"]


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


def test_default_judge_is_isolated_sonnet():
    cmd = rc.DEFAULT_JUDGE_CMD
    assert cmd.startswith("claude -p --model sonnet ")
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


def test_pg_ready_is_executable_and_not_wired_to_a_hook():
    assert os.access(ROOT / "bin" / "pg-ready", os.X_OK)
    hooks = (ROOT / "hooks" / "hooks.json").read_text()
    assert "ready" not in hooks.lower()


# --- round 2: kind, conflicts, needs_you, also_open, prompt -------------------

def test_floor_docs_kind_with_production_edits(tmp_path):
    r, res = _run(tmp_path, verdict(kind="docs", evidence=[]))
    assert r.returncode == 1
    assert [o["rule"] for o in res["overrides"]] == [
        "kind_skips_proof_but_production_changed"]
    assert "/repo/src/export.py" in res["next_step"]["missing"]
    assert _receipts(tmp_path) == []


def test_floor_tests_only_kind_with_production_pr_files(tmp_path):
    files = [{"path": "src/mod%d.py" % i, "additions": 1, "deletions": 0}
             for i in range(7)]
    gh = fake_gh(tmp_path, pr_json([check_run("unit")], files=files))
    r, res = _run(tmp_path, verdict(kind="tests_only", evidence=[]),
                  ["--pr", PR], path_prefix=gh)
    assert r.returncode == 1
    assert [o["rule"] for o in res["overrides"]] == [
        "kind_skips_proof_but_production_changed"]
    step = res["next_step"]["missing"]
    assert "src/mod4.py" in step and "src/mod5.py" not in step
    assert "and 2 more" in step


def test_floor_merge_conflicts(tmp_path):
    for over in ({"mergeable": "CONFLICTING"}, {"mergeStateStatus": "DIRTY"}):
        gh = fake_gh(tmp_path, pr_json([check_run("unit")], **over))
        r, res = _run(tmp_path, verdict(evidence=["E2"]), ["--pr", PR],
                      path_prefix=gh)
        assert r.returncode == 1, over
        assert [o["rule"] for o in res["overrides"]] == ["merge_conflicts"]
        assert res["next_step"]["action"] == (
            "Merge the base branch into the PR branch and resolve the "
            "conflicts. Don't rebase.")
    assert _receipts(tmp_path) == []


def test_awaiting_approval_only_can_be_ready(tmp_path):
    gh = fake_gh(tmp_path, pr_json([check_run("unit")],
                                   reviewDecision="REVIEW_REQUIRED",
                                   mergeStateStatus="BLOCKED"))
    r, res = _run(tmp_path, verdict(evidence=["E2"]), ["--pr", PR],
                  path_prefix=gh)
    assert r.returncode == 0, res["overrides"]
    assert res["facts"]["awaiting_approval_only"] is True


def test_several_downgrades_go_to_also_open(tmp_path):
    gh = fake_gh(tmp_path, pr_json([check_run("e2e", "FAILURE")],
                                   mergeable="CONFLICTING"))
    r, res = _run(tmp_path, verdict(evidence=["E9"], also_open=["update the docs"]),
                  ["--pr", PR], path_prefix=gh)
    assert [o["rule"] for o in res["overrides"]] == [
        "proof_evidence_invalid", "checks_not_green", "merge_conflicts"]
    assert "E9" in res["next_step"]["missing"]
    assert len(res["also_open"]) == 3
    assert "e2e (failure)" in res["also_open"][0]
    assert res["also_open"][2] == "update the docs"


def test_needs_you_without_question_becomes_not_yet(tmp_path):
    r, res = _run(tmp_path, verdict(status="needs_you", question=None))
    assert r.returncode == 1
    assert res["status"] == "not_yet"
    assert res["next_step"] == rc.GENERIC_STEP
    assert [o["rule"] for o in res["overrides"]] == ["needs_you_without_question"]


def test_also_open_in_json_and_text_signal(tmp_path):
    r, res = _run(tmp_path, verdict(status="not_yet", next_step=STEP,
                                    also_open=["answer the review", "", 3,
                                               "rerun lint"]))
    assert res["also_open"] == ["answer the review", "rerun lint"]
    assert r.stdout.splitlines() == [
        "Not merge-ready yet.", "Missing: a real run",
        "Do: run ./export.sh --real", "Done when: out.csv has 12 rows",
        "Also open:", "- answer the review", "- rerun lint"]
    r, res = _run(tmp_path, verdict(status="not_yet", next_step=STEP))
    assert res["also_open"] == [] and "Also open:" not in r.stdout


def test_prompt_round_two_sentences():
    p = rc.READY_PROMPT
    for needle in [
        "Decide whether the work is merge-ready. When a pull request is given, judge that pull request only.",
        "is L2, even when it runs inside the real app.",
        "A commit made after the proof run voids the proof only when it changes the code under proof.",
        "4. MECHANICAL. Checks are green and the branch has no conflicts.",
        "never count 'review required', or a merge state that is blocked only by a missing approval, as a failure.",
        "Never use needs_you for a missing approval, and never ask who should approve.",
        "small enough to do in one pass. List everything else that is still missing in also_open",
        '"also_open": ["<one line per other missing thing>"],',
    ]:
        assert needle in p, needle
    assert "the branch can merge" not in p
    assert p.index('"next_step"') < p.index('"also_open"') < p.index('"question"')


# --- round 3: five checks and the generic floor -----------------------------

def _failing(*names):
    v = verdict(evidence=["E2"])
    v["checks"]["fit"] = {"ok": True, "why": "does what was asked"}
    for n in names:
        v["checks"][n] = dict(v["checks"][n], ok=False, why="%s broke" % n)
    return v


def test_each_failed_check_alone_downgrades_ready(tmp_path):
    for name in rc.CHECK_ORDER:
        r, res = _run(tmp_path, _failing(name))
        assert r.returncode == 1, name
        assert res["status"] == "not_yet", name
        assert [o["rule"] for o in res["overrides"]] == ["ready_with_failed_check"], name
        assert res["next_step"]["missing"] == "%s broke" % name
        assert res["next_step"]["action"] == rc.CHECK_STEPS[name][0]
        assert res["next_step"]["done_when"] == rc.CHECK_STEPS[name][1]
        assert res["also_open"] == []
    assert _receipts(tmp_path) == []


def test_failed_checks_order_and_also_open(tmp_path):
    v = _failing("mechanical", "reviews", "fit")
    v["also_open"] = ["judge item"]
    r, res = _run(tmp_path, v)
    assert r.returncode == 1
    assert res["next_step"]["missing"] == "fit broke"
    assert res["next_step"]["action"] == (
        "Fix this in the change, or narrow the change to what the task asked.")
    assert res["also_open"] == ["reviews broke", "mechanical broke", "judge item"]
    assert "Also open:" in r.stdout and "- reviews broke" in r.stdout


def test_deferrals_outrank_fit(tmp_path):
    r, res = _run(tmp_path, _failing("fit", "deferrals"))
    assert res["next_step"]["missing"] == "deferrals broke"
    assert res["also_open"] == ["fit broke"]


def test_failed_check_goes_before_code_floor_steps(tmp_path):
    v = _failing("reviews")
    v["checks"]["proof"]["evidence"] = ["E99"]
    r, res = _run(tmp_path, v)
    assert [o["rule"] for o in res["overrides"]] == [
        "ready_with_failed_check", "proof_evidence_invalid"]
    assert res["next_step"]["missing"] == "reviews broke"
    assert "E99" in res["also_open"][0]


def test_null_checks_do_not_downgrade(tmp_path):
    v = verdict(evidence=["E2"])
    v["checks"]["fit"] = {"ok": None, "why": "n/a"}
    r, res = _run(tmp_path, v)
    assert r.returncode == 0 and res["overrides"] == []


def test_verdict_without_fit_still_parses(tmp_path):
    v = verdict(evidence=["E2"])
    assert "fit" not in v["checks"]
    r, res = _run(tmp_path, v)
    assert r.returncode == 0, res
    assert res["checks"]["fit"] == {"ok": None, "why": "not judged"}


def test_fit_reaches_json_and_receipt(tmp_path):
    v = verdict(evidence=["E2"])
    v["checks"]["fit"] = {"ok": True, "why": "only the export button changed"}
    r, res = _run(tmp_path, v)
    assert r.returncode == 0
    assert res["checks"]["fit"] == {"ok": True, "why": "only the export button changed"}
    [rec] = _receipts(tmp_path)
    assert json.loads(rec.read_text())["checks"]["fit"]["why"] == (
        "only the export button changed")


def test_prompt_round_three_sentences():
    p = rc.READY_PROMPT
    for needle in [
        "Merge-ready means all five hold:",
        "A proof step that was planned but skipped, or that could not be run, is missing proof. Never list it as a leftover.",
        "3. REVIEWS. Someone other than the author reviewed the final change: a separate reviewing agent or a person.",
        "If the evidence shows no independent review of the final change, this check fails, except for a docs change or an analysis.",
        "5. FIT. The change does what was asked, in the right place, and nothing more.",
        "An unneeded change or an unasked lasting action fails this check unless the agent gave a reason the task supports.",
        "Order of importance: a leftover that fails the goal test, then fit, then proof, then reviews, then mechanical.",
        '"fit": {"ok": true|false, "why": "<one line>"}',
    ]:
        assert needle in p, needle
    assert "all four" not in p
    assert p.index('"mechanical"') < p.index('"fit"') < p.index('"leftovers"')
    assert p.index("4. MECHANICAL.") < p.index("5. FIT.") < p.index("Choose a status:")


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
    assert [o["rule"] for o in res["overrides"]] == [
        "kind_skips_proof_but_production_changed"]
    assert "/repo/bin/session.py" in res["next_step"]["missing"]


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


def test_prompt_round_four_sentences():
    p = rc.READY_PROMPT
    for needle in [
        "closest to merge-ready. If rules from the person are given, they are part of the bar.",
        "rules about how to test count under PROOF, and rules about targets, scope, and what not to touch count under FIT. Quote the rule in one line when you use it.",
        "     tests_only, docs: no proof needed.\n     analysis (a question answered, a report, or an investigation with no change to ship): no proof needed.\n",
        "Match the demand to the change. A small mechanical change (a rename, a config value, a comment, a one-line guard with an obvious effect) needs only the cheapest check that shows it took effect.",
        "never ask for a review or a run that the evidence shows was already done.",
        "Ignore how the agent organized its own work: helper agents, scratch files, extra reading.",
        "For an analysis, fit means it answers what was asked.",
        "except for a docs change or an analysis.",
        "If any step remains that the agent can take itself, choose not_yet instead.",
        '| "docs" | "analysis",',
    ]:
        assert needle in p, needle
    assert "An unneeded change or an unasked action fails" not in p
