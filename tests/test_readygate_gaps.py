"""pg-gaps: reading Gaps blocks out of merged pull requests. `gh` is stubbed."""
import json
import os
import subprocess
import time
from datetime import datetime, timezone

from test_readygate_helpers import ROOT, fake_gh
import gaps as gapslib

PG_GAPS = ROOT / "bin" / "pg-gaps"
DAY = 86400


def _ago(days):
    return datetime.fromtimestamp(time.time() - days * DAY - 3600,
                                  timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _block(*lines):
    return "\n".join(["## Gaps", gapslib.BLOCK_START, *lines, gapslib.BLOCK_END])


A, B, C, D, E = ("g-aaaaaaa", "g-bbbbbbb", "g-ccccccc", "g-ddddddd", "g-eeeeeee")
PRS = [
    {"number": 2, "title": "two", "url": "https://x/pull/2", "mergedAt": _ago(10),
     "body": _block("- [ ] `%s` (fit) logger also touched Revisit: next sprint" % C)
     + "\n\n- [x] closes `%s` from #1\n" % A},
    {"number": 1, "title": "one", "url": "https://x/pull/1", "mergedAt": _ago(40),
     "body": "Intro.\n\n" + _block(
         "- [ ] `%s` (proof) no browser run Revisit: before release" % A,
         "- [x] `%s` (review) no second reviewer Revisit: now" % B,
         "- [ ] `%s` (leftover) retry path untested Revisit: next outage" % E)},
    {"number": 3, "title": "three", "url": "https://x/pull/3", "mergedAt": _ago(2),
     "body": _block("- [ ] `%s` (proof) only unit tests ran Revisit: after QA" % D)
     + "\n- [ ] closes `%s`\n" % E},
]


def _run(tmp_path, args, prs=PRS, fail=False):
    gh = fake_gh(tmp_path, prs, fail=fail)
    env = dict(os.environ)
    env["PATH"] = str(gh) + os.pathsep + env.get("PATH", "")
    return subprocess.run(["sh", str(PG_GAPS)] + [str(a) for a in args],
                          capture_output=True, text=True, env=env, timeout=60)


def test_list_open_closed_and_all(tmp_path):
    r = _run(tmp_path, ["list", "--repo", "o/r", "--json"])
    assert r.returncode == 0, r.stderr
    rows = json.loads(r.stdout)
    assert [x["id"] for x in rows] == [E, C, D], "open gaps, oldest first"
    assert [x["age_days"] for x in rows] == [40, 10, 2]
    args = (tmp_path / "gh-args.txt").read_text()
    assert ("pr list --repo o/r --state merged --search proofgate:gaps in:body "
            "--json number,title,url,mergedAt,body --limit 200") in args
    assert ("pr list --repo o/r --state merged --search closes in:body "
            "--json number,title,url,mergedAt,body --limit 200") in args
    closed = json.loads(_run(tmp_path, ["list", "--repo", "o/r", "--state", "closed",
                                        "--json"]).stdout)
    assert {(x["id"], x["closed_by"]) for x in closed} == {(A, 2), (B, 1)}
    every = json.loads(_run(tmp_path, ["list", "--repo", "o/r", "--state", "all",
                                       "--json", "--limit", "5"]).stdout)
    assert [x["id"] for x in every] == [A, B, E, C, D]
    assert "--limit 5" in (tmp_path / "gh-args.txt").read_text()


def test_unchecked_close_line_does_not_close():
    rows = gapslib.collect(PRS)
    assert {x["id"]: x["state"] for x in rows}[E] == "open"


def test_list_text_output(tmp_path):
    r = _run(tmp_path, ["list", "--repo", "o/r"])
    assert r.stdout.splitlines()[0] == (
        "%s  40d  #1  (leftover)  retry path untested  Revisit: next outage" % E)


def test_digest_counts_by_kind_and_age(tmp_path):
    r = _run(tmp_path, ["digest", "--repo", "o/r", "--json"])
    assert r.returncode == 0, r.stderr
    d = json.loads(r.stdout)
    assert d["open"] == 3
    assert d["by_kind"] == {"leftover": 1, "fit": 1, "proof": 1}
    assert d["by_age"] == {"under 7 days": 1, "7 to 30 days": 1, "over 30 days": 1}
    assert [x["id"] for x in d["oldest"]] == [E, C, D]
    text = _run(tmp_path, ["digest", "--repo", "o/r"]).stdout
    assert "Open gaps: 3" in text and "  over 30 days: 1" in text


def test_digest_keeps_ten_oldest():
    many = [{"number": i, "url": "u", "mergedAt": _ago(50 - i),
             "body": _block("- [ ] `g-%07x` (proof) gap %d Revisit: x" % (i, i))}
            for i in range(14)]
    d = gapslib.digest(gapslib.collect(many))
    assert d["open"] == 14 and len(d["oldest"]) == 10
    assert d["oldest"][0]["text"] == "gap 0"


def test_parse_prints_json(tmp_path):
    f = tmp_path / "body.md"
    f.write_text(PRS[0]["body"])
    r = subprocess.run(["sh", str(PG_GAPS), "parse", str(f)], capture_output=True,
                       text=True, timeout=60)
    assert r.returncode == 0
    out = json.loads(r.stdout)
    assert out["gaps"] == [{"id": C, "checked": False, "kind": "fit",
                            "text": "logger also touched", "revisit_when": "next sprint",
                            "accepted_by": None, "accepted_on": None}]
    assert out["closes"] == [{"id": A, "from": 1}]


def test_gap_lines_outside_a_block_are_ignored():
    text = "- [ ] `g-1234567` (proof) stray line Revisit: x\n" + _block()
    assert gapslib.parse(text)["gaps"] == []


def test_gh_failure_exits_2(tmp_path):
    for args in (["list", "--repo", "o/r"], ["digest", "--repo", "o/r"]):
        r = _run(tmp_path, args, fail=True)
        assert r.returncode == 2
        assert r.stderr.startswith("pg-gaps: gh pr list failed (exit 1)")
        assert r.stdout == ""


def test_pg_gaps_is_executable():
    assert os.access(PG_GAPS, os.X_OK)


def test_a_close_line_in_a_pull_request_with_no_gaps_block_closes_the_gap(monkeypatch):
    follow_up = {"number": 4, "title": "four", "url": "https://x/pull/4", "mergedAt": _ago(1),
                 "body": "Fixes the logger.\n\n- [x] closes `%s` from #2\n" % C}
    def search(repo, limit, query):
        return PRS if query.startswith("proofgate:gaps") else [follow_up, PRS[0]]
    monkeypatch.setattr(gapslib, "_merged_search", search)
    prs = gapslib.merged_prs("o/r", 200)
    assert [p["number"] for p in prs] == [2, 1, 3, 4]
    assert {x["id"]: x["state"] for x in gapslib.collect(prs)}[C] == "closed"
