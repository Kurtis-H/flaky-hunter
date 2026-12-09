"""Parse JUnit XML files (pytest, Playwright, Jest, Maven...) into test runs.

Each file is treated as one CI run. XML is parsed with defusedxml because report files
can come from forks and pull requests - i.e. untrusted input - and the standard library
parser is exposed to entity-expansion attacks ("billion laughs").
"""

from __future__ import annotations

import glob
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException


class Outcome(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass
class TestResult:
    test_id: str
    outcome: Outcome
    message: str = ""
    duration: float = 0.0


@dataclass
class Run:
    source: str
    timestamp: datetime | None
    results: dict[str, TestResult] = field(default_factory=dict)


class ReportError(Exception):
    """A report file could not be read. The CLI skips it with a warning."""


def _test_id(case) -> str:
    classname = (case.get("classname") or "").strip()
    name = (case.get("name") or "").strip()
    return f"{classname}::{name}" if classname else name


def _parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _outcome(case) -> tuple[Outcome, str]:
    for tag in ("failure", "error"):
        node = case.find(tag)
        if node is not None:
            message = node.get("message") or (node.text or "")
            return Outcome.FAILED, message.strip()
    if case.find("skipped") is not None:
        return Outcome.SKIPPED, ""
    return Outcome.PASSED, ""


def parse_junit(path: str) -> Run:
    try:
        root = SafeET.parse(path).getroot()
    except DefusedXmlException as exc:
        raise ReportError(f"{path}: rejected unsafe XML ({type(exc).__name__})") from exc
    except (SafeET.ParseError, OSError) as exc:
        raise ReportError(f"{path}: {exc}") from exc
    except (LookupError, ValueError) as exc:
        # An XML declaration naming an encoding Python doesn't know ("uft-8": LookupError)
        # or that its XML parser can't read ("shift_jis": ValueError). Found by fuzzing:
        # both escaped and stopped the whole run.
        raise ReportError(f"{path}: {exc}") from exc

    suites = [root] if root.tag == "testsuite" else root.iter("testsuite")
    if root.tag not in ("testsuite", "testsuites"):
        raise ReportError(f"{path}: not a JUnit report (root element <{root.tag}>)")

    run = Run(source=os.path.basename(path), timestamp=None)
    timestamps = []
    for suite in suites:
        ts = _parse_timestamp(suite.get("timestamp"))
        if ts:
            timestamps.append(ts)
        for case in suite.iter("testcase"):
            outcome, message = _outcome(case)
            test_id = _test_id(case)
            try:
                duration = float(case.get("time") or 0)
            except ValueError:
                duration = 0.0
            # If a test appears twice in one file (e.g. a retry), any failure wins.
            existing = run.results.get(test_id)
            if existing and existing.outcome == Outcome.FAILED:
                continue
            run.results[test_id] = TestResult(test_id, outcome, message, duration)

    if not timestamps:
        ts = _parse_timestamp(root.get("timestamp"))
        if ts:
            timestamps.append(ts)
    # Suites can mix timestamps with and without an offset: compare them as UTC instants
    # (a plain min() raised TypeError; found by fuzzing).
    run.timestamp = min(timestamps, key=_utc) if timestamps else None
    return run


def parse_run_dir(path: str, warn=None) -> Run:
    """Every JUnit file under one directory as a single run.

    Maven Surefire and Gradle write one file per test class, so one CI run is a directory of
    files, not one file. A file that can't be read is skipped (reported through warn) and the
    run kept; a directory with no readable file is refused like a bad report.
    """
    files = sorted(glob.glob(os.path.join(path, "**", "*.xml"), recursive=True))
    run = Run(source=os.path.basename(os.path.normpath(path)), timestamp=None)
    timestamps = []
    for file in files:
        try:
            part = parse_junit(file)
        except ReportError as exc:
            if warn:
                warn(exc)
            continue
        if part.timestamp:
            timestamps.append(part.timestamp)
        for test_id, result in part.results.items():
            existing = run.results.get(test_id)
            if existing and existing.outcome == Outcome.FAILED:
                continue
            run.results[test_id] = result
    if not run.results and not timestamps:
        raise ReportError(f"{path}: no readable JUnit reports in this run's directory")
    run.timestamp = min(timestamps, key=_utc) if timestamps else None
    return run


def order_runs(runs: list[Run]) -> list[Run]:
    """Oldest first. Uses report timestamps when every run has one, otherwise file names."""
    if runs and all(r.timestamp for r in runs):
        # Compare instants: convert each offset to UTC (dropping it would put
        # 10:00+02:00 after 09:00Z), and read a timestamp with none as UTC.
        return sorted(runs, key=lambda r: (_utc(r.timestamp), r.source))
    return sorted(runs, key=lambda r: r.source)


def _utc(ts: datetime | None) -> datetime:
    """The instant as UTC; no offset means UTC. Only called once every run has a timestamp."""
    assert ts is not None
    return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)
