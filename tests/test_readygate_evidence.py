"""Ready check: evidence collection from the transcript, the budget, and the
mechanical facts computed in code. No model involved."""
import os

from test_readygate_helpers import make_transcript, ts, ready_check as rc


def _parse(tmp_path, items):
    return rc.parse_transcript(str(make_transcript(tmp_path / "t.jsonl", items)))


def test_items_are_numbered_in_order_with_timestamps_and_status(tmp_path):
    p = _parse(tmp_path, [
        ("user", "Add an export button.", 0),
        ("bash", "ls src", True, "export.py", 1),
        ("edit", "/repo/src/export.py", 2),
        ("agent", "review the diff", True, "No findings.", 3),
        ("bash", "python3 -m pytest", False, "1 failed", 4),
    ])
    items = p["items"]
    assert [i["id"] for i in items] == ["E1", "E2", "E3"]
    assert [i["kind"] for i in items] == ["bash", "agent", "bash"]
    assert items[0]["command"] == "ls src" and items[0]["output"] == "export.py"
    assert items[1]["command"] == "review the diff"
    assert items[1]["output"] == "No findings."
    assert [i["ok"] for i in items] == [True, True, False]
    assert items[2]["ts"] == ts(4)
    assert p["edits"] == [{"path": "/repo/src/export.py", "ts": ts(2),
                           "epoch": rc.to_epoch(ts(2))}]


def test_task_is_the_first_two_real_user_messages(tmp_path):
    p = _parse(tmp_path, [
        ("raw", {"type": "user", "isMeta": True, "timestamp": ts(0),
                 "message": {"content": "Base directory for this skill"}}),
        ("user", "<command-name>/clear</command-name>", 0),
        ("user", "Fix the login bug.", 1),
        ("bash", "ls", True, "x", 2),
        ("user", [{"type": "text", "text": "Also keep the old flag."}], 3),
        ("user", "Third message is not part of the task.", 4),
    ])
    assert [t["text"] for t in p["task"]] == ["Fix the login bug.",
                                               "Also keep the old flag."]


def test_task_and_outputs_are_clipped(tmp_path):
    long_out = "HEAD" + "x" * 5000 + "3 passed"
    p = _parse(tmp_path, [("user", "y" * 9000, 0),
                          ("bash", "c" * 900, True, long_out, 1)])
    text = rc.render_item(p["items"][0])
    assert "HEAD" in text and "3 passed" in text and "elided" in text
    assert len(rc.render_task(p["task"])) < 3200


def test_background_result_attaches_to_its_call(tmp_path):
    p = _parse(tmp_path, [
        ("agent", "run the e2e suite", True, "Async agent launched", 1),
        ("notify", 1, "12 passed, 0 failed", 5),
    ])
    assert "12 passed, 0 failed" in p["items"][0]["output"]
    assert p["task"] == []


def test_last_three_assistant_messages(tmp_path):
    p = _parse(tmp_path, [("text", "m%d" % i, i) for i in range(5)])
    out = rc.render_last(p["assistant"])
    assert "m2" in out and "m3" in out and "m4" in out
    assert "m1" not in out


def test_missing_transcript_is_an_input_error(tmp_path):
    try:
        rc.parse_transcript(str(tmp_path / "nope.jsonl"))
    except rc.InputError:
        return
    raise AssertionError("expected InputError")


# --- budget ---------------------------------------------------------------

def test_budget_keeps_every_run_like_item_then_the_newest(tmp_path):
    items = [("user", "task", 0)]
    items.append(("bash", "python3 -m pytest tests/", True, "5 passed", 1))
    for m in range(2, 30):
        items.append(("bash", "cat file%d.txt" % m, True, "z" * 1400, m))
    items.append(("bash", "git commit -m wip", True, "1 file changed", 30))
    items.append(("bash", "./scripts/smoke.sh", True, "smoke ok", 31))
    items.append(("bash", "cat newest.txt", True, "z" * 1400, 32))
    p = _parse(tmp_path, items)
    kept, rendered, dropped = rc.select_items(p["items"], 0, 8000)
    ids = [k["id"] for k in kept]
    assert "E1" in ids, "the pytest run was dropped"
    assert "E30" in ids, "the git commit was dropped"
    assert "E31" in ids, "the script run was dropped"
    assert "E32" in ids, "the newest item was dropped before older ones"
    assert "E2" not in ids, "an old read-only item survived over newer ones"
    assert dropped == len(p["items"]) - len(kept) > 0
    assert ids == sorted(ids, key=lambda i: int(i[1:])), "order not preserved"


