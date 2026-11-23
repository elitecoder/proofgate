"""Ready check: past decisions, THE CHANGE section, and whole-record facts."""
import json

from test_readygate_helpers import (
    check_run, fake_gh, judge_cmd, make_transcript, pr_json, ready_check as rc,
    run_ready, ts, verdict)

PR = "https://github.com/example/app/pull/7"


def _tool(tid, name, inp, minute, ok=True, output="ok"):
    """Raw transcript lines for one tool call and its result."""
    return [
        ("raw", {"type": "assistant", "timestamp": ts(minute), "message": {
            "role": "assistant", "content": [
                {"type": "tool_use", "id": tid, "name": name, "input": inp}]}}),
        ("raw", {"type": "user", "timestamp": ts(minute), "message": {
            "role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tid, "content": output,
                 "is_error": not ok}]}}),
    ]


def _session(tmp_path, extra=()):
    items = [("user", "Add an export button.", 0)]
    items += _tool("e1", "Edit", {"file_path": "/repo/src/export.py",
                                  "old_string": "OLD_LINE", "new_string": "NEW_LINE"}, 2)
    items += [("bash", "./export.sh --real", True, "wrote out.csv", 3)]
    items += list(extra)
    items += [("text", "Export works.", 9)]
    return make_transcript(tmp_path / "t.jsonl", items)


def _run(tmp_path, reply, extra=(), transcript=None, path_prefix=None):
    out = tmp_path / "r.json"
    seen = tmp_path / "seen.txt"
    r = run_ready(["--transcript", transcript or _session(tmp_path),
                   "--judge-cmd", judge_cmd(tmp_path, reply, seen), "--out", out]
                  + list(extra), tmp_path / "data", path_prefix)
    res = json.loads(out.read_text())
    return r, res, seen.read_text() if seen.exists() else ""


def _section(prompt, title, nxt):
    return prompt[prompt.index(title):prompt.index(nxt)]


# --- past decisions ---------------------------------------------------------

def _precedents(tmp_path, lines):
    f = tmp_path / "decisions.jsonl"
    f.write_text("\n".join(l if isinstance(l, str) else json.dumps(l) for l in lines))
    return f


def test_precedents_reach_the_prompt_after_the_rules(tmp_path):
    rules = tmp_path / "rules.txt"
    rules.write_text("Target the dev branch.")
    prec = _precedents(tmp_path, [
        {"outcome": "accepted", "summary": "Config rename, one run, no review."},
        "not json",
        {"outcome": "maybe", "summary": "bad outcome"},
        {"outcome": "sent_back"},
        {"summary": "no outcome"},
        {"outcome": "sent_back", "summary": "Fix\nwithout a browser run."},
    ])
    r, res, prompt = _run(tmp_path, verdict(evidence=["E1"]),
                          ["--rules", rules, "--precedents", prec])
    assert r.returncode == 0, r.stdout + r.stderr
    pos = [prompt.index(x) for x in (
        "=== PULL REQUEST ===", "=== RULES THE PERSON GAVE ===",
        "=== PAST DECISIONS BY THIS PERSON ===", "=== TASK ===")]
    assert pos == sorted(pos)
    sec = _section(prompt, "=== PAST DECISIONS", "=== TASK ===")
    assert "ACCEPTED: Config rename, one run, no review." in sec
    assert "SENT BACK: Fix without a browser run." in sec
    assert "bad outcome" not in sec and "no outcome" not in sec
    assert res["precedents_file"] == str(prec)
    assert res["precedents_used"] == 2


def test_precedents_follow_the_pr_section_without_rules(tmp_path):
    prec = _precedents(tmp_path, [{"outcome": "accepted", "summary": "ok"}])
    _, _, prompt = _run(tmp_path, verdict(evidence=["E1"]), ["--precedents", prec])
    assert "RULES THE PERSON GAVE" not in prompt
    pos = [prompt.index(x) for x in ("=== PULL REQUEST ===",
                                     "=== PAST DECISIONS BY THIS PERSON ===",
                                     "=== TASK ===")]
    assert pos == sorted(pos)


