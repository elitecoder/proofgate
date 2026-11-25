"""Ready check: --as-of judges the pull request as it stood at a past time.
`gh` is stubbed on PATH."""
import json

from test_readygate_helpers import (
    fake_gh, judge_cmd, make_transcript, pr_json, ready_check as rc, run_ready,
    ts, verdict)

PR = "https://github.com/example/app/pull/7"
AS_OF = ts(10)
SHA1, SHA5, SHA20 = "a" * 40, "b" * 40, "c" * 40


def _session(tmp_path):
    return make_transcript(tmp_path / "t.jsonl", [
        ("user", "Add export.", 0),
        ("edit", "/repo/src/export.py", 2),
        ("bash", "./export.sh --real", True, "wrote out.csv", 3),
        ("text", "Export works.", 4),
    ])


def _pr(**over):
    commits = [{"oid": SHA1, "committedDate": ts(1), "messageHeadline": "first"},
               {"oid": SHA5, "committedDate": ts(5), "messageHeadline": "second"},
               {"oid": SHA20, "committedDate": ts(20), "messageHeadline": "LATER"}]
    reviews = [{"author": {"login": "r1"}, "state": "COMMENTED",
                "submittedAt": ts(4), "body": "EARLY REVIEW"},
               {"author": {"login": "r2"}, "state": "APPROVED",
                "submittedAt": ts(25), "body": "LATE REVIEW"}]
    comments = [{"author": {"login": "c1"}, "createdAt": ts(6), "body": "EARLY NOTE"},
                {"author": {"login": "c2"}, "createdAt": ts(30), "body": "LATE NOTE"}]
    p = pr_json([], commits=commits, reviews=reviews, comments=comments,
                mergeable="CONFLICTING", mergeStateStatus="DIRTY",
                reviewDecision="CHANGES_REQUESTED", headRefOid=SHA20)
    p.update(over)
    return p


def _run_page(*runs):
    return json.dumps({"total_count": len(runs), "check_runs": list(runs)})


def _run_obj(name, started, completed=None, conclusion=None):
    return {"name": name, "status": "completed" if completed else "in_progress",
            "conclusion": conclusion, "started_at": started, "completed_at": completed}


GREEN = _run_page(_run_obj("unit", ts(7), ts(8), "success"))
DIFF = ("diff --git a/src/export.py b/src/export.py\n--- a/src/export.py\n"
        "+++ b/src/export.py\n@@ -1 +1 @@\n+AS_OF_CHANGE\n")


def _go(tmp_path, reply, gh, extra=()):
    out, seen = tmp_path / "r.json", tmp_path / "seen.txt"
    r = run_ready(["--transcript", _session(tmp_path), "--pr", PR, "--as-of", AS_OF,
                   "--judge-cmd", judge_cmd(tmp_path, reply, seen), "--out", out]
                  + list(extra), tmp_path / "data", gh)
    res = json.loads(out.read_text()) if out.exists() else None
    return r, res, seen.read_text() if seen.exists() else ""


def _gh_log(tmp_path):
    return (tmp_path / "gh-args.txt").read_text()


def test_later_commits_reviews_and_comments_are_dropped(tmp_path):
    gh = fake_gh(tmp_path, _pr(), check_runs=GREEN, compare=DIFF)
    r, res, prompt = _go(tmp_path, verdict(evidence=["E1"]), gh)
    assert r.returncode == 0, (r.stdout, r.stderr, res and res["overrides"])
    f = res["facts"]
    assert f["as_of"] == AS_OF and f["as_of_head"] == SHA5
    assert f["as_of_counts"] == {
        "commits_kept": 2, "commits_dropped": 1, "reviews_kept": 1,
        "reviews_dropped": 1, "comments_kept": 1, "comments_dropped": 1,
        "check_runs_kept": 1, "check_runs_dropped": 0}
    assert [c["headline"] for c in f["pr_commits"]] == ["first", "second"]
    pr_sec = prompt[prompt.index("=== PULL REQUEST ==="):prompt.index("=== TASK ===")]
    assert "EARLY REVIEW" in pr_sec and "EARLY NOTE" in pr_sec
    assert "LATE REVIEW" not in pr_sec and "LATE NOTE" not in pr_sec
    assert "LATER" not in pr_sec and SHA20 not in pr_sec
    assert "HEAD: %s" % SHA5 in pr_sec
    assert "BODY (current text; it may be newer than the as-of time):" in pr_sec
    log = _gh_log(tmp_path)
    assert "api repos/example/app/commits/%s/check-runs --paginate" % SHA5 in log
    assert "pr diff" not in log
    [rec] = (tmp_path / "data" / "ledger" / "receipts" / "ready").glob("*.json")
    assert json.loads(rec.read_text())["head_sha"] == SHA5


