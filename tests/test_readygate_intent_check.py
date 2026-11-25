"""Ready check: code checks the Intent block's timing, its confirmation, and
whether the pull request's block matches the session's. No model decides."""
import json

from test_readygate_helpers import (
    check_run, fake_gh, judge_cmd, make_transcript, pr_json, ready_check as rc,
    run_ready, ts, verdict)
from test_readygate_helper_records import make_helper
import intent as intentlib

PR = "https://github.com/example/app/pull/7"


def block(goal="let a person save the table as a CSV file", confirmed="yes",
          target="example/app into main"):
    return "\n".join([
        "## Intent", intentlib.BLOCK_START, "- Goal: %s" % goal,
        "- Smallest change: one export handler", "- Out of scope: the importer",
        "- Target: %s" % target, "- Confirmed: %s" % confirmed, intentlib.BLOCK_END])


def _write(path, content, minute, tid):
    return [("raw", {"type": "assistant", "timestamp": ts(minute), "message": {
                "role": "assistant", "content": [{"type": "tool_use", "id": tid,
                                                  "name": "Write", "input": {
                                                      "file_path": path,
                                                      "content": content}}]}}),
            ("raw", {"type": "user", "timestamp": ts(minute), "message": {
                "role": "user", "content": [{"type": "tool_result", "tool_use_id": tid,
                                             "content": "ok"}]}})]


def _not_a_person(minute):
    return [("raw", {"type": "user", "timestamp": ts(minute), "message": {
                "role": "user", "content": "<system-reminder>yes</system-reminder>"}}),
            ("raw", {"type": "user", "timestamp": ts(minute), "promptSource": "system",
                     "message": {"role": "user", "content": "yes, go ahead"}}),
            ("raw", {"type": "user", "timestamp": ts(minute), "isMeta": True,
                     "message": {"role": "user", "content": "yes"}}),
            ("raw", {"type": "user", "timestamp": ts(minute), "isSidechain": True,
                     "message": {"role": "user", "content": "yes"}})]


def _go(tmp_path, items, extra=(), gh=None, pr=None):
    tr = make_transcript(tmp_path / "s.jsonl", [("user", "Add export.", 0)] + items)
    if pr is not None:
        gh = gh or fake_gh(tmp_path, pr)
        extra = ["--pr", PR] + list(extra)
    out = tmp_path / "r.json"
    r = run_ready(["--transcript", tr, "--out", out, "--judge-cmd",
                   judge_cmd(tmp_path, verdict(evidence=["E1"]))] + list(extra),
                  tmp_path / "data", gh)
    return r, json.loads(out.read_text())


RUN = ("bash", "./export.sh --real", True, "wrote out.csv", 9)


def test_a_block_before_the_first_edit_is_before_work(tmp_path):
    _, res = _go(tmp_path, [("text", block(), 1), ("user", "Yes, go.", 2),
                            ("edit", "/repo/src/export.py", 5), RUN])
    f = res["facts"]
    assert f["intent_timing"] == "before_work"
    assert f["intent_timing_evidence"] == {"intent": "L2", "work": "L4",
                                           "work_path": "/repo/src/export.py"}
    assert f["intent_confirmation"] == {"claimed": "yes", "verified": "yes",
                                        "why": "a person wrote at L3, after the block at L2",
                                        "evidence": "L3"}
    assert f["intent_confirmed"] == "yes"
    assert not [o for o in res["overrides"] if o["rule"] == "late_intent"]


def test_a_block_after_the_first_edit_is_late_and_not_confirmed(tmp_path):
    r, res = _go(tmp_path, [("edit", "/repo/src/export.py", 1), ("text", block(), 3),
                            ("user", "Yes, that's it.", 4), RUN])
    f = res["facts"]
    assert f["intent_timing"] == "after_work"
    assert f["intent_confirmed"] == "assumed"
    assert f["intent_confirmation"]["why"] == "the block was written after the work started"
    text = ("The Intent block was written after the work started (first edit to "
            "/repo/src/export.py at L2, block at L4), so it can't show that the work "
            "matches what was asked.")
    [g] = [g for g in res["gaps"] if g["text"] == text]
    assert (g["kind"], g["documented"], g["note"], g["source"]) == ("fit", None, True, "code")
    assert "late_intent" in [o["rule"] for o in res["overrides"]]
    assert res["blockers"] == [] and res["status"] == "ready"
    assert ("Intent: written after the work started; confirmed: assumed (the block was "
            "written after the work started).") in r.stdout.splitlines()