def test_no_drop_under_budget(tmp_path):
    p = _parse(tmp_path, [("bash", "ls", True, "a", 1),
                          ("bash", "cat a", True, "b", 2)])
    kept, _, dropped = rc.select_items(p["items"], 0, 150000)
    assert dropped == 0 and len(kept) == 2


def test_run_like_classification():
    for cmd in ["python3 -m pytest -q", "npx playwright test", "prove 'x' -- ls",
                "gh pr checks 12", "git push origin feat", "curl -s http://x",
                "bash scripts/run.sh", "./bin/pg-ready --transcript t",
                "uv run pytest", "pnpm run e2e", "make test"]:
        assert rc.is_run_like(cmd), cmd
    for cmd in ["ls -la", "cat README.md", "grep -rn foo src", "git status",
                "git diff", "echo 'pytest'"]:
        assert not rc.is_run_like(cmd), cmd


# --- last change ----------------------------------------------------------

def test_last_change_ignores_test_and_doc_paths(tmp_path):
    p = _parse(tmp_path, [
        ("edit", "/repo/src/export.py", 2),
        ("bash", "./run-export.sh", True, "saved out.csv", 3),
        ("edit", "/repo/tests/test_export.py", 4),
        ("edit", "/repo/src/export.spec.ts", 5),
        ("edit", "/repo/src/__tests__/a.js", 6),
        ("edit", "/repo/e2e/flow.ts", 7),
        ("edit", "/repo/docs/guide.txt", 8),
        ("write", "/repo/CHANGELOG.md", 9),
        ("bash", "ls", True, "x", 10),
    ])
    f = rc.compute_facts(p, None, None, None)
    assert f["last_change_ts"] == "2026-11-20T10:02:00Z"
    assert f["last_change_source"] == "edit /repo/src/export.py"
    assert f["runs_after_last_change"] == ["E1", "E2"]


def test_last_change_does_not_treat_latest_as_a_test_word(tmp_path):
    p = _parse(tmp_path, [("bash", "./run.sh", True, "ok", 1),
                          ("edit", "/repo/src/latest.py", 4)])
    f = rc.compute_facts(p, None, None, None)
    assert f["last_change_ts"] == "2026-11-20T10:04:00Z"
    assert f["runs_after_last_change"] == []


def test_last_change_ignores_pr_commits_but_lists_them(tmp_path):
    p = _parse(tmp_path, [("edit", "/repo/src/a.py", 2),
                          ("bash", "./run.sh", True, "ok", 3)])
    pr = {"commits": [{"oid": "aaaa1111bbbb", "committedDate": "2026-11-20T10:05:00Z",
                       "messageHeadline": "record proven edits"}],
          "statusCheckRollup": []}
    f = rc.compute_facts(p, "https://x/pull/1", pr, None)
    assert f["last_change_ts"] == "2026-11-20T10:02:00Z"
    assert f["last_change_source"] == "edit /repo/src/a.py"
    assert f["runs_after_last_change"] == ["E1"]
    assert f["pr_commits"] == [{"oid": "aaaa1111bb", "date": "2026-11-20T10:05:00Z",
                                "headline": "record proven edits"}]


def test_production_changed_from_session_edits(tmp_path):
    docs_only = _parse(tmp_path, [("edit", "/repo/README.md", 1),
                                  ("edit", "/repo/tests/test_a.py", 2)])
    f = rc.compute_facts(docs_only, None, None, None)
    assert f["production_changed"] is False and f["production_files"] == []
    p = _parse(tmp_path, [("edit", "/repo/README.md", 1),
                          ("edit", "/repo/src/a.py", 2)])
    f = rc.compute_facts(p, None, None, None)
    assert f["production_changed"] is True
    assert f["production_files"] == ["/repo/src/a.py"]
    assert f["production_source"] == "session edits"


