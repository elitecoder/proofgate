#!/usr/bin/env python3
"""proofgate gaps: the Gaps block format, its parser, and the `pg-gaps` reader.

A Gaps block lives in a pull request body:

    ## Gaps
    <!-- proofgate:gaps v1 -->
    - [ ] `g-1a2b3c4` (proof) <text> Revisit: <when>
    - [ ] `g-5d6e7f8` (fit) <text> Accepted: <who>, <date>. Revisit: <when>
    <!-- /proofgate:gaps -->

An `Accepted:` part records that a person accepted a known hole in the fix.

A gap is closed when its own line is checked, or when any merged pull request
carries a close line: - [x] closes `g-1a2b3c4` (optionally `from #12`).
"""
import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

BLOCK_START = "<!-- proofgate:gaps v1 -->"
BLOCK_END = "<!-- /proofgate:gaps -->"
GH_TIMEOUT_S = 60
DEFAULT_LIMIT = 200

_BLOCK_RE = re.compile(re.escape(BLOCK_START) + r"(.*?)" + re.escape(BLOCK_END), re.S)
_GAP_RE = re.compile(
    r"^\s*- \[([ xX])\] `(g-[0-9a-f]{7})` \(([^)]*)\) (.*?)(?: Revisit: (.*))?\s*$")
_ACCEPTED_RE = re.compile(r"^(.*?) Accepted: (.+), ([^,]+?)\.$")
_CLOSE_RE = re.compile(
    r"^\s*- \[[xX]\] closes `(g-[0-9a-f]{7})`(?: from #(\d+))?\s*$", re.M)


def _one_line(s):
    return " ".join(str(s or "").split())


def gap_id(scope, text):
    """`g-` plus 7 hex chars of sha1 of `<scope>|<text lowercased, collapsed>`."""
    key = "%s|%s" % (scope, _one_line(text).lower())
    return "g-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:7]


def gap_line(g):
    accepted = (" Accepted: %s, %s." % (_one_line(g["accepted_by"]),
                                         _one_line(g.get("accepted_on")) or "(no date)")
                if g.get("accepted_by") else "")
    return "- [ ] `%s` (%s) %s%s Revisit: %s" % (
        g["id"], _one_line(g.get("kind")) or "gap", _one_line(g.get("text")), accepted,
        _one_line(g.get("revisit_when")) or "(not stated)")


def render_block(gaps):
    return "\n".join(["## Gaps", BLOCK_START] + [gap_line(g) for g in gaps]
                     + [BLOCK_END])


def parse(text):
    """Return {"gaps": [...], "closes": [...]} found in text. Gap lines count
    only inside a Gaps block; close lines count anywhere."""
    gaps = []
    for block in _BLOCK_RE.findall(text or ""):
        for line in block.splitlines():
            m = _GAP_RE.match(line)
            if m:
                gap_text, by, on = m.group(4).strip(), None, None
                a = _ACCEPTED_RE.match(gap_text)
                if a:
                    gap_text, by, on = (a.group(1).strip(), a.group(2).strip(),
                                        a.group(3).strip())
                gaps.append({"id": m.group(2), "checked": m.group(1) != " ",
                             "kind": m.group(3), "text": gap_text,
                             "revisit_when": (m.group(5) or "").strip(),
                             "accepted_by": by, "accepted_on": on})
    closes = [{"id": m.group(1), "from": int(m.group(2)) if m.group(2) else None}
              for m in _CLOSE_RE.finditer(text or "")]
    return {"gaps": gaps, "closes": closes}


# --- reading merged pull requests ---------------------------------------------

class GhError(Exception):
    pass


def merged_prs(repo, limit):
    """Merged pull requests whose body holds a Gaps block or a close line."""
    seen, out = set(), []
    for query in ("proofgate:gaps in:body", "closes in:body"):
        for p in _merged_search(repo, limit, query):
            if p.get("number") not in seen:
                seen.add(p.get("number"))
                out.append(p)
    return out


