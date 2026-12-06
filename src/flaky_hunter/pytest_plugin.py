"""pytest plugin: tests on the quarantine list can't fail the build.

    pytest -p flaky_hunter.pytest_plugin --quarantine quarantine.json

Each listed test is marked xfail(strict=False): it runs and is reported as
usual, so its history keeps building in flaky-hunter, but its failures don't
fail the run. Test ids are matched the way pytest's own JUnit XML writes them
(dotted module and class, "::", the test name), which is what flaky-hunter read.
"""

from __future__ import annotations

import pytest

from flaky_hunter.quarantine import load_quarantine


def junit_id(nodeid: str) -> str:
    """ "tests/api/test_x.py::TestA::test_b[1]" -> "tests.api.test_x.TestA::test_b[1]"."""
    # Parameters can hold "::" themselves: split only the part before them.
    bracket = nodeid.find("[")
    base, params = (nodeid, "") if bracket < 0 else (nodeid[:bracket], nodeid[bracket:])
    parts = base.split("::")
    module = parts[0].removesuffix(".py").replace("/", ".").replace("\\", ".")
    classname = ".".join([module, *parts[1:-1]])
    return f"{classname}::{parts[-1]}{params}"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--quarantine",
        metavar="FILE",
        help="flaky-hunter quarantine file: listed tests run, but can't fail the build",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    path = config.getoption("--quarantine")
    if not path:
        return
    quarantined = load_quarantine(path)
    for item in items:
        if junit_id(item.nodeid) in quarantined:
            item.add_marker(
                pytest.mark.xfail(strict=False, reason="quarantined by flaky-hunter: flaky")
            )
