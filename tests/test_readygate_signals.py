"""Ready check: what reaches the judge when the record is long. The evidence
picker, the whole PR body, reviews and inline review comments, check text, and
the prompt rules for a cut record. `gh` is stubbed on PATH; no model runs."""
import json

from test_readygate_helpers import (
    INTENT_BLOCK, check_run, fake_gh, judge_cmd, make_transcript, pr_json,
    ready_check as rc, run_ready, ts, verdict)

PR = "https://github.com/example/app/pull/7"


def _parse(tmp_path, items):
    return rc.parse_transcript(str(make_transcript(tmp_path / "t.jsonl", items)))


def _ids(kept):
    return [k["id"] for k in kept]


# --- A: the evidence picker -------------------------------------------------

def test_specifics_are_the_pr_texts_own_numbers_ids_paths_tests_and_quotes():
    found = rc.pr_specifics([
        "Full suite: 12,345 passed in 61 s at commit 3fa9c1d0.\n"
        "Touched `src/export/writer.py` and tests/test_export.py::test_writes_rows.\n"
        'The log says "export finished cleanly".', None])
    for s in ("12345", "3fa9c1d0", "src/export/writer.py",
              "tests/test_export.py::test_writes_rows", "test_writes_rows",
              "export finished cleanly"):
        assert s in found, s
    assert "61" not in found and "12,345" not in found


def test_over_budget_an_item_that_carries_a_specific_is_kept_first(tmp_path):
    items = [("user", "Run the suite.", 0),
             ("bash", "tail -2 /tmp/suite.log", True,
              "12345 passed, 7 skipped\nRC=0", 1)]
    for m in range(2, 20):
        items.append(("bash", "python3 -m pytest tests/part%d" % m, True,
                      "z" * 1400, m))
    p = _parse(tmp_path, items)
    plain, _, _ = rc.select_items(p["items"], 0, 6000)
    assert "E1" not in _ids(plain), "the fixture must need the specific to keep E1"
    kept, _, dropped = rc.select_items(p["items"], 0, 6000,
                                       specifics=rc.pr_specifics(["12,345 passed"]))
    assert "E1" in _ids(kept), "the item that shows the PR's number was dropped"
    assert dropped > 0


def test_a_specific_found_in_many_items_does_not_rank(tmp_path):
    items = [("bash", "cat note%d.txt" % m, True, "build 4242 " + "z" * 1400, m)
             for m in range(1, 9)]
    items += [("bash", "cat page%d.txt" % m, True, "z" * 1411, m) for m in range(9, 13)]
    p = _parse(tmp_path, items)
    kept, _, _ = rc.select_items(p["items"], 0, 6000,
                                 specifics=rc.pr_specifics(["build 4242"]))
    assert _ids(kept) == ["E9", "E10", "E11", "E12"], "a common number outranked recency"


def test_over_budget_a_read_of_a_runs_output_beats_the_run(tmp_path):
    p = _parse(tmp_path, [
        ("bash", "python3 -m pytest -q > /tmp/run7.log 2>&1", True,
         "r" * 1400, 1),
        ("bash", "tail -3 /tmp/run7.log", True, "88 passed " + "o" * 1400, 2),
        ("bash", "ls", True, "x", 3),
    ])
    one = len(rc.render_item(p["items"][1])) + 1
    kept, _, _ = rc.select_items(p["items"], 0, one + 10)
    assert "E2" in _ids(kept), "the run's output was dropped"
    assert "E1" not in _ids(kept)


def test_an_item_too_big_to_fit_does_not_stop_smaller_ones(tmp_path):
    p = _parse(tmp_path, [
        ("bash", "cat small.txt", True, "small", 1),
        ("bash", "cat big.txt", True, "b" * 1400, 2),
        ("bash", "cat tiny.txt", True, "tiny", 3),
    ])
    small = len(rc.render_item(p["items"][0])) + len(rc.render_item(p["items"][2])) + 2
    kept, _, _ = rc.select_items(p["items"], 0, small + 5)
    assert _ids(kept) == ["E1", "E3"]


def test_a_clipped_output_keeps_the_line_that_carries_a_specific(tmp_path):
    out = "\n".join(["noise line %d %s" % (i, "n" * 60) for i in range(60)]
                    + ["x" * 400 + " SUMMARY 12345 passed " + "y" * 400]
                    + ["noise tail %d %s" % (i, "n" * 60) for i in range(60)])
    p = _parse(tmp_path, [("agent", "run the suite", True, out, 1)])
    assert "SUMMARY 12345 passed" not in rc.render_item(p["items"][0])
    text = rc.render_item(p["items"][0], ["12345"])
    assert "SUMMARY 12345 passed" in text
    assert "elided lines that carry the PR text's specifics" in text