def test_a_session_block_for_another_repository_is_not_this_prs_intent(tmp_path):
    pr = pr_json([check_run("unit")], body="Adds export.")
    other = block(target="example/linter into main")
    _, res = _go(tmp_path, [("text", other, 1), ("edit", "/repo/src/export.py", 2), RUN], pr=pr)
    f = res["facts"]
    assert f["intent_stated"] is False and f["intent_other_target"] == "example/linter into main"
    assert f["intent"]["goal"] == "" and f["intent_timing"] == "none"
    assert [g["text"] for g in res["gaps"]] == [rc.NO_INTENT_TEXT] and res["blockers"] == []
    for target in ("example/app into main", "app into main",
                   "https://github.com/example/app into main", "Example/App into release"):
        _, res = _go(tmp_path, [("text", block(target=target), 1),
                                ("edit", "/repo/src/export.py", 2), RUN], pr=pr)
        assert res["facts"]["intent_stated"] is True, target
        assert res["facts"]["intent_other_target"] is None
    assert rc.intent_targets({"target": "team/app into main"}, PR) is True
    assert rc.intent_targets({"target": ""}, PR) is True
    assert rc.intent_targets({"target": "app-tools into main"}, PR) is False


def test_no_edit_is_no_work_seen_and_no_block_is_none(tmp_path):
    _, res = _go(tmp_path, [("text", block(), 1), RUN])
    assert res["facts"]["intent_timing"] == "no_work_seen"
    _, res = _go(tmp_path, [("edit", "/repo/src/export.py", 1), RUN])
    assert res["facts"]["intent_timing"] == "none"
    assert res["facts"]["intent_timing_evidence"] is None


def test_scratch_and_notes_writes_and_the_block_file_are_not_work(tmp_path):
    items = (_write("/tmp/plan.md", "scratch", 1, "w1")
             + _write("/repo/notes/today.md", "notes", 2, "w2")
             + _write("/repo/INTENT.md", block(), 3, "w3")
             + [("edit", "/repo/src/export.py", 5), RUN])
    _, res = _go(tmp_path, items)
    f = res["facts"]
    assert f["intent_timing"] == "before_work"
    assert f["intent_timing_evidence"]["work_path"] == "/repo/src/export.py"


def test_with_a_pr_only_its_files_are_work(tmp_path):
    items = [("edit", "/repo/tools/helper.py", 1), ("text", block(), 2),
             ("user", "Yes.", 3), ("edit", "/repo/src/export.py", 5), RUN]
    _, res = _go(tmp_path, items, pr=pr_json([check_run("unit")], body="Adds export."))
    assert res["facts"]["intent_timing"] == "before_work"
    assert res["facts"]["intent_timing_evidence"]["work_path"] == "/repo/src/export.py"


def test_a_helpers_edit_counts_as_work(tmp_path):
    items = [("agent", "write the handler", True, "done", 1), ("text", block(), 4), RUN]
    make_helper(tmp_path / "s" / "subagents", "aa1", "toolu_1",
                [("edit", "/repo/src/export.py", 2)])
    _, res = _go(tmp_path, items)
    f = res["facts"]
    assert f["intent_timing"] == "after_work"
    assert f["intent_timing_evidence"]["work"] == "E1/L1"


def test_only_a_persons_message_confirms(tmp_path):
    _, res = _go(tmp_path, [("user", "Sounds good.", 1), ("text", block(), 2)]
                 + _not_a_person(3) + [("edit", "/repo/src/export.py", 5), RUN])
    c = res["facts"]["intent_confirmation"]
    assert c["verified"] == "assumed" and c["evidence"] is None
    assert c["why"] == "no message from a person came after the block first appeared"


def test_a_block_only_in_the_pr_cannot_be_confirmed(tmp_path):
    _, res = _go(tmp_path, [("edit", "/repo/src/export.py", 5), ("user", "ok", 6), RUN],
                 pr=pr_json([check_run("unit")], body=block()))
    f = res["facts"]
    assert f["intent_source"] == "pr" and f["intent_timing"] == "before_work"
    assert f["intent_timing_evidence"]["intent"] == "PR text at %s" % ts(0)
    assert f["intent_confirmation"]["why"] == (
        "the block is only in the pull request text, and no transcript shows it, so a "
        "yes can't be checked")


def test_the_pr_history_dates_a_block_added_later(tmp_path):
    edits = json.dumps({"data": {"repository": {"pullRequest": {"userContentEdits": {
        "pageInfo": {"hasNextPage": False, "endCursor": None},
        "nodes": [{"editedAt": ts(20), "diff": block()},
                  {"editedAt": ts(0), "diff": "Adds export."}]}}}}})
    pr = pr_json([check_run("unit")], body=block())
    _, res = _go(tmp_path, [("edit", "/repo/src/export.py", 5), RUN], pr=pr,
                 gh=fake_gh(tmp_path, pr, body_edits=edits))
    f = res["facts"]
    assert f["intent_timing"] == "after_work"
    assert f["intent_timing_evidence"]["intent"] == "PR text at %s" % ts(20)


