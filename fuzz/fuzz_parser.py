"""Coverage-guided fuzzing (Atheris) of everything a JUnit file flows through.

flaky-hunter reads XML written by other tools, sometimes from forks, so every
input is untrusted. The rule: any bytes either parse, or are refused with a
ReportError. Any other exception is a bug, and so is a report that can't be
analysed and rendered.

    python fuzz/fuzz_parser.py -atheris_runs=200000 fuzz/corpus
"""

import os
import sys
import tempfile

import atheris

with atheris.instrument_imports():
    from flaky_hunter.analyzer import analyze
    from flaky_hunter.parser import ReportError, order_runs, parse_junit
    from flaky_hunter.quarantine import to_quarantine
    from flaky_hunter.report import to_json, to_markdown, to_text

_fd, PATH = tempfile.mkstemp(suffix=".xml")
os.close(_fd)


def one(data: bytes) -> None:
    with open(PATH, "wb") as f:
        f.write(data)
    try:
        run = parse_junit(PATH)
    except ReportError:
        return
    # Three runs of the same file, so tests have enough history to be classified.
    stats = analyze(order_runs([run, run, run]))
    to_markdown(stats, 3)
    to_json(stats, 3)
    to_text(stats, 3)
    to_quarantine(stats)


if __name__ == "__main__":
    atheris.Setup(sys.argv, one)
    atheris.Fuzz()
