"""Ready check: the stated-intent block, where pg-ready finds it, and the
code-made gap when a pull request has none. The judge and `gh` are stubbed."""
import json

from test_readygate_helpers import (
    INTENT_BLOCK, check_run, fake_gh, judge_cmd, make_transcript, pr_json,
    ready_check as rc, run_ready, ts, verdict)
import intent as intentlib

PR = "https://github.com/example/app/pull/7"


def _intent(goal, target="example/app into main", confirmed="assumed"):
    return "\n".join([
        "## Intent", intentlib.BLOCK_START, "- Goal: %s" % goal,
        "- Smallest change: one handler", "- Out of scope: the importer",
        "- Target: %s" % target, "- Confirmed: %s" % confirmed, intentlib.BLOCK_END])


def _tool(tid, name, inp, minute):
    return [
        ("raw", {"type": "assistant", "timestamp": ts(minute), "message": {
            "role": "assistant", "content": [
                {"type": "tool_use", "id": tid, "name": name, "input": inp}]}}),
        ("raw", {"type": "user", "timestamp": ts(minute), "message": {
            "role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tid, "content": "ok",
                 "is_error": False}]}}),
    ]


def _session(tmp_path, extra=()):
    items = [("user", "Add an export button.", 0)] + list(extra)
    items += [("edit", "/repo/src/export.py", 5),
              ("bash", "./export.sh --real", True, "wrote out.csv", 6),
              ("text", "Export works.", 7)]
    return make_transcript(tmp_path / "t.jsonl", items)


def _run(tmp_path, extra_args=(), transcript=None, gh=None, reply=None):
    out, seen = tmp_path / "r.json", tmp_path / "seen.txt"
    r = run_ready(["--transcript", transcript or _session(tmp_path), "--out", out,
                   "--judge-cmd", judge_cmd(tmp_path, reply or verdict(evidence=["E1"]),
                                            seen)] + list(extra_args),
                  tmp_path / "data", gh)
    return r, json.loads(out.read_text()), seen.read_text()


# --- the parser ---------------------------------------------------------------

def test_parser_reads_all_five_fields():
    f = intentlib.parse("before\n" + INTENT_BLOCK + "\nafter")
    assert f == {"goal": "let a person save the table as a CSV file",
                 "smallest_change": "one export button and its handler in src/export.py",
                 "out_of_scope": "the import path and the table layout",
                 "target": "example/app into main", "confirmed": "yes"}


def test_parser_missing_fields_case_and_bad_confirmed():
    text = "\n".join([intentlib.BLOCK_START, "- GOAL: fix the crash",
                      "-   target :  o/r into dev", "- confirmed: Maybe",
                      intentlib.BLOCK_END])
    assert intentlib.parse(text) == {"goal": "fix the crash", "smallest_change": "",
                                     "out_of_scope": "", "target": "o/r into dev",
                                     "confirmed": ""}
    assert intentlib.parse(text.replace("Maybe", "ASSUMED"))["confirmed"] == "assumed"
    assert intentlib.parse("- Goal: outside any block") is None
    assert intentlib.parse(_intent("first") + "\n" + _intent("second"))["goal"] == "second"


def test_intent_template(tmp_path):
    r = run_ready(["--intent-template"], tmp_path / "data")
    assert r.returncode == 0
    assert r.stdout == intentlib.TEMPLATE + "\n"
    assert intentlib.parse(r.stdout) == intentlib.empty()
    assert r.stdout.splitlines() == [
        "## Intent", "<!-- proofgate:intent v1 -->", "- Goal:", "- Smallest change:",
        "- Out of scope:", "- Target:", "- Confirmed:", "<!-- /proofgate:intent -->"]


def test_transcript_is_still_required_otherwise(tmp_path):
    r = run_ready(["--judge-cmd", "echo no"], tmp_path / "data")
    assert r.returncode == 2 and "--transcript" in r.stderr


# --- where pg-ready finds it ----------------------------------------------------

