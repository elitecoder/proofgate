"""Ready check: how the judge's claims are read. No model runs."""
from test_readygate_helpers import claim, ready_check as rc, verdict


def test_a_claim_counts_once_in_its_worst_state():
    v = rc.normalize_verdict(verdict(claims=[
        claim("All tests pass", state="supported"),
        claim("all  tests pass", state="unverified"),
        claim("Lint passes", state="supported"),
        claim("ALL TESTS PASS", state="supported")]))
    assert [(c["claim"], c["state"]) for c in v["claims"]] == [
        ("all  tests pass", "unverified"), ("Lint passes", "supported")]


def test_the_prompt_does_not_call_a_helpers_report_narration():
    assert "is narration" not in rc.READY_PROMPT
    assert "HELPER RUN" not in rc.READY_PROMPT
    assert "A check that does not name the suite does not support the claim." \
        not in rc.READY_PROMPT
    assert ("   A claim that a test suite, lint, or build passes is also supported when a "
            "check in the mechanical facts with state success, on the head commit in "
            "checks.head, names that suite in its name or its text; cite it as "
            "check:<name> in the claim's evidence.\n" in rc.READY_PROMPT)