def test_checks_as_of_latest_run_and_in_progress_is_pending(tmp_path):
    runs = (_run_page(_run_obj("unit", ts(2), ts(3), "failure"),
                      _run_obj("unit", ts(7), ts(8), "success"))
            + "\n" + _run_page(_run_obj("e2e", ts(9), ts(15), "failure"),
                               _run_obj("lint", ts(12), ts(13), "failure"),
                               _run_obj("slow", ts(9))))
    gh = fake_gh(tmp_path, _pr(), check_runs=runs, compare=DIFF)
    r, res, _ = _go(tmp_path, verdict(evidence=["E1"]), gh)
    checks = res["facts"]["checks"]
    states = {c["name"]: c["state"] for c in checks["latest"]}
    assert states == {"unit": "success", "e2e": "pending", "slow": "pending"}
    assert res["facts"]["as_of_counts"]["check_runs_dropped"] == 1
    assert res["facts"]["checks_green"] is False
    assert r.returncode == 0, "pending checks wait; they don't block"
    assert res["status"] == "ready" and res["blockers"] == []
    assert res["waiting_on_checks"] is True
    assert res["pending_checks"] == ["e2e", "slow"]


def test_check_runs_failure_degrades_like_a_gh_failure(tmp_path):
    gh = fake_gh(tmp_path, _pr(), compare=DIFF)
    r, res, _ = _go(tmp_path, verdict(evidence=["E1"]), gh)
    assert r.returncode == 1
    assert res["facts"]["checks"] is None
    assert "check-runs" in res["facts"]["pr_error"]
    assert "check-runs" in res["facts"]["as_of_checks_error"]
    assert "could not be read" in res["next_step"]["missing"]


def test_compare_diff_is_used_and_clipped(tmp_path):
    diff = DIFF + ("diff --git a/src/huge.py b/src/huge.py\n+" + "h" * 45000 + "\n")
    gh = fake_gh(tmp_path, _pr(), check_runs=GREEN, compare=diff)
    _, res, prompt = _go(tmp_path, verdict(evidence=["E1"]), gh)
    sec = prompt[prompt.index("=== THE CHANGE ==="):prompt.index("=== MECHANICAL FACTS ===")]
    assert "PULL REQUEST DIFF" in sec and "AS_OF_CHANGE" in sec
    assert "h" * 100 not in sec and "[1 of 2 files cut" in sec
    assert res["evidence_stats"]["change"]["source"] == "gh pr diff"
    log = _gh_log(tmp_path)
    assert ("api repos/example/app/compare/main...%s -H Accept: "
            "application/vnd.github.diff" % SHA5) in log
    assert res["facts"]["production_files"] == ["src/export.py", "src/huge.py"]


def test_compare_failure_falls_back_to_session_edits(tmp_path):
    gh = fake_gh(tmp_path, _pr(), check_runs=GREEN)
    _, res, prompt = _go(tmp_path, verdict(evidence=["E1"]), gh)
    sec = prompt[prompt.index("=== THE CHANGE ==="):prompt.index("=== MECHANICAL FACTS ===")]
    assert "SESSION EDITS" in sec and "/repo/src/export.py" in sec
    stats = res["evidence_stats"]["change"]
    assert stats["source"] == "session edits"
    assert "compare" in stats["pr_diff_error"]