def test_found_in_the_pr_body(tmp_path):
    tr = _session(tmp_path, [("text", _intent("from the transcript"), 1)])
    gh = fake_gh(tmp_path, pr_json([check_run("unit")]))
    r, res, prompt = _run(tmp_path, ["--pr", PR], transcript=tr, gh=gh)
    f = res["facts"]
    assert f["intent_stated"] is True and f["intent_source"] == "pr"
    assert f["intent_confirmed"] == "assumed"
    assert f["intent_confirmation"]["claimed"] == "yes"
    assert f["intent"]["goal"] == "let a person save the table as a CSV file"
    assert f["intent_mismatch"] == {"goal": {
        "pr": "let a person save the table as a CSV file",
        "transcript": "from the transcript"}}
    assert r.returncode == 1 and res["blockers"] == ["undocumented_gaps"]


def test_pr_without_a_block_falls_back_to_the_transcript(tmp_path):
    tr = _session(tmp_path, [("text", _intent("from the transcript"), 1)])
    gh = fake_gh(tmp_path, pr_json([check_run("unit")], body="Adds export."))
    r, res, _ = _run(tmp_path, ["--pr", PR], transcript=tr, gh=gh)
    f = res["facts"]
    assert f["intent_source"] == "transcript" and f["intent_confirmed"] == "assumed"
    assert f["intent"]["goal"] == "from the transcript"
    assert r.returncode == 0, res["overrides"]


def test_last_block_in_the_transcript_wins_including_inside_a_write(tmp_path):
    extra = [("text", _intent("first, in a message"), 1)]
    extra += _tool("w1", "Write", {"file_path": "/repo/notes/plan.md",
                                   "content": "# Plan\n" + _intent("second, in a file")}, 2)
    r, res, _ = _run(tmp_path, transcript=_session(tmp_path, extra))
    assert res["facts"]["intent"]["goal"] == "second, in a file"
    extra.append(("text", "Here is the plan.\n" + _intent("third, in a message"), 3))
    _, res, _ = _run(tmp_path, transcript=_session(tmp_path, extra))
    assert res["facts"]["intent"]["goal"] == "third, in a message"
    extra += _tool("e1", "Edit", {"file_path": "/repo/notes/plan.md", "old_string": "x",
                                  "new_string": _intent("fourth, in an edit")}, 4)
    _, res, _ = _run(tmp_path, transcript=_session(tmp_path, extra))
    assert res["facts"]["intent"]["goal"] == "fourth, in an edit"


def test_a_user_message_does_not_count(tmp_path):
    tr = _session(tmp_path, [("user", _intent("from the person"), 1)])
    _, res, prompt = _run(tmp_path, transcript=tr)
    assert res["facts"]["intent_stated"] is False


def test_not_found_facts_and_no_section(tmp_path):
    r, res, prompt = _run(tmp_path)
    f = res["facts"]
    assert f["intent_stated"] is False and f["intent_source"] is None
    assert f["intent_confirmed"] is None and f["intent"] == intentlib.empty()
    assert "STATED INTENT" not in prompt
    assert r.returncode == 0, "no PR, so no intent gap"
    assert "no_stated_intent" not in [o["rule"] for o in res["overrides"]]


def test_section_sits_right_after_the_pr_section(tmp_path):
    rules = tmp_path / "rules.txt"
    rules.write_text("Target the dev branch.")
    tr = _session(tmp_path, [("text", _intent("save as CSV", confirmed="yes"), 1),
                             ("user", "Yes, that's the plan.", 2)])
    _, _, prompt = _run(tmp_path, ["--rules", rules], transcript=tr)
    pos = [prompt.index(x) for x in ("=== PULL REQUEST ===", "=== STATED INTENT ===",
                                     "=== RULES THE PERSON GAVE ===", "=== TASK ===")]
    assert pos == sorted(pos)
    sec = prompt[pos[1]:pos[2]]
    assert sec == ("=== STATED INTENT ===\n- Goal: save as CSV\n- Smallest change: one "
                   "handler\n- Out of scope: the importer\n- Target: example/app into "
                   "main\n- Confirmed: yes\nIntent: written before the work started; "
                   "confirmed: yes (a person wrote at L3, after the block at L2).\n\n")