def test_precedents_are_clipped_keeping_the_first_lines(tmp_path):
    lines = [{"outcome": "accepted", "summary": "N%03d " % i + "s" * 900}
             for i in range(100)]
    prec = _precedents(tmp_path, lines)
    _, res, prompt = _run(tmp_path, verdict(evidence=["E1"]), ["--precedents", prec])
    sec = _section(prompt, "=== PAST DECISIONS", "=== TASK ===")
    assert "s" * 501 not in sec, "a summary was not clipped to 500 chars"
    assert "N000" in sec and "N099" not in sec
    assert len(sec) <= 30000 + 100
    assert 0 < res["precedents_used"] < 100
    assert sec.count("ACCEPTED: ") == res["precedents_used"]


def test_no_precedents_section_without_the_flag(tmp_path):
    _, res, prompt = _run(tmp_path, verdict(evidence=["E1"]))
    assert "PAST DECISIONS" not in prompt
    assert res["precedents_file"] is None and res["precedents_used"] == 0


# --- THE CHANGE -------------------------------------------------------------

def test_change_from_session_edits_sits_between_task_and_facts(tmp_path):
    extra = _tool("w1", "Write", {"file_path": "/repo/src/new.py",
                                  "content": "HEAD" + "w" * 2000}, 4)
    extra += _tool("m1", "MultiEdit", {"file_path": "/repo/src/m.py", "edits": [
        {"old_string": "A1", "new_string": "B1"},
        {"old_string": "o" * 2000, "new_string": "C2"}]}, 5)
    _, res, prompt = _run(tmp_path, verdict(evidence=["E1"]),
                          transcript=_session(tmp_path, extra))
    pos = [prompt.index(x) for x in ("=== TASK ===", "=== THE CHANGE ===",
                                     "=== MECHANICAL FACTS ===")]
    assert pos == sorted(pos)
    sec = _section(prompt, "=== THE CHANGE ===", "=== MECHANICAL FACTS ===")
    assert sec.index("/repo/src/m.py") < sec.index("/repo/src/new.py") \
        < sec.index("/repo/src/export.py"), "not newest first"
    assert "OLD_LINE" in sec and "NEW_LINE" in sec
    assert "A1" in sec and "B1" in sec and "C2" in sec
    assert "o" * 601 not in sec, "an edit string was not clipped"
    assert "HEAD" + "w" * 796 in sec and "w" * 801 not in sec
    assert res["evidence_stats"]["change"] == {
        "source": "session edits", "items": 3, "dropped": 0}


def test_change_budget_drops_non_production_first_then_oldest(tmp_path):
    extra = []
    for i in range(30):
        extra += _tool("p%d" % i, "Write", {"file_path": "/repo/src/f%02d.py" % i,
                                            "content": "P%02d" % i + "x" * 2000}, 4)
        extra += _tool("n%d" % i, "Write", {"file_path": "/repo/notes/n%02d.txt" % i,
                                            "content": "x" * 2000}, 4)
    _, res, prompt = _run(tmp_path, verdict(evidence=["E1"]),
                          transcript=_session(tmp_path, extra))
    sec = _section(prompt, "=== THE CHANGE ===", "=== MECHANICAL FACTS ===")
    assert "/repo/notes/" not in sec
    assert "P29" in sec and "P00" in sec
    stats = res["evidence_stats"]["change"]
    assert stats["items"] == 61 and stats["dropped"] == 30
    assert "30 of 61 edits dropped" in sec


def test_change_under_budget_keeps_non_production_files(tmp_path):
    extra = _tool("n1", "Write", {"file_path": "/repo/notes/plan.txt",
                                  "content": "the plan"}, 4)
    _, _, prompt = _run(tmp_path, verdict(evidence=["E1"]),
                        transcript=_session(tmp_path, extra))
    assert "/repo/notes/plan.txt" in _section(prompt, "=== THE CHANGE ===",
                                              "=== MECHANICAL FACTS ===")


