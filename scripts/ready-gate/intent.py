"""proofgate intent: the Intent block a session writes before it changes anything.

    ## Intent
    <!-- proofgate:intent v1 -->
    - Goal: <the problem to solve, one line>
    - Smallest change: <the least that meets the goal>
    - Out of scope: <what this will not touch>
    - Target: <repository> into <base branch>
    - Confirmed: yes | assumed
    <!-- /proofgate:intent -->
"""
import re

BLOCK_START = "<!-- proofgate:intent v1 -->"
BLOCK_END = "<!-- /proofgate:intent -->"
FIELDS = (("goal", "Goal"), ("smallest_change", "Smallest change"),
          ("out_of_scope", "Out of scope"), ("target", "Target"),
          ("confirmed", "Confirmed"))
CONFIRMED = ("yes", "assumed")

_BLOCK_RE = re.compile(re.escape(BLOCK_START) + r"(.*?)" + re.escape(BLOCK_END), re.S)
_FIELD_RE = re.compile(
    r"^\s*-\s*(goal|smallest change|out of scope|target|confirmed)\s*:[ \t]*(.*?)\s*$",
    re.I | re.M)
_KEYS = {label.lower(): key for key, label in FIELDS}

TEMPLATE = "\n".join(["## Intent", BLOCK_START]
                     + ["- %s:" % label for _, label in FIELDS] + [BLOCK_END])


def empty():
    return {key: "" for key, _ in FIELDS}


def parse_block(block):
    """The five fields of one block. Missing fields are empty; `confirmed` is
    `yes`, `assumed`, or empty."""
    out = empty()
    for m in _FIELD_RE.finditer(block or ""):
        out[_KEYS[" ".join(m.group(1).lower().split())]] = m.group(2).strip()
    c = out["confirmed"].lower()
    out["confirmed"] = c if c in CONFIRMED else ""
    return out


def parse(text):
    """The fields of the LAST Intent block in text, or None when there is none."""
    blocks = _BLOCK_RE.findall(text or "")
    return parse_block(blocks[-1]) if blocks else None


def render_lines(fields):
    return "\n".join("- %s: %s" % (label, fields.get(key, "")) for key, label in FIELDS)