def test_production_changed_prefers_pr_files(tmp_path):
    p = _parse(tmp_path, [("edit", "/repo/src/a.py", 2)])
    pr = {"files": [{"path": "docs/guide.md"}, {"path": "tests/test_x.py"}]}
    f = rc.compute_facts(p, "https://x/pull/1", pr, None)
    assert f["production_changed"] is False
    assert f["production_source"] == "pr files"
    pr = {"files": [{"path": "lib/core.py"}]}
    assert rc.compute_facts(p, "https://x/pull/1", pr, None)["production_files"] == [
        "lib/core.py"]


def test_approval_behind_and_draft_facts(tmp_path):
    p = _parse(tmp_path, [("bash", "ls", True, "x", 1)])
    green = [{"name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS"}]
    base = {"statusCheckRollup": green, "mergeable": "MERGEABLE",
            "reviewDecision": "REVIEW_REQUIRED", "mergeStateStatus": "BLOCKED",
            "isDraft": False}
    f = rc.compute_facts(p, "https://x/pull/1", base, None)
    assert f["awaiting_approval_only"] is True
    assert f["behind_base"] is False and f["is_draft"] is False
    for change in ({"reviewDecision": "APPROVED"}, {"mergeable": "CONFLICTING"},
                   {"statusCheckRollup": []}):
        f = rc.compute_facts(p, "https://x/pull/1", dict(base, **change), None)
        assert f["awaiting_approval_only"] is False, change
    f = rc.compute_facts(p, "https://x/pull/1",
                         dict(base, mergeStateStatus="BEHIND", isDraft=True), None)
    assert f["behind_base"] is True and f["is_draft"] is True


# --- PR-scoped evidence ------------------------------------------------------

def test_pr_terms():
    pr = {"headRefName": "feat/export",
          "files": [{"path": "src/export_csv.py"}, {"path": "src/a.py"}]}
    assert rc.pr_terms("https://github.com/o/r/pull/42", pr) == [
        "pull/42", "feat/export", "export_csv.py"]


def test_budget_keeps_items_that_mention_the_pr(tmp_path):
    items = [("user", "task", 0)]
    items.append(("bash", "cat notes.txt", True, "see pull/42 " + "z" * 1300, 1))
    items.append(("agent", "review export_csv.py", True, "z" * 1400, 2))
    items.append(("bash", "git log feat/export", True, "z" * 1400, 3))
    items.append(("bash", "cat a.py", True, "z" * 1400, 4))
    for m in range(5, 30):
        items.append(("bash", "cat file%d.txt" % m, True, "z" * 1400, m))
    p = _parse(tmp_path, items)
    terms = rc.pr_terms("https://github.com/o/r/pull/42", {
        "headRefName": "feat/export",
        "files": [{"path": "src/export_csv.py"}, {"path": "src/a.py"}]})
    kept, _, _ = rc.select_items(p["items"], 0, 8000, terms)
    ids = [k["id"] for k in kept]
    assert {"E1", "E2", "E3"} <= set(ids), ids
    assert "E4" not in ids, "a short basename (a.py) must not pin an item"
    assert "E29" in ids, "the newest items no longer fill the budget"
    kept, _, _ = rc.select_items(p["items"], 0, 8000)
    assert "E1" not in {k["id"] for k in kept}


def test_artifacts_list_files_and_tail_newest_md(tmp_path):
    d = tmp_path / "art"
    d.mkdir()
    for i in range(7):
        f = d / ("note%d.md" % i)
        f.write_text("start%d " % i + "q" * 7000 + " end%d" % i)
        os.utime(f, (1000 + i, 1000 + i))
    (d / "shot.png").write_bytes(b"\x89PNG")
    arts = rc.read_artifacts([str(d)])
    text = rc.render_artifacts(arts)
    assert "shot.png" in text
    assert "end6" in text and "end2" in text and "end1" not in text
    assert "start6" not in text, "kept the head instead of the tail"


def test_test_runner_config_files_are_not_production():
    for p in ("src/app/scripts/vitest.config.ts", "jest.config.js",
              "web/playwright.config.ts", "pkg/conftest.py", "pytest.ini"):
        assert rc.is_test_or_doc(p), p
    for p in ("src/app/scripts/build.config.ts", "src/vitest-helpers/runner.ts",
              "config/latest.config.ts"):
        assert not rc.is_test_or_doc(p), p