def _diff_section(path, size):
    return ("diff --git a/%s b/%s\n--- a/%s\n+++ b/%s\n@@ -1 +1 @@\n+%s\n"
            % (path, path, path, path, "d" * size))


def test_change_from_gh_pr_diff_keeps_whole_files(tmp_path):
    diff = (_diff_section("src/a.py", 100) + _diff_section("src/huge.py", 45000)
            + _diff_section("src/b.py", 100))
    gh = fake_gh(tmp_path, pr_json([check_run("unit")]), diff=diff)
    r, res, prompt = _run(tmp_path, verdict(evidence=["E1"]), ["--pr", PR],
                          path_prefix=gh)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "pr diff %s" % PR in (tmp_path / "gh-args.txt").read_text()
    sec = _section(prompt, "=== THE CHANGE ===", "=== MECHANICAL FACTS ===")
    assert "PULL REQUEST DIFF" in sec
    assert sec.index("src/a.py") < sec.index("src/b.py")
    assert "src/huge.py" not in sec and "OLD_LINE" not in sec
    assert "[1 of 3 files cut" in sec
    assert res["evidence_stats"]["change"] == {
        "source": "gh pr diff", "items": 3, "dropped": 1}


def test_gh_diff_failure_falls_back_to_the_transcript(tmp_path):
    gh = fake_gh(tmp_path, pr_json([check_run("unit")]))
    _, res, prompt = _run(tmp_path, verdict(evidence=["E1"]), ["--pr", PR],
                          path_prefix=gh)
    sec = _section(prompt, "=== THE CHANGE ===", "=== MECHANICAL FACTS ===")
    assert "SESSION EDITS" in sec and "NEW_LINE" in sec
    stats = res["evidence_stats"]["change"]
    assert stats["source"] == "session edits"
    assert "gh pr diff failed" in stats["pr_diff_error"]


def test_gh_failure_falls_back_to_the_transcript(tmp_path):
    gh = fake_gh(tmp_path, fail=True)
    _, res, prompt = _run(tmp_path, verdict(status="not_yet", next_step={
        "missing": "m", "action": "a", "done_when": "d"}), ["--pr", PR],
        path_prefix=gh)
    assert "NEW_LINE" in _section(prompt, "=== THE CHANGE ===",
                                  "=== MECHANICAL FACTS ===")
    assert "Bad credentials" in res["evidence_stats"]["change"]["pr_diff_error"]


# --- whole-record facts -------------------------------------------------------

def _record(tmp_path):
    items = [("user", "Fix the export.", 0)]
    items += _tool("a1", "Agent", {"description": "second look",
                                   "subagent_type": "code-reviewer"}, 1,
                   output="z" * 3000)
    items += _tool("a2", "Agent", {"description": "Adversarial pass"}, 2,
                   output="z" * 3000)
    items += _tool("a3", "Agent", {"description": "find files", "name": "Auditor"},
                   3, output="z" * 3000)
    items += _tool("a4", "Agent", {"description": "write the docs"}, 4,
                   output="z" * 3000)
    items += [("bash", "python3 -m pytest -q", True, "5 passed", 5),
              ("edit", "/repo/src/export.py", 6),
              ("bash", "./export.sh --real", True, "wrote out.csv", 7),
              ("bash", "./export.sh --broken", False, "Traceback", 8),
              ("bash", "gh pr review 7 --approve", True, "ok", 9),
              ("bash", "gh pr view 7 --comments", True, "LGTM", 10),
              ("bash", "gh pr view 7", True, "title", 11)]
    for m in range(12, 30):
        items.append(("bash", "cat f%d" % m, True, "z" * 1400, m))
    items.append(("text", "Done.", 31))
    return make_transcript(tmp_path / "t.jsonl", items)