def test_as_of_ignores_what_came_later(tmp_path):
    tr_items = [("text", block(), 1), ("edit", "/repo/src/export.py", 2),
                ("user", "yes", 30)]
    tr = make_transcript(tmp_path / "s.jsonl", [("user", "Add export.", 0)] + tr_items)
    events = rc.intent_events(str(tr))
    f = rc.check_intent({"blobs": [block()]}, events, intentlib.parse(block()),
                        "transcript", None, None, ts(10))
    assert f["intent_timing"] == "before_work"
    assert f["intent_confirmation"]["verified"] == "assumed"
    f = rc.check_intent({"blobs": [block()]}, events, intentlib.parse(block()),
                        "transcript", None, None, ts(40))
    assert f["intent_confirmation"]["verified"] == "yes"


def test_a_pr_block_that_differs_from_the_session_is_a_fit_gap(tmp_path):
    items = [("text", block(target="example/app into dev"), 1), ("user", "yes", 2),
             ("edit", "/repo/src/export.py", 5), RUN]
    _, res = _go(tmp_path, items, pr=pr_json([check_run("unit")], body=block()))
    f = res["facts"]
    assert f["intent_mismatch"] == {"target": {"pr": "example/app into main",
                                               "transcript": "example/app into dev"}}
    text = ("The Intent block in the pull request doesn't match the session's: Target "
            "\"example/app into main\" in the pull request, \"example/app into dev\" in "
            "the session.")
    assert [g["kind"] for g in res["gaps"] if g["text"] == text] == ["fit"]


def test_the_receipt_records_the_intent_checks(tmp_path):
    r, res = _go(tmp_path, [("text", block(), 1), ("user", "Yes, go.", 2),
                            ("edit", "/repo/src/export.py", 5), RUN])
    assert r.returncode == 0, r.stdout + r.stderr
    rec = json.loads(open(res["receipt"]).read())
    assert rec["intent"]["intent_timing"] == "before_work"
    assert rec["intent"]["intent_confirmation"]["verified"] == "yes"
    assert r.stdout.splitlines()[-1] == (
        "Intent: written before the work started; confirmed: yes (a person wrote at L3, "
        "after the block at L2).")


# --- a block a tool printed ---------------------------------------------------------

def test_a_block_a_command_printed_is_the_intent(tmp_path):
    _, res = _go(tmp_path, [("bash", "./bin/start-run --task export", True, block(), 1),
                            ("user", "Yes.", 2), ("edit", "/repo/src/export.py", 5), RUN])
    f = res["facts"]
    assert f["intent_stated"] is True and f["intent_source"] == "tool_output"
    assert f["intent"]["goal"] == "let a person save the table as a CSV file"
    assert f["intent_timing"] == "before_work"
    assert f["intent_timing_evidence"]["intent"] == "L3"
    assert f["intent_confirmation"]["verified"] == "yes"


def test_a_command_that_only_reads_a_block_back_is_not_a_source(tmp_path):
    for cmd in ("cat notes/old-pr.md", "gh pr view 7 --json body | jq -r .body",
                "git show HEAD:PR_BODY.md | head -40"):
        _, res = _go(tmp_path, [("bash", cmd, True, block(), 1),
                                ("edit", "/repo/src/export.py", 5), RUN])
        assert res["facts"]["intent_stated"] is False, cmd
        assert res["facts"]["intent_timing"] == "none", cmd


def test_printing_an_old_pr_body_does_not_make_a_mismatch(tmp_path):
    items = [("text", block(), 1), ("user", "yes", 2),
             ("bash", "gh pr view 7 --json body", True, block(target="example/app into dev"), 3),
             ("edit", "/repo/src/export.py", 5), RUN]
    _, res = _go(tmp_path, items, pr=pr_json([check_run("unit")], body=block()))
    assert res["facts"]["intent_mismatch"] is None
    assert not [o for o in res["overrides"] if o["rule"] == "intent_mismatch"]


def test_the_last_block_wins_whoever_wrote_it(tmp_path):
    _, res = _go(tmp_path, [("text", block(goal="first goal"), 1),
                            ("bash", "./bin/start-run", True, block(goal="second goal"), 2),
                            ("edit", "/repo/src/export.py", 5), RUN])
    assert (res["facts"]["intent_source"], res["facts"]["intent"]["goal"]) == (
        "tool_output", "second goal")
    _, res = _go(tmp_path, [("bash", "./bin/start-run", True, block(goal="first goal"), 1),
                            ("text", block(goal="second goal"), 2),
                            ("edit", "/repo/src/export.py", 5), RUN])
    assert (res["facts"]["intent_source"], res["facts"]["intent"]["goal"]) == (
        "transcript", "second goal")