def test_unknown_merge_state_does_not_trip_the_conflict_floor(tmp_path):
    gh = fake_gh(tmp_path, _pr(), check_runs=GREEN, compare=DIFF)
    r, res, prompt = _go(tmp_path, verdict(evidence=["E1"]), gh)
    assert r.returncode == 0 and res["overrides"] == []
    f = res["facts"]
    assert f["merge_state"] == {"mergeStateStatus": None, "mergeable": None}
    assert f["review_decision"] is None
    assert f["merge_state_unknown"] is True
    assert f["awaiting_approval_only"] is False and f["behind_base"] is False
    assert '"merge_state_unknown": true' in prompt


def test_live_pr_still_reports_known_merge_state(tmp_path):
    gh = fake_gh(tmp_path, _pr(statusCheckRollup=[]), diff=DIFF)
    out = tmp_path / "r.json"
    run_ready(["--transcript", _session(tmp_path), "--pr", PR, "--judge-cmd",
               judge_cmd(tmp_path, verdict(evidence=["E1"])), "--out", out],
              tmp_path / "data", gh)
    res = json.loads(out.read_text())
    assert res["facts"]["merge_state_unknown"] is False
    assert res["blockers"] == ["mechanical"]
    assert "merge conflicts" in res["next_step"]["missing"]


def test_no_commit_before_the_time_continues_without_pr_data(tmp_path):
    gh = fake_gh(tmp_path, _pr(commits=[
        {"oid": SHA20, "committedDate": ts(20), "messageHeadline": "LATER"}]),
        check_runs=GREEN, compare=DIFF)
    r, res, prompt = _go(tmp_path, verdict(evidence=["E1"]), gh)
    assert res["blockers"] == [], "a missing intent is a note and holds nothing"
    assert [(g["kind"], g["note"], g["documented"]) for g in res["gaps"]] == [("fit", True, None)]
    f = res["facts"]
    assert f["as_of_status"] == "not_opened"
    assert f["intent_stated"] is False
    assert "no commits at or before" in f["pr_error"]
    assert f["pr"] is None and f["checks_green"] is None
    assert "LATER" not in prompt
    assert "check-runs" not in _gh_log(tmp_path)
    assert res["evidence_stats"]["change"]["source"] == "session edits"


def test_as_of_without_pr_is_a_usage_error(tmp_path):
    r = run_ready(["--transcript", _session(tmp_path), "--as-of", AS_OF,
                   "--judge-cmd", "echo nope"], tmp_path / "data")
    assert r.returncode == 2
    assert "--as-of needs --pr" in r.stderr
    r = run_ready(["--transcript", _session(tmp_path), "--pr", PR, "--as-of",
                   "yesterday", "--judge-cmd", "echo nope"], tmp_path / "data")
    assert r.returncode == 2 and "ISO 8601" in r.stderr


def test_precedents_are_gone(tmp_path):
    f = tmp_path / "d.jsonl"
    f.write_text('{"outcome": "accepted", "summary": "x"}\n')
    r = run_ready(["--transcript", _session(tmp_path), "--precedents", f,
                   "--judge-cmd", "echo nope"], tmp_path / "data")
    assert r.returncode == 2 and "unrecognized arguments" in r.stderr
    assert "PAST DECISIONS" not in rc.READY_PROMPT
    assert "past decisions" not in rc.READY_PROMPT.lower()
    out = tmp_path / "r.json"
    run_ready(["--transcript", _session(tmp_path), "--out", out, "--judge-cmd",
               judge_cmd(tmp_path, verdict(evidence=["E1"]))], tmp_path / "data")
    res = json.loads(out.read_text())
    assert "precedents_file" not in res and "precedents_used" not in res


def test_prompt_mechanical_unknown_sentence():
    p = rc.READY_PROMPT
    s = ("When the mechanical facts say the merge state is unknown, judge "
         "mechanical on the check results alone.")
    assert s in p
    assert p.index("STEP 4. MECHANICAL.") < p.index(s) < p.index("CHOOSE A STATUS.")