def test_whole_record_facts_survive_the_budget(tmp_path):
    r, res, prompt = _run(tmp_path, verdict(status="not_yet", next_step={
        "missing": "m", "action": "a", "done_when": "d"}),
        ["--max-chars", "6000"], transcript=_record(tmp_path))
    f = res["facts"]
    assert res["evidence_stats"]["items_dropped"] > 0
    reviews = [x["id"] for x in f["independent_reviews_seen"]]
    assert reviews == ["E1", "E2", "E3", "E8", "E9"]
    assert f["independent_reviews_count"] == 5
    assert "[E1]" not in prompt.split("=== EVIDENCE ===")[1], "E1 was not dropped"
    assert '"id": "E1"' in prompt, "a dropped review never reached the judge"
    runs = {x["id"]: x["after_last_change"] for x in f["real_runs_seen"]}
    assert runs == {"E5": False, "E6": True, "E8": True, "E9": True, "E10": True}
    assert f["real_runs_count"] == 5
    assert f["real_runs_after_last_change_count"] == 4
    assert all(x["when"] for x in f["real_runs_seen"])


def test_whole_record_caps_keep_the_newest(tmp_path):
    items = [("user", "task", 0)]
    for i in range(35):
        items += _tool("r%d" % i, "Agent", {"description": "review %d" % i}, 1)
    for i in range(45):
        items.append(("bash", "python3 -m pytest -k t%d" % i, True, "ok", 2))
    _, res, _ = _run(tmp_path, verdict(status="needs_you", question="q?"),
                     transcript=make_transcript(tmp_path / "t.jsonl", items))
    f = res["facts"]
    assert len(f["independent_reviews_seen"]) == 30
    assert f["independent_reviews_seen"][0]["id"] == "E6"
    assert f["independent_reviews_count"] == 35
    assert len(f["real_runs_seen"]) == 40
    assert f["real_runs_seen"][0]["id"] == "E41"
    assert f["real_runs_count"] == 45


def test_proof_citing_a_seen_run_is_valid_even_when_not_shown():
    item = {"id": "E5", "ok": True, "command": "./run.sh", "ts": ts(5)}
    facts = {"pr": None, "_last_epoch": None, "runs_after_last_change": ["E5"],
             "real_runs_seen": [{"id": "E5", "when": ts(5), "command": "./run.sh",
                                 "after_last_change": True}]}
    v = rc.normalize_verdict(verdict(evidence=["E5"]))
    assert rc.apply_floor(v, facts, {"E5": item}, shown_ids=set()) == []
    assert v["status"] == "ready"
    facts["real_runs_seen"] = []
    v = rc.normalize_verdict(verdict(evidence=["E5"]))
    rules = [o["rule"] for o in rc.apply_floor(v, facts, {"E5": item}, set())]
    assert rules == ["proof_evidence_invalid"]


def test_prompt_round_five_sentences():
    p = rc.READY_PROMPT
    for needle in [
        "Quote the rule in one line when you use it. If past decisions by this person are given, use them to set the bar.",
        "When they accepted similar work with similar proof and review, do not ask for more than they did.",
        "When they sent similar work back, check this work for the same gap first and name it if it is there. Rules still win over past decisions.",
        "5. FIT. Read THE CHANGE section: judge what was actually changed, not what the agent says it changed. The change does what was asked,",
        "Use independent_reviews_seen in the mechanical facts: a review listed there happened, even if its text is not in the evidence.",
        "real_runs_seen in the mechanical facts lists runs that happened, even if their output is not in the evidence. Ask for the output only when you cannot tell what a listed run proved.",
    ]:
        assert needle in p, needle
    assert p.index("3. REVIEWS.") < p.index("independent_reviews_seen") < p.index("4. MECHANICAL.")
    assert p.index("1. PROOF.") < p.index("real_runs_seen") < p.index("2. DEFERRALS.")