def test_a_notification_without_a_tool_use_id_attaches_by_task_id(tmp_path):
    launch = ("Async agent launched successfully.\nagentId: a1b2c3d4e5 (internal ID)\n"
              "The agent is working in the background.")
    body = ("<task-notification>\n<task-id>a1b2c3d4e5</task-id>\n"
            "<status>completed</status>\n<result>Shipped. 5,310 passed, 0 failed."
            "</result>\n</task-notification>")
    p = _parse(tmp_path, [
        ("agent", "ship the change", True, launch, 1),
        ("raw", {"type": "user", "timestamp": ts(5), "promptSource": "system",
                 "message": {"role": "user", "content": body}}),
    ])
    assert "5,310 passed" in p["items"][0]["output"]


def test_a_long_line_is_cut_around_its_specific():
    line = "a" * 400 + " 5,310 passed " + "b" * 400
    out = rc._window(line, ["5310"], 300)
    assert "5,310 passed" in out and len(out) <= 302
    assert out.startswith("…") and out.endswith("…")


def test_id_ranges():
    assert rc.id_ranges(["E9", "E3", "E4", "E5", "E12"]) == "E3-E5, E9, E12"


def _long_session(tmp_path):
    items = [("user", "Make the export faster.", 0),
             ("edit", "/repo/src/export.py", 1),
             ("bash", "python3 -m pytest -q", True, "", 2),
             ("bash", "cat notes.txt", True, "4821 passed in 90s " + "q" * 1480, 3)]
    for m in range(4, 40):
        items.append(("bash", "cat src/mod%d.py" % m, True, "y" * 1400, m))
    items.append(("text", "Done. Full suite: 4,821 passed.", 41))
    return make_transcript(tmp_path / "t.jsonl", items)


def test_the_proof_and_the_cut_reach_the_judge(tmp_path):
    pr = pr_json([check_run("unit")],
                 body="Speeds up export.\n\nFull suite: 4,821 passed.\n\n" + INTENT_BLOCK)
    gh = fake_gh(tmp_path, pr)
    seen, out = tmp_path / "seen.txt", tmp_path / "r.json"
    r = run_ready(["--transcript", _long_session(tmp_path), "--pr", PR,
                   "--max-chars", "20000", "--out", out, "--judge-cmd",
                   judge_cmd(tmp_path, verdict(evidence=["E2"]), capture=seen)],
                  tmp_path / "data", gh)
    assert r.returncode == 0, r.stdout + r.stderr
    prompt = seen.read_text()
    assert "[E2] " in prompt and "4821 passed in 90s" in prompt
    res = json.loads(out.read_text())
    dropped = res["evidence_stats"]["items_dropped"]
    assert dropped > 0
    note = next(l for l in prompt.splitlines() if l.startswith("[THE RECORD IS CUT:"))
    cut = note.split("budget: ")[1].split(". Kept first")[0]
    assert "%d of 38 evidence items are left out" % dropped in note
    assert cut.startswith("E3-E"), cut


def test_the_default_budget_is_400000(tmp_path):
    out = tmp_path / "r.json"
    r = run_ready(["--transcript", _long_session(tmp_path), "--out", out,
                   "--judge-cmd", judge_cmd(tmp_path, verdict(evidence=["E2"]))],
                  tmp_path / "data")
    assert r.returncode in (0, 1), r.stdout + r.stderr
    stats = json.loads(out.read_text())["evidence_stats"]
    assert stats["max_chars"] == 400000 and stats["items_dropped"] == 0


# --- B, C, D: the pull request ------------------------------------------------

def _session(tmp_path):
    return make_transcript(tmp_path / "t.jsonl", [
        ("user", "Add export.", 0),
        ("edit", "/repo/src/export.py", 2),
        ("bash", "./export.sh --real", True, "wrote out.csv (12 rows)", 3),
    ])


def _judge(tmp_path, gh, extra=()):
    seen, out = tmp_path / "seen.txt", tmp_path / "r.json"
    r = run_ready(["--transcript", _session(tmp_path), "--pr", PR, "--out", out,
                   "--judge-cmd", judge_cmd(tmp_path, verdict(evidence=["E1"]),
                                            capture=seen)] + list(extra),
                  tmp_path / "data", gh)
    assert out.exists(), r.stdout + r.stderr
    prompt = seen.read_text()
    pr_sec = prompt[prompt.index("=== PULL REQUEST ==="):prompt.index("=== TASK ===")]
    return json.loads(out.read_text()), pr_sec


def test_a_body_over_githubs_limit_says_what_was_cut(tmp_path):
    body = INTENT_BLOCK + "\n" + "b" * 70000 + "BODY_END"
    _, pr_sec = _judge(tmp_path, fake_gh(tmp_path, pr_json([check_run("unit")],
                                                           body=body)))
    assert "BODY_END" not in pr_sec
    assert ("the last %d of %d characters are left out" % (len(body) - 65536, len(body))
            in pr_sec)
    assert "b" * 60000 in pr_sec