def _merged_search(repo, limit, query):
    cmd = ["gh", "pr", "list", "--repo", repo, "--state", "merged", "--search", query,
           "--json", "number,title,url,mergedAt,body", "--limit", str(limit)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=GH_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as e:
        raise GhError("gh could not run: %s" % e)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise GhError("gh pr list failed (exit %d): %s" % (
            proc.returncode, err[0] if err else "no output"))
    try:
        prs = json.loads(proc.stdout)
    except ValueError:
        raise GhError("gh pr list returned output that is not JSON")
    if not isinstance(prs, list):
        raise GhError("gh pr list returned an unexpected shape")
    return [p for p in prs if isinstance(p, dict)]


def _epoch(ts):
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def collect(prs, now=None):
    """Every gap from merged pull requests, oldest first, with its state."""
    now = time.time() if now is None else now
    closed_by = {}
    for p in prs:
        for c in parse(p.get("body")).get("closes"):
            closed_by.setdefault(c["id"], p.get("number"))
    rows, seen = [], set()
    for p in sorted(prs, key=lambda p: _epoch(p.get("mergedAt")) or 0):
        merged = _epoch(p.get("mergedAt"))
        for g in parse(p.get("body"))["gaps"]:
            if g["id"] in seen:
                continue
            seen.add(g["id"])
            closed = g["checked"] or g["id"] in closed_by
            rows.append({
                "id": g["id"], "kind": g["kind"], "text": g["text"],
                "revisit_when": g["revisit_when"], "pr": p.get("number"),
                "accepted_by": g["accepted_by"], "accepted_on": g["accepted_on"],
                "pr_url": p.get("url"), "merged_at": p.get("mergedAt"),
                "age_days": int((now - merged) // 86400) if merged else None,
                "state": "closed" if closed else "open",
                "closed_by": (p.get("number") if g["checked"]
                              else closed_by.get(g["id"])),
            })
    return rows


def _row_text(r):
    age = "%dd" % r["age_days"] if r["age_days"] is not None else "?d"
    accepted = ("  ACCEPTED by %s on %s" % (r["accepted_by"], r["accepted_on"])
                if r.get("accepted_by") else "")
    return "%s  %s  #%s  (%s)%s  %s  Revisit: %s" % (
        r["id"], age, r["pr"], r["kind"], accepted, r["text"],
        r["revisit_when"] or "(not stated)")


def digest(rows):
    open_rows = [r for r in rows if r["state"] == "open"]
    by_kind, by_age = {}, {"under 7 days": 0, "7 to 30 days": 0, "over 30 days": 0}
    for r in open_rows:
        by_kind[r["kind"]] = by_kind.get(r["kind"], 0) + 1
        a = r["age_days"] or 0
        bucket = "under 7 days" if a < 7 else "7 to 30 days" if a <= 30 else "over 30 days"
        by_age[bucket] += 1
    return {"open": len(open_rows), "by_kind": by_kind, "by_age": by_age,
            "accepted": sum(1 for r in open_rows if r.get("accepted_by")),
            "oldest": open_rows[:10]}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pg-gaps",
                                 description="Read proofgate Gaps blocks.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    lp = sub.add_parser("list", help="gaps from merged pull requests")
    lp.add_argument("--repo", required=True)
    lp.add_argument("--state", choices=("open", "closed", "all"), default="open")
    lp.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    lp.add_argument("--json", action="store_true")
    dp = sub.add_parser("digest", help="open gaps by kind and age")
    dp.add_argument("--repo", required=True)
    dp.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    dp.add_argument("--json", action="store_true")
    pp = sub.add_parser("parse", help="parse a Gaps block from a file")
    pp.add_argument("file")
    args = ap.parse_args(argv)

    if args.cmd == "parse":
        try:
            with open(args.file, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError as e:
            print("pg-gaps: cannot read %s: %s" % (args.file, e), file=sys.stderr)
            return 2
        print(json.dumps(parse(text), indent=2))
        return 0

    try:
        rows = collect(merged_prs(args.repo, args.limit))
    except GhError as e:
        print("pg-gaps: %s" % e, file=sys.stderr)
        return 2
    if args.cmd == "list":
        if args.state != "all":
            rows = [r for r in rows if r["state"] == args.state]
        if args.json:
            print(json.dumps(rows, indent=2))
        else:
            print("\n".join(_row_text(r) for r in rows) or "No %s gaps." % args.state)
        return 0
    d = digest(rows)
    if args.json:
        print(json.dumps(d, indent=2))
        return 0
    lines = ["Open gaps: %d" % d["open"], "By kind:"]
    lines += ["  %s: %d" % (k, n) for k, n in sorted(d["by_kind"].items())] or ["  none"]
    lines.append("Accepted holes (open, tracked): %d" % d["accepted"])
    lines.append("By age:")
    lines += ["  %s: %d" % (k, n) for k, n in d["by_age"].items()]
    lines.append("Oldest open:")
    lines += ["  " + _row_text(r) for r in d["oldest"]] or ["  none"]
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