def test_inline_review_comments_after_the_time_are_left_out(tmp_path):
    inline = json.dumps([
        {"id": 1, "user": {"login": "bot[bot]"}, "path": "src/export.py", "line": 3,
         "created_at": ts(6), "body": "EARLY INLINE"},
        {"id": 2, "user": {"login": "bot[bot]"}, "path": "src/export.py", "line": 4,
         "created_at": ts(30), "body": "LATE INLINE"}])
    gh = fake_gh(tmp_path, _pr(), check_runs=GREEN, compare=DIFF,
                 review_comments=inline)
    _, _, prompt = _go(tmp_path, verdict(evidence=["E1"]), gh)
    pr_sec = prompt[prompt.index("=== PULL REQUEST ==="):prompt.index("=== TASK ===")]
    assert "INLINE REVIEW COMMENTS (1, newest first):" in pr_sec
    assert "EARLY INLINE" in pr_sec and "LATE INLINE" not in pr_sec


def test_a_check_carries_its_summary_only_once_it_completed(tmp_path):
    done = dict(_run_obj("unit", ts(7), ts(8), "success"),
                output={"title": "Unit", "summary": "DONE SUMMARY"})
    running = dict(_run_obj("e2e", ts(9), ts(15), "failure"),
                   output={"title": "E2E", "summary": "LATER SUMMARY"})
    gh = fake_gh(tmp_path, _pr(), check_runs=_run_page(done, running), compare=DIFF)
    _, res, _ = _go(tmp_path, verdict(evidence=["E1"]), gh)
    texts = {c["name"]: c["text"] for c in res["facts"]["checks"]["latest"]}
    assert texts == {"unit": "Unit DONE SUMMARY", "e2e": ""}
    assert "/status" not in _gh_log(tmp_path)


def _edits_page(*nodes, more=False):
    return json.dumps({"data": {"repository": {"pullRequest": {"userContentEdits": {
        "pageInfo": {"hasNextPage": more, "endCursor": "c1" if more else None},
        "nodes": [{"editedAt": when, "diff": text} for when, text in nodes]}}}}})


def _renames_page(*events):
    return json.dumps({"data": {"repository": {"pullRequest": {"timelineItems": {
        "pageInfo": {"hasNextPage": False, "endCursor": None},
        "nodes": [{"createdAt": when, "previousTitle": prev, "currentTitle": cur}
                  for when, prev, cur in events]}}}}})


def _pr_sec(prompt):
    return prompt[prompt.index("=== PULL REQUEST ==="):prompt.index("=== TASK ===")]


def test_body_and_title_are_the_text_at_the_time(tmp_path):
    edits = (_edits_page((ts(30), "BODY V3 LATER"), more=True) + "\n"
             + _edits_page((ts(8), "BODY V2 AT TIME"), (ts(0), "BODY V1")))
    renames = _renames_page((ts(8), "First title", "Mid title"),
                            (ts(30), "Mid title", "Final title"))
    gh = fake_gh(tmp_path, _pr(title="Final title", body="BODY V3 LATER"),
                 check_runs=GREEN, compare=DIFF, body_edits=edits, renames=renames)
    _, res, prompt = _go(tmp_path, verdict(evidence=["E1"]), gh)
    f = res["facts"]
    assert f["as_of_body_source"] == "history" and f["as_of_title_source"] == "history"
    assert "as_of_text_error" not in f
    pr_sec = _pr_sec(prompt)
    assert "BODY (as it stood at the as-of time):\nBODY V2 AT TIME" in pr_sec
    assert "TITLE (as it stood at the as-of time): Mid title" in pr_sec
    assert "BODY V3" not in pr_sec and "Final title" not in pr_sec
    log = _gh_log(tmp_path)
    assert log.count("api graphql --paginate") == 2
    assert "-F number=7" in log and "-f owner=example" in log