def _inline(n, login, path, line, minute, body, reply=None):
    return {"id": n, "user": {"login": login, "type": "Bot"}, "path": path,
            "line": line, "original_line": line, "created_at": ts(minute),
            "in_reply_to_id": reply, "body": body}


def test_inline_review_comments_reach_the_judge_newest_first(tmp_path):
    page1 = [_inline(11, "lint-bot[bot]", "src/export.py", 40, 5,
                     "MEDIUM: the writer never closes the file. " + "w" * 3000 + "END11")]
    page2 = [_inline(12, "lint-bot[bot]", "src/csv.py", 9, 6, "Minor: rename q."),
             _inline(13, "dev", "src/export.py", 40, 7, "Fixed in abc1234.", reply=11)]
    gh = fake_gh(tmp_path, pr_json([check_run("unit")]),
                 review_comments=json.dumps(page1) + "\n" + json.dumps(page2))
    _, pr_sec = _judge(tmp_path, gh)
    assert "api repos/example/app/pulls/7/comments --paginate" in (
        tmp_path / "gh-args.txt").read_text()
    assert "INLINE REVIEW COMMENTS (3, newest first):" in pr_sec
    assert "lint-bot[bot] on src/export.py:40, id 11" in pr_sec
    assert "w" * 3000 + "END11" in pr_sec
    assert "dev on src/export.py:40, id 13 (reply to 11)" in pr_sec
    assert pr_sec.index("id 13") < pr_sec.index("id 12") < pr_sec.index("id 11")


def test_inline_comments_that_cannot_be_read_are_named(tmp_path):
    _, pr_sec = _judge(tmp_path, fake_gh(tmp_path, pr_json([check_run("unit")])))
    assert "INLINE REVIEW COMMENTS: (could not read: gh api repos/example/app/pulls/7/" \
           "comments failed" in pr_sec


def test_reviews_are_newest_first_capped_and_cut_with_a_note(tmp_path):
    reviews = [{"author": {"login": "rev%d" % i}, "state": "COMMENTED",
                "submittedAt": ts(i), "body": "review %d" % i} for i in range(35)]
    reviews[34]["body"] = "HEAD34 " + "x" * 7000 + "TAIL34"
    _, pr_sec = _judge(tmp_path, fake_gh(tmp_path, pr_json([check_run("unit")],
                                                           reviews=reviews)))
    assert "REVIEWS (35, newest first; the 5 oldest are left out):" in pr_sec
    assert "rev34 COMMENTED" in pr_sec and "rev5 COMMENTED" in pr_sec
    assert "rev4 COMMENTED" not in pr_sec
    assert pr_sec.index("rev34 ") < pr_sec.index("rev33 ")
    assert "HEAD34" in pr_sec and "TAIL34" not in pr_sec
    assert "the last %d of %d characters are left out" % (
        len(reviews[34]["body"]) - 6000, len(reviews[34]["body"])) in pr_sec


def test_each_check_carries_its_own_text(tmp_path):
    rollup = [check_run("unit"),
              {"__typename": "StatusContext", "context": "evals", "state": "FAILURE",
               "startedAt": ts(31)}]
    runs = json.dumps({"total_count": 1, "check_runs": [
        {"name": "unit", "started_at": ts(30),
         "output": {"title": "Unit tests", "summary": "212 passed, 0 failed"}}]})
    status = json.dumps({"statuses": [
        {"context": "evals", "state": "failure",
         "description": "nightly: 4 of 9 jobs red " + "d" * 700}]})
    gh = fake_gh(tmp_path, pr_json(rollup), check_runs=runs, statuses=status)
    res, _ = _judge(tmp_path, gh)
    log = (tmp_path / "gh-args.txt").read_text()
    assert "api repos/example/app/commits/abc1234def5678/status" in log
    texts = {c["name"]: c["text"] for c in res["facts"]["checks"]["latest"]}
    assert texts["unit"] == "Unit tests 212 passed, 0 failed"
    assert texts["evals"].startswith("nightly: 4 of 9 jobs red ")
    assert "characters are left out" in texts["evals"]
    assert len(texts["evals"]) < 700
    assert "check_text_error" not in res["facts"]


def test_check_text_that_cannot_be_read_is_recorded(tmp_path):
    res, _ = _judge(tmp_path, fake_gh(tmp_path, pr_json([check_run("unit")])))
    assert "status failed" in res["facts"]["check_text_error"]
    assert res["facts"]["checks"]["latest"][0]["text"] == ""


# --- C, E: the prompt ---------------------------------------------------------

def test_the_prompt_asks_for_the_reviewers_own_severity_word():
    assert ("Read every review, inline review comment, and comment in the pull request "
            "section, bots included. Count each finding on its own, with its file and "
            "line when it has one. When you write about a finding, quote the severity "
            "word its reviewer wrote; when the reviewer wrote none, say that no severity "
            "was given. Never assign a severity yourself.") in rc.READY_PROMPT