def test_a_block_a_helper_printed_is_not_the_sessions_intent(tmp_path):
    make_helper(tmp_path / "s" / "subagents", "aa1", "toolu_1",
                [("bash", "./bin/start-run", True, block(), 2),
                 ("text", block(goal="a helper's own goal"), 3)])
    _, res = _go(tmp_path, [("agent", "start the run", True, "started", 1),
                            ("edit", "/repo/src/export.py", 5), RUN])
    f = res["facts"]
    assert f["intent_stated"] is False and f["intent_source"] is None
    assert f["intent_timing"] == "none"
    _, res = _go(tmp_path, [("agent", "start the run", True, "started", 1),
                            ("text", block(), 4), ("edit", "/repo/src/export.py", 5), RUN])
    f = res["facts"]
    assert (f["intent_source"], f["intent_timing"]) == ("transcript", "before_work")
    assert f["intent_timing_evidence"]["intent"] == "L4"


def test_a_file_read_tool_result_is_not_a_source(tmp_path):
    read = [("raw", {"type": "assistant", "timestamp": ts(1), "message": {
                "role": "assistant", "content": [{"type": "tool_use", "id": "r1",
                                                  "name": "Read",
                                                  "input": {"file_path": "/repo/PR.md"}}]}}),
            ("raw", {"type": "user", "timestamp": ts(1), "message": {
                "role": "user", "content": [{"type": "tool_result", "tool_use_id": "r1",
                                             "content": block()}]}})]
    _, res = _go(tmp_path, read + [("edit", "/repo/src/export.py", 5), RUN])
    assert res["facts"]["intent_stated"] is False


def test_reads_back():
    for cmd in ("cat a.md", "cat a.md | grep Goal", "gh pr view 7", "gh api repos/o/r/pulls/7",
                "git log -1", "sed -n 1,20p body.md",
                "gh pr view 7 --json body | python3 -c 'import sys; print(sys.stdin.read())'",
                "python3 - <<'EOF'\nimport os\nos.system('gh pr view 7')\nEOF"):
        assert rc.reads_back(cmd), cmd
    for cmd in ("./bin/start-run", "python3 tools/intent.py render", "gh pr create -F b.md",
                "cat a.md && ./bin/start-run", "echo hi"):
        assert not rc.reads_back(cmd), cmd


def test_a_sample_block_printed_early_does_not_date_a_late_intent(tmp_path):
    _, res = _go(tmp_path, [
        ("bash", "./bin/intent-tool render --goal 'a sample goal'", True,
         block(goal="a sample goal"), 1),
        ("edit", "/repo/src/export.py", 2), ("text", block(), 4), RUN],
        pr=pr_json([check_run("unit")], body=block()))
    f = res["facts"]
    assert f["intent_source"] == "pr"
    assert f["intent"]["goal"] == "let a person save the table as a CSV file"
    assert f["intent_timing"] == "after_work"
    assert f["intent_timing_evidence"]["intent"] == "L6"



def test_the_block_before_the_work_wins_over_a_later_one(tmp_path):
    _, res = _go(tmp_path, [("text", block(goal="the goal asked for"), 1),
                            ("edit", "/repo/src/export.py", 2),
                            ("text", block(goal="the goal the work turned into"), 4), RUN])
    f = res["facts"]
    assert f["intent"]["goal"] == "the goal asked for"
    assert f["intent_timing"] == "before_work"
    _, res = _go(tmp_path, [("edit", "/repo/src/export.py", 1),
                            ("text", block(goal="first after the work"), 2),
                            ("text", block(goal="second after the work"), 4), RUN])
    assert res["facts"]["intent"]["goal"] == "first after the work"
    _, res = _go(tmp_path, [("text", block(goal="first"), 1),
                            ("text", block(goal="second"), 2), RUN])
    assert res["facts"]["intent"]["goal"] == "second"


def test_a_test_run_or_a_scratch_path_is_not_an_intent(tmp_path):
    for cmd in ("python3 -m pytest tests/test_intent_tool.py -q",
                "cd /tmp/try && ./bin/start-run --task 'New ask'",
                "./bin/start-run --repo /var/folders/x/scratch-repo"):
        _, res = _go(tmp_path, [("bash", cmd, True, block(goal="New ask"), 1),
                                ("edit", "/repo/src/export.py", 5), RUN])
        assert res["facts"]["intent_stated"] is False, cmd
    _, res = _go(tmp_path, _write("/private/tmp/try/INTENT.md", block(), 1, "w1")
                 + [("edit", "/repo/src/export.py", 5), RUN])
    assert res["facts"]["intent_stated"] is False
