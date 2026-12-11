"""Ready check: a helper's own record, kept by Claude Code beside the session
as <session>/subagents/agent-<id>.jsonl and agent-<id>.meta.json, gives its run
output to the judge. Synthetic records; no model runs."""
import json

from test_readygate_helpers import (
    check_run, fake_gh, judge_cmd, make_transcript, pr_json, ready_check as rc,
    run_ready, ts, verdict)


def _read_lines(tool_id, path, output, minute):
    return [("raw", {"type": "assistant", "timestamp": ts(minute), "message": {
                "role": "assistant", "content": [{"type": "tool_use", "id": tool_id,
                                                  "name": "Read",
                                                  "input": {"file_path": path}}]}}),
            ("raw", {"type": "user", "timestamp": ts(minute), "message": {
                "role": "user", "content": [{"type": "tool_result",
                                             "tool_use_id": tool_id,
                                             "content": output}]}})]


def make_helper(folder, name, launched_by, items, description="a helper"):
    """A helper record: its lines are sidechain lines, its tool ids are its own."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / ("agent-%s.jsonl" % name)
    make_transcript(path, items)
    lines = []
    for line in path.read_text().splitlines():
        obj = json.loads(line.replace('"toolu_', '"toolu_%s_' % name))
        obj["isSidechain"] = True
        lines.append(json.dumps(obj))
    path.write_text("\n".join(lines) + "\n")
    (folder / ("agent-%s.meta.json" % name)).write_text(json.dumps({
        "agentType": "general-purpose", "description": description,
        "toolUseId": launched_by, "spawnDepth": 1}))


def _session(tmp_path, items):
    return make_transcript(tmp_path / "s.jsonl", items)


def _judge(tmp_path, transcript, extra=()):
    seen, out = tmp_path / "seen.txt", tmp_path / "r.json"
    r = run_ready(["--transcript", transcript, "--out", out, "--judge-cmd",
                   judge_cmd(tmp_path, verdict(evidence=["E1"]), capture=seen)]
                  + list(extra), tmp_path / "data")
    assert out.exists(), r.stdout + r.stderr
    return json.loads(out.read_text()), seen.read_text()


def test_a_helpers_run_output_is_evidence(tmp_path):
    tr = _session(tmp_path, [("user", "Run the suite.", 0),
                             ("agent", "run the suite", True, "All good.", 1)])
    make_helper(tmp_path / "s" / "subagents", "aa1", "toolu_1", [
        ("bash", "python3 -m pytest -q > /tmp/w/run.log", True, "", 2),
        ("bash", "ls src", True, "LS_OUTPUT", 3),
        *_read_lines("toolu_r1", "/tmp/w/run.log", "57 passed, 0 failed", 4),
        ("edit", "/repo/src/a.py", 5),
        ("bash", "./scripts/check.sh", True, "CHECK OK", 6),
    ], description="run the suite")
    res, prompt = _judge(tmp_path, tr)
    assert ("HELPER RUN by the helper launched in E1 (run the suite): BASH [ok]: "
            "python3 -m pytest -q > /tmp/w/run.log") in prompt
    assert ("HELPER RUN by the helper launched in E1 (run the suite): READ [ok]: "
            "/tmp/w/run.log") in prompt
    assert "57 passed, 0 failed" in prompt and "CHECK OK" in prompt
    assert "LS_OUTPUT" not in prompt, "a helper's plain read-only call became evidence"
    stats = res["evidence_stats"]["helpers"]
    assert stats["read"] == ["E1"] and stats["not_found"] == []
    assert stats["items_added"] == 3
    assert ("[HELPER RECORDS in %s: read for the helpers launched in E1. Their run-like "
            "calls and reads of run output are the 3 items marked HELPER RUN; each is "
            "evidence, so cite it.]" % (tmp_path / "s" / "subagents")) in prompt
    assert {"E2", "E4"} <= {r["id"] for r in res["facts"]["real_runs_seen"]}


def test_a_missing_helper_record_is_counted_but_not_flagged_to_the_judge(tmp_path):
    tr = _session(tmp_path, [("agent", "one", True, "done", 1),
                             ("agent", "two", True, "TWO RETURNED", 2)])
    make_helper(tmp_path / "s" / "subagents", "aa1", "toolu_1",
                [("bash", "make test", True, "ok", 3)])
    res, prompt = _judge(tmp_path, tr)
    assert res["evidence_stats"]["helpers"]["not_found"] == ["E2"]
    assert "E2" not in prompt.split("[HELPER RECORDS in ")[1].split("]")[0]
    assert "not found" not in prompt and "TWO RETURNED" in prompt


def test_with_no_helper_record_on_disk_the_evidence_has_no_helper_line(tmp_path):
    tr = _session(tmp_path, [("agent", "one", True, "ONE RETURNED", 1)])
    res, prompt = _judge(tmp_path, tr)
    assert res["evidence_stats"]["helpers"]["not_found"] == ["E1"]
    assert "HELPER RECORDS" not in prompt and "HELPER RUN" not in prompt
    assert "ONE RETURNED" in prompt


def test_helper_records_can_live_in_another_folder(tmp_path):
    tr = _session(tmp_path, [("agent", "one", True, "done", 1)])
    make_helper(tmp_path / "elsewhere", "aa1", "toolu_1",
                [("bash", "make test", True, "FROM ELSEWHERE", 3)])
    res, prompt = _judge(tmp_path, tr, ["--helpers-dir", tmp_path / "elsewhere"])
    assert "FROM ELSEWHERE" in prompt
    assert res["evidence_stats"]["helpers"]["read"] == ["E1"]


def test_helpers_of_helpers_are_followed_to_depth_3(tmp_path):
    folder = tmp_path / "s" / "subagents"
    tr = _session(tmp_path, [("agent", "lead", True, "done", 1)])
    make_helper(folder, "d1", "toolu_1", [("bash", "make one", True, "DEPTH1", 2),
                                          ("agent", "second", True, "x", 3)])
    make_helper(folder, "d2", "toolu_d1_2", [("bash", "make two", True, "DEPTH2", 4),
                                             ("agent", "third", True, "x", 5)])
    make_helper(folder, "d3", "toolu_d2_2", [("bash", "make three", True, "DEPTH3", 6),
                                             ("agent", "fourth", True, "x", 7)])
    make_helper(folder, "d4", "toolu_d3_2", [("bash", "make four", True, "DEPTH4", 8)])
    res, prompt = _judge(tmp_path, tr)
    assert "DEPTH1" in prompt and "DEPTH2" in prompt and "DEPTH3" in prompt
    assert "DEPTH4" not in prompt
    assert "launched in E1 > second > third (third): BASH" in prompt
    assert res["evidence_stats"]["helpers"]["read"] == [
        "E1", "E1 > second", "E1 > second > third"]


def test_as_of_leaves_out_a_helper_call_that_finished_later(tmp_path):
    folder = tmp_path / "s" / "subagents"
    p = rc.parse_transcript(str(_session(tmp_path, [("agent", "one", True, "x", 1)])))
    make_helper(folder, "aa1", "toolu_1", [("bash", "make early", True, "EARLY", 2),
                                           ("bash", "make late", True, "LATE", 30)])
    stats = rc.read_helpers(p, str(folder), ts(10))
    assert [it["output"] for it in p["items"][1:]] == ["EARLY"]
    assert stats["items_added"] == 1


def test_a_helper_run_that_carries_a_specific_wins_the_budget(tmp_path):
    items = [("user", "Run it.", 0), ("agent", "run the suite", True, "x", 1)]
    items += [("bash", "cat f%d.txt" % m, True, "y" * 1400, m) for m in range(2, 30)]
    items.append(("text", "Done: 4,567 passed.", 31))
    tr = _session(tmp_path, items)
    make_helper(tmp_path / "s" / "subagents", "aa1", "toolu_1", [
        ("bash", "python3 -m pytest", True, "4567 passed " + "q" * 1480, 2)])
    res, prompt = _judge(tmp_path, tr, ["--max-chars", "12000"])
    assert res["evidence_stats"]["items_dropped"] > 0
    assert "4567 passed" in prompt


def test_an_agents_returned_text_is_kept_to_6000_chars(tmp_path):
    p = rc.parse_transcript(str(_session(tmp_path, [
        ("agent", "review", True, "FINDINGS " + "f" * 5000 + " LAST_FINDING", 1)])))
    text = rc.render_item(p["items"][0])
    assert "LAST_FINDING" in text and "elided" not in text


def test_the_checks_name_the_head_commit_they_ran_on(tmp_path):
    tr = _session(tmp_path, [("bash", "./export.sh", True, "ok", 1)])
    out = tmp_path / "r.json"
    run_ready(["--transcript", tr, "--pr", "https://github.com/example/app/pull/7",
               "--out", out, "--judge-cmd", judge_cmd(tmp_path, verdict(evidence=["E1"]))],
              tmp_path / "data", fake_gh(tmp_path, pr_json([check_run("unit tests")])))
    assert json.loads(out.read_text())["facts"]["checks"]["head"] == "abc1234def5678"


def test_a_read_of_a_background_runs_output_file_is_kept(tmp_path):
    tr = _session(tmp_path, [("agent", "ship it", True, "x", 1)])
    make_helper(tmp_path / "s" / "subagents", "aa1", "toolu_1", [
        ("bash", "python3 -m pytest -q", True,
         "Command running in background with ID: b1. Output is being written to: "
         "/tmp/tasks/b1.output. You will be notified when it completes.", 2),
        ("bash", "cat /tmp/tasks/b1.output | tail -2", True, "BG 88 passed", 3),
        ("bash", "cat /tmp/tasks/other.output", True, "UNRELATED", 4)])
    _, prompt = _judge(tmp_path, tr)
    assert "BG 88 passed" in prompt and "UNRELATED" not in prompt


def test_over_budget_a_read_of_a_background_runs_output_beats_the_run(tmp_path):
    p = rc.parse_transcript(str(_session(tmp_path, [
        ("bash", "python3 -m pytest -q", True,
         "Output is being written to: /tmp/tasks/b2.output.", 1),
        ("bash", "tail -3 /tmp/tasks/b2.output", True, "91 passed " + "o" * 1400, 2)])))
    one = len(rc.render_item(p["items"][1])) + 1
    kept, _, _ = rc.select_items(p["items"], 0, one + 10)
    assert [k["id"] for k in kept] == ["E2"]


def test_over_budget_the_sessions_own_items_beat_plain_helper_runs(tmp_path):
    tr = _session(tmp_path, [("bash", "cat notes.txt", True, "SESSION NOTE " + "n" * 1400, 1),
                             ("agent", "run it", True, "x", 2)])
    make_helper(tmp_path / "s" / "subagents", "aa1", "toolu_2", [
        ("bash", "make test%d" % m, True, "HELPER RUN %d " % m + "h" * 1400, 3 + m)
        for m in range(6)])
    res, prompt = _judge(tmp_path, tr, ["--max-chars", "9000"])
    assert res["evidence_stats"]["items_dropped"] > 0
    assert "SESSION NOTE" in prompt
    assert "HELPER RUN 5 " in prompt and "HELPER RUN 0 " not in prompt


def test_as_of_judges_a_helper_call_by_when_its_result_came_back(tmp_path):
    folder = tmp_path / "s" / "subagents"
    p = rc.parse_transcript(str(_session(tmp_path, [("agent", "one", True, "x", 1)])))
    make_helper(folder, "aa1", "toolu_1", [
        ("raw", {"type": "assistant", "timestamp": ts(5), "message": {
            "role": "assistant", "content": [{"type": "tool_use", "id": "toolu_slow",
                                              "name": "Bash",
                                              "input": {"command": "make test"}}]}}),
        ("raw", {"type": "user", "timestamp": ts(30), "message": {
            "role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_slow",
                                         "content": "FINISHED LATE"}]}})])
    rc.read_helpers(p, str(folder), ts(10))
    assert [it["output"] for it in p["items"][1:]] == []
    rc.read_helpers(p, str(folder), ts(40))
    assert [it["output"] for it in p["items"][1:]] == ["FINISHED LATE"]
