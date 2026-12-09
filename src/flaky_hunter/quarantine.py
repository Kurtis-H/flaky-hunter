"""A quarantine list: the tests flaky enough to stop blocking a build.

`flaky-hunter reports/ --quarantine-file quarantine.json` writes the quarantine
candidates (flaky, 5+ runs, flipping at least 30% of the time). Test runners
read it back:

* pytest: `pytest -p flaky_hunter.pytest_plugin --quarantine quarantine.json`
  marks each listed test xfail (not strict). It still runs and is still
  reported, so its history keeps building and it leaves the list once it's
  stable again; it just can't fail the build meanwhile.
* Playwright: `grepInvert` built from the list's titles (see the README).

A quarantined test is a debt, not a fix: the file says when each test went in,
how flaky it was, and its most common error, so someone can pick it up.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import UTC, datetime

from flaky_hunter.analyzer import TestStats

VERSION = 1


def to_quarantine(stats: Iterable[TestStats], now: datetime | None = None) -> str:
    when = (now or datetime.now(UTC)).isoformat(timespec="seconds")
    tests = [
        {
            "test_id": s.test_id,
            # Everything after the first "::": a pytest test's name, a Playwright test's
            # title. The class part never holds "::", but a parameter can ("test_y[a::b]").
            "name": s.test_id.partition("::")[2],
            "runs": s.runs,
            "fail_rate": round(s.fail_rate, 4),
            "flip_rate": round(s.flip_rate, 4),
            "top_error": s.top_error,
        }
        for s in stats
        if s.quarantine_candidate
    ]
    return json.dumps({"version": VERSION, "generated": when, "tests": tests}, indent=2) + "\n"


def load_quarantine(path: str) -> set[str]:
    """The test ids in a quarantine file. A missing or unreadable file quarantines nothing."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return set()
    if not isinstance(data, dict) or data.get("version") != VERSION:
        return set()
    tests = data.get("tests")
    if not isinstance(tests, list):
        return set()
    return {
        t["test_id"] for t in tests if isinstance(t, dict) and isinstance(t.get("test_id"), str)
    }