def test_history_that_starts_after_the_time_gives_the_oldest_text(tmp_path):
    edits = _edits_page((ts(30), "BODY LATE"), (ts(20), "BODY EARLIEST KNOWN"))
    renames = _renames_page((ts(20), "Title before", "Title after"))
    gh = fake_gh(tmp_path, _pr(title="Title after"), check_runs=GREEN, compare=DIFF,
                 body_edits=edits, renames=renames)
    _, res, prompt = _go(tmp_path, verdict(evidence=["E1"]), gh)
    pr_sec = _pr_sec(prompt)
    assert "BODY (as it stood at the as-of time):\nBODY EARLIEST KNOWN" in pr_sec
    assert "TITLE (as it stood at the as-of time): Title before" in pr_sec
    assert res["facts"]["as_of_body_source"] == "history"


def test_a_pr_never_edited_keeps_its_text_as_the_text_at_the_time(tmp_path):
    gh = fake_gh(tmp_path, _pr(title="Only title", body="ONLY BODY"), check_runs=GREEN,
                 compare=DIFF, body_edits=_edits_page(), renames=_renames_page())
    _, res, prompt = _go(tmp_path, verdict(evidence=["E1"]), gh)
    f = res["facts"]
    assert f["as_of_body_source"] == "unedited" and f["as_of_title_source"] == "unedited"
    pr_sec = _pr_sec(prompt)
    assert "BODY (as it stood at the as-of time):\nONLY BODY" in pr_sec
    assert "TITLE (as it stood at the as-of time): Only title" in pr_sec


def test_text_that_cannot_be_recovered_stays_current_and_says_so(tmp_path):
    edits = _edits_page((ts(30), "BODY NOW"), (ts(8), None))
    gh = fake_gh(tmp_path, _pr(title="Title now", body="BODY NOW"), check_runs=GREEN,
                 compare=DIFF, body_edits=edits)
    _, res, prompt = _go(tmp_path, verdict(evidence=["E1"]), gh)
    f = res["facts"]
    assert f["as_of_body_source"] == "current" and f["as_of_title_source"] == "current"
    assert "the history entry at %s has no text" % ts(8) in f["as_of_text_error"]
    assert "gh api graphql failed" in f["as_of_text_error"]
    pr_sec = _pr_sec(prompt)
    assert ("BODY (current text; it may be newer than the as-of time):\nBODY NOW"
            in pr_sec)
    assert "TITLE (current text; it may be newer than the as-of time): Title now" in pr_sec


def test_text_history_is_read_from_an_enterprise_host(tmp_path):
    url = "https://ghe.example.com/example/app/pull/7"
    gh = fake_gh(tmp_path, _pr(url=url), check_runs=GREEN, compare=DIFF,
                 body_edits=_edits_page(), renames=_renames_page())
    out = tmp_path / "r.json"
    run_ready(["--transcript", _session(tmp_path), "--pr", url, "--as-of", AS_OF,
               "--judge-cmd", judge_cmd(tmp_path, verdict(evidence=["E1"])),
               "--out", out], tmp_path / "data", gh)
    graphql = [l for l in _gh_log(tmp_path).splitlines() if l.startswith("api graphql")]
    assert len(graphql) == 2 and all(l.endswith("--hostname ghe.example.com")
                                     for l in graphql)
    assert json.loads(out.read_text())["facts"]["as_of_body_source"] == "unedited"


def test_without_as_of_the_text_history_is_not_read(tmp_path):
    gh = fake_gh(tmp_path, _pr(), diff=DIFF, body_edits=_edits_page((ts(8), "OLD")))
    out = tmp_path / "r.json"
    run_ready(["--transcript", _session(tmp_path), "--pr", PR, "--judge-cmd",
               judge_cmd(tmp_path, verdict(evidence=["E1"])), "--out", out],
              tmp_path / "data", gh)
    assert "RENAMED_TITLE_EVENT" not in _gh_log(tmp_path)
    assert "as_of_body_source" not in json.loads(out.read_text())["facts"]