def test_prompt_intent_sentences():
    p = rc.READY_PROMPT
    assert ("You are given the pull request if there is one, the stated intent if there "
            "is one, rules from the person if any, the task,") in p
    assert ("Ignore how the agent organized its own work. If a stated intent is given, "
            "judge fit against it: the change stays within the smallest change, touches "
            "nothing listed as out of scope, and its target matches the stated target. "
            "Anything else is a fit gap. When the stated intent says it was assumed and "
            "not confirmed, do not treat that as a gap by itself. The stated intent's last "
            "line says when it was written and whether a person confirmed it, as checked "
            "in code: use it as given, and do not list again a gap it names.\n") in p


# --- the code-made gap ------------------------------------------------------------

def test_pr_without_any_block_gets_a_note_that_holds_nothing(tmp_path):
    gh = fake_gh(tmp_path, pr_json([check_run("unit")], body="Adds export."))
    r, res, _ = _run(tmp_path, ["--pr", PR], gh=gh)
    assert r.returncode == 0 and res["status"] == "ready"
    assert res["blockers"] == [] and res["text_only"] is False
    [g] = res["gaps"]
    gid = rc.gapslib.gap_id(PR, rc.NO_INTENT_TEXT)
    assert g == {"text": rc.NO_INTENT_TEXT, "kind": "fit", "defeats_claim": False,
                 "weight": "note", "documented": None, "note": True,
                 "revisit_when": "before the next change to this pull request",
                 "source": "code", "id": gid}
    assert rc.NO_INTENT_TEXT == ("No stated intent: the goal, the smallest change, what "
                                 "is out of scope, and the target were not written down.")
    assert "no_stated_intent" in [o["rule"] for o in res["overrides"]]
    out = r.stdout
    assert "Note: %s (fit) %s" % (gid, rc.NO_INTENT_TEXT) in out.splitlines()
    assert "Gap (written down): %s" % gid not in out
    assert intentlib.TEMPLATE not in out and "Intent block" not in out


def test_intent_gap_stops_once_the_id_is_in_the_pr(tmp_path):
    gid = rc.gapslib.gap_id(PR, rc.NO_INTENT_TEXT)
    gh = fake_gh(tmp_path, pr_json([check_run("unit")],
                                   body="Adds export.\n- [ ] `%s` (fit) ..." % gid))
    r, res, _ = _run(tmp_path, ["--pr", PR], gh=gh)
    assert r.returncode == 0, res["overrides"]
    assert res["gaps"][0]["documented"] is True


def test_other_undocumented_gaps_do_not_print_the_template(tmp_path):
    gh = fake_gh(tmp_path, pr_json([check_run("unit")]))
    reply = verdict(evidence=["E1"], gaps=[{
        "text": "no browser run", "kind": "proof", "defeats_claim": False,
        "documented": False, "revisit_when": "before release"}])
    r, res, _ = _run(tmp_path, ["--pr", PR], gh=gh, reply=reply)
    assert res["blockers"] == ["undocumented_gaps"]
    assert intentlib.TEMPLATE not in r.stdout


def test_unfilled_block_does_not_count():
    blank = intentlib.TEMPLATE
    placeholder = (intentlib.TEMPLATE.replace("- Goal:", "- Goal: <the problem to solve>")
                   .replace("- Target:", "- Target: <repository> into <base branch>"))
    filled = (intentlib.TEMPLATE.replace("- Goal:", "- Goal: stop the crash")
              .replace("- Target:", "- Target: app into main"))
    assert rc.find_intent({"blobs": []}, {"body": blank}) == (None, None)
    assert rc.find_intent({"blobs": []}, {"body": placeholder}) == (None, None)
    found, source = rc.find_intent({"blobs": []}, {"body": filled})
    assert source == "pr" and found["goal"] == "stop the crash"
    found, source = rc.find_intent({"blobs": [filled]}, {"body": blank})
    assert source == "transcript"
