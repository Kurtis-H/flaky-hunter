from pathlib import Path

import pytest

from flaky_hunter.analyzer import Status, analyze, error_signature
from flaky_hunter.cli import EXIT_FLAKY_FOUND, EXIT_OK, EXIT_USAGE, main
from flaky_hunter.parser import Outcome, ReportError, order_runs, parse_junit
from flaky_hunter.report import to_markdown


def write_run(tmp_path: Path, name: str, cases: dict[str, str], timestamp: str = "") -> Path:
    """cases: {"Class::test": "pass" | "fail" | "skip" | "error"}"""
    body = []
    for test_id, result in cases.items():
        classname, test_name = test_id.split("::")
        child = {
            "pass": "",
            "fail": '<failure message="boom 12345ms">trace</failure>',
            "error": '<error message="crashed">trace</error>',
            "skip": "<skipped/>",
        }[result]
        body.append(
            f'<testcase classname="{classname}" name="{test_name}" time="0.1">{child}</testcase>'
        )
    ts = f' timestamp="{timestamp}"' if timestamp else ""
    xml = f'<testsuites><testsuite name="s"{ts}>{"".join(body)}</testsuite></testsuites>'
    path = tmp_path / name
    path.write_text(xml, encoding="utf-8")
    return path


def runs_from(tmp_path, sequence: list[str], test_id: str = "A::t"):
    return [
        parse_junit(str(write_run(tmp_path, f"run-{i:02d}.xml", {test_id: r})))
        for i, r in enumerate(sequence)
    ]


# --- parsing -----------------------------------------------------------------


def test_parses_outcomes_and_messages(tmp_path):
    run = parse_junit(
        str(
            write_run(
                tmp_path,
                "r.xml",
                {"A::ok": "pass", "A::bad": "fail", "A::err": "error", "A::s": "skip"},
            )
        )
    )
    assert run.results["A::ok"].outcome == Outcome.PASSED
    assert run.results["A::bad"].outcome == Outcome.FAILED
    assert run.results["A::bad"].message == "boom 12345ms"
    assert run.results["A::err"].outcome == Outcome.FAILED, "errors count as failures"
    assert run.results["A::s"].outcome == Outcome.SKIPPED


def test_parses_bare_testsuite_root(tmp_path):
    path = tmp_path / "r.xml"
    path.write_text('<testsuite name="x"><testcase classname="A" name="t"/></testsuite>')
    assert "A::t" in parse_junit(str(path)).results


def test_failure_wins_when_test_appears_twice(tmp_path):
    path = tmp_path / "r.xml"
    path.write_text(
        '<testsuite><testcase classname="A" name="t"><failure message="x"/></testcase>'
        '<testcase classname="A" name="t"/></testsuite>'
    )
    assert parse_junit(str(path)).results["A::t"].outcome == Outcome.FAILED


def test_rejects_entity_expansion_attack(tmp_path):
    path = tmp_path / "evil.xml"
    path.write_text(
        '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">'
        '<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]>'
        "<testsuite><testcase classname='A' name='&lol2;'/></testsuite>"
    )
    with pytest.raises(ReportError, match="unsafe XML"):
        parse_junit(str(path))


@pytest.mark.parametrize("content", ["not xml at all", "<html><body/></html>"])
def test_rejects_non_junit_files(tmp_path, content):
    path = tmp_path / "bad.xml"
    path.write_text(content)
    with pytest.raises(ReportError):
        parse_junit(str(path))


def test_orders_runs_by_timestamp_not_filename(tmp_path):
    later = parse_junit(str(write_run(tmp_path, "a.xml", {"A::t": "pass"}, "2026-11-02T00:00:00")))
    earlier = parse_junit(
        str(write_run(tmp_path, "b.xml", {"A::t": "pass"}, "2026-11-01T00:00:00"))
    )
    assert [r.source for r in order_runs([later, earlier])] == ["b.xml", "a.xml"]


def test_orders_runs_from_different_time_zones_by_the_real_instant(tmp_path):
    # 10:00 at UTC+2 is 08:00 UTC, an hour before 09:00 UTC. Dropping the
    # offsets instead of converting them put it second.
    utc = parse_junit(
        str(write_run(tmp_path, "a.xml", {"A::t": "pass"}, "2026-11-01T09:00:00+00:00"))
    )
    plus_two = parse_junit(
        str(write_run(tmp_path, "b.xml", {"A::t": "pass"}, "2026-11-01T10:00:00+02:00"))
    )
    assert [r.source for r in order_runs([utc, plus_two])] == ["b.xml", "a.xml"]


def test_reads_a_timestamp_without_an_offset_as_utc(tmp_path):
    naive = parse_junit(str(write_run(tmp_path, "a.xml", {"A::t": "pass"}, "2026-11-01T08:30:00")))
    plus_two = parse_junit(
        str(write_run(tmp_path, "b.xml", {"A::t": "pass"}, "2026-11-01T10:00:00+02:00"))
    )
    assert [r.source for r in order_runs([naive, plus_two])] == ["b.xml", "a.xml"]


def test_falls_back_to_filename_order_without_timestamps(tmp_path):
    b = parse_junit(str(write_run(tmp_path, "b.xml", {"A::t": "pass"})))
    a = parse_junit(str(write_run(tmp_path, "a.xml", {"A::t": "pass"})))
    assert [r.source for r in order_runs([b, a])] == ["a.xml", "b.xml"]


# --- classification -----------------------------------------------------------


@pytest.mark.parametrize(
    ("sequence", "expected"),
    [
        (["pass"] * 5, Status.STABLE),
        (["fail"] * 5, Status.BROKEN),
        (["pass", "fail", "pass", "fail", "pass"], Status.FLAKY),
        (["pass", "pass", "pass", "fail", "fail"], Status.REGRESSED),
        (["fail", "fail", "pass", "pass", "pass"], Status.RECOVERED),
        (["pass", "fail"], Status.INSUFFICIENT),
    ],
)
def test_classification(tmp_path, sequence, expected):
    (stats,) = analyze(runs_from(tmp_path, sequence))
    assert stats.status == expected


def test_skips_are_ignored_not_counted_as_runs(tmp_path):
    (stats,) = analyze(runs_from(tmp_path, ["pass", "skip", "pass", "skip", "pass"]))
    assert stats.runs == 3
    assert stats.status == Status.STABLE


def test_flip_rate_maths(tmp_path):
    (stats,) = analyze(runs_from(tmp_path, ["pass", "fail", "pass", "fail", "pass"]))
    assert stats.flips == 4
    assert stats.flip_rate == 1.0
    assert stats.fail_rate == pytest.approx(0.4)


def test_quarantine_candidate_needs_enough_runs_and_flips(tmp_path):
    (tmp_path / "often").mkdir()
    (tmp_path / "rare").mkdir()
    (often,) = analyze(runs_from(tmp_path / "often", ["pass", "fail"] * 3))
    (rare,) = analyze(runs_from(tmp_path / "rare", ["pass"] * 8 + ["fail", "pass"]))
    assert often.quarantine_candidate
    assert rare.status == Status.FLAKY and not rare.quarantine_candidate


def test_flaky_tests_sort_first(tmp_path):
    runs = [
        parse_junit(str(write_run(tmp_path, f"r{i}.xml", {"A::stable": "pass", "A::flaky": r})))
        for i, r in enumerate(["pass", "fail", "pass", "fail"])
    ]
    assert [s.test_id for s in analyze(runs)] == ["A::flaky", "A::stable"]


@pytest.mark.parametrize(
    ("a", "b", "same"),
    [
        ("Timeout 5012ms exceeded", "Timeout 5098ms exceeded", True),
        ("expected 201, got 500", "expected 201, got 404", False),  # status codes matter
        ("took 1.234s", "took 9.876s", True),
        ("id 0xdeadbeef", "id 0xcafe", True),
        ("first line\nstack trace 1", "first line\nstack trace 2", True),
    ],
)
def test_error_signature_grouping(a, b, same):
    assert (error_signature(a) == error_signature(b)) is same


# --- reporting ------------------------------------------------------------------


def test_markdown_escapes_untrusted_text(tmp_path):
    path = tmp_path / "r1.xml"
    runs = []
    for i, result in enumerate(["pass", "fail", "pass", "fail"]):
        failure = (
            '<failure message="&lt;img src=x onerror=alert(1)&gt; | col"/>'
            if result == "fail"
            else ""
        )
        path = tmp_path / f"r{i}.xml"
        path.write_text(
            f'<testsuite><testcase classname="A" name="t|x">{failure}</testcase></testsuite>'
        )
        runs.append(parse_junit(str(path)))
    md = to_markdown(analyze(runs), len(runs))
    assert "<img" not in md
    assert "&lt;img" in md
    assert "t\\|x" in md, "pipes must not break the table"


# --- CLI --------------------------------------------------------------------------


def test_cli_exit_codes(tmp_path, capsys):
    runs_from(tmp_path, ["pass", "fail", "pass", "fail"])
    assert main([str(tmp_path), "--fail-on-flaky"]) == EXIT_FLAKY_FOUND
    assert main([str(tmp_path)]) == EXIT_OK
    assert main([str(tmp_path / "nothing-here" / "*.xml")]) == EXIT_USAGE


def test_cli_skips_bad_files_and_keeps_going(tmp_path, capsys):
    runs_from(tmp_path, ["pass", "pass", "pass"])
    (tmp_path / "broken.xml").write_text("garbage")
    assert main([str(tmp_path), "--format", "json"]) == EXIT_OK
    captured = capsys.readouterr()
    assert "skipping" in captured.err
    assert '"runs": 3' in captured.out


def test_cli_writes_output_file(tmp_path):
    runs_from(tmp_path, ["pass", "fail", "pass"])
    out = tmp_path / "report.md"
    assert main([str(tmp_path / "*.xml"), "--format", "markdown", "-o", str(out)]) == EXIT_OK
    assert out.read_text().startswith("## Flaky test report")


def test_example_data_finds_planted_problems():
    examples = Path(__file__).parent.parent / "examples" / "runs"
    runs = order_runs([parse_junit(str(p)) for p in sorted(examples.glob("*.xml"))])
    by_id = {s.test_id: s.status for s in analyze(runs)}
    assert by_id["tests.ui.shop::test_search_narrows_list"] == Status.FLAKY
    assert by_id["tests.api.reviews::test_post_review"] == Status.REGRESSED
    assert by_id["tests.api.auth::test_token_expiry"] == Status.BROKEN
    assert by_id["tests.api.products::test_lists_products"] == Status.STABLE


# --- quarantine list -----------------------------------------------------------


def test_quarantine_file_lists_only_candidates(tmp_path):
    import json

    reports = tmp_path / "runs"
    reports.mkdir()
    flaky = ["pass", "fail", "pass", "fail", "pass", "fail"]
    regressed = ["pass", "pass", "pass", "fail", "fail", "fail"]
    for i, (a, b) in enumerate(zip(flaky, regressed, strict=True)):
        write_run(
            reports,
            f"run-{i:02d}.xml",
            {"tests.ui.shop::test_search": a, "tests.api::test_post": b},
        )
    out = tmp_path / "quarantine.json"
    assert main([str(reports), "--quarantine-file", str(out)]) == EXIT_OK
    data = json.loads(out.read_text())
    assert data["version"] == 1
    # The regression has to be fixed, not hidden: it never goes on the list.
    assert [t["test_id"] for t in data["tests"]] == ["tests.ui.shop::test_search"]
    assert data["tests"][0]["name"] == "test_search"
    assert data["tests"][0]["runs"] == 6
    assert data["tests"][0]["fail_rate"] == 0.5
    assert data["tests"][0]["flip_rate"] == 1.0


def test_a_missing_or_foreign_quarantine_file_quarantines_nothing(tmp_path):
    from flaky_hunter.quarantine import load_quarantine

    assert load_quarantine(str(tmp_path / "absent.json")) == set()
    (tmp_path / "junk.json").write_text("not json")
    assert load_quarantine(str(tmp_path / "junk.json")) == set()
    (tmp_path / "v9.json").write_text('{"version": 9, "tests": [{"test_id": "a::b"}]}')
    assert load_quarantine(str(tmp_path / "v9.json")) == set()


@pytest.mark.parametrize(
    ("nodeid", "junit"),
    [
        ("tests/test_x.py::test_a", "tests.test_x::test_a"),
        ("tests/api/test_x.py::TestA::test_b[1]", "tests.api.test_x.TestA::test_b[1]"),
        ("test_top.py::test_c[a::b]", "test_top::test_c[a::b]"),
    ],
)
def test_pytest_ids_match_what_junit_xml_writes(nodeid, junit):
    from flaky_hunter.pytest_plugin import junit_id

    assert junit_id(nodeid) == junit


def test_the_pytest_plugin_lets_a_quarantined_test_fail_without_failing_the_run(pytester):
    pytester.makepyfile(
        test_sample="""
        def test_flaky():
            assert False

        def test_flaky_passing_today():
            assert True

        def test_solid():
            assert False

        def test_fine():
            assert True
        """
    )
    pytester.makefile(
        ".json",
        quarantine='{"version": 1, "tests": [{"test_id": "test_sample::test_flaky"},'
        ' {"test_id": "test_sample::test_flaky_passing_today"}]}',
    )
    result = pytester.runpytest(
        "-p", "flaky_hunter.pytest_plugin", "--quarantine", "quarantine.json", "-rxX"
    )
    # Only the unquarantined failure counts. A quarantined test that passes is reported
    # as xpassed, not failed (strict=False): a flaky test passing is no news. Each test
    # gets a different outcome, so marking the wrong ones can't give the same counts
    # (mutation testing found the old version could: it had two failing tests).
    result.assert_outcomes(failed=1, passed=1, xfailed=1, xpassed=1)
    result.stdout.fnmatch_lines(["*XFAIL*test_flaky*quarantined by flaky-hunter*"])


# --- added from mutation testing (Dec 2026) ---------------------------------------
# Each test below kills mutants that survived the suite: changes to the code that no
# existing test noticed.


def test_one_failure_after_passes_is_a_regression_not_a_recovery(tmp_path):
    (stats,) = analyze(runs_from(tmp_path, ["pass", "pass", "pass", "pass", "fail"]))
    assert stats.status == Status.REGRESSED
    (tmp_path / "b").mkdir()
    (stats,) = analyze(runs_from(tmp_path / "b", ["fail", "fail", "fail", "fail", "pass"]))
    assert stats.status == Status.RECOVERED


def test_a_skipped_test_does_not_hide_the_rest_of_its_run(tmp_path):
    runs = [
        parse_junit(str(write_run(tmp_path, f"r{i}.xml", {"A::skipped": "skip", "A::later": r})))
        for i, r in enumerate(["pass", "pass", "pass"])
    ]
    assert [(s.test_id, s.runs) for s in analyze(runs)] == [("A::later", 3)]


def test_the_most_frequent_error_is_the_one_reported(tmp_path):
    runs = []
    for i, message in enumerate(["timeout", "timeout", "assert 1 == 2", "timeout"]):
        path = tmp_path / f"r{i}.xml"
        path.write_text(
            f'<testsuite><testcase classname="A" name="t"><failure message="{message}"/>'
            "</testcase></testsuite>"
        )
        runs.append(parse_junit(str(path)))
    (stats,) = analyze(runs)
    assert stats.errors[error_signature("timeout")] == 3
    assert stats.top_error == error_signature("timeout")


def test_flaky_tests_are_ranked_by_flip_rate_then_fail_rate(tmp_path):
    sequences = {
        "A::rarely": ["pass", "pass", "pass", "fail", "pass", "pass"],  # 2 flips of 5
        "A::always": ["pass", "fail", "pass", "fail", "pass", "fail"],  # 5 flips of 5
        "A::often": ["fail", "pass", "fail", "pass", "fail", "fail"],  # 4 flips, more failures
        "A::often2": ["pass", "fail", "pass", "fail", "pass", "pass"],  # 4 flips, fewer
    }
    runs = [
        parse_junit(
            str(write_run(tmp_path, f"r{i}.xml", {t: seq[i] for t, seq in sequences.items()}))
        )
        for i in range(6)
    ]
    assert [s.test_id for s in analyze(runs)] == ["A::always", "A::often", "A::often2", "A::rarely"]


def test_markdown_escapes_backslashes_angle_brackets_backticks_and_newlines(tmp_path):
    runs = []
    for i, result in enumerate(["pass", "fail", "pass", "fail"]):
        failure = '<failure message="a\\b &gt; c `code`"/>' if result == "fail" else ""
        path = tmp_path / f"r{i}.xml"
        path.write_text(
            f'<testsuite><testcase classname="A" name="t&#10;x">{failure}</testcase></testsuite>'
        )
        runs.append(parse_junit(str(path)))
    md = to_markdown(analyze(runs), len(runs))
    row = next(line for line in md.splitlines() if "A::t" in line and "|" in line)
    assert "a\\\\b" in row
    assert "&gt; c" in row and "> c" not in row
    assert "'code'" in row and "`code`" not in row
    assert "A::t x" in row, "a newline in a test name must not split the table row"


def test_a_test_without_a_class_is_named_by_its_name_alone(tmp_path):
    path = tmp_path / "r.xml"
    path.write_text('<testsuite><testcase name="lonely"/></testsuite>')
    (result,) = parse_junit(str(path)).results.values()
    assert result.test_id == "lonely"


def test_a_failure_without_a_message_uses_its_text(tmp_path):
    path = tmp_path / "r.xml"
    path.write_text(
        '<testsuite><testcase classname="A" name="t"><failure>boom</failure></testcase></testsuite>'
    )
    (result,) = parse_junit(str(path)).results.values()
    assert result.outcome == Outcome.FAILED
    assert result.message == "boom"
    path.write_text('<testsuite><testcase classname="A" name="t"/></testsuite>')
    (result,) = parse_junit(str(path)).results.values()
    assert result.message == ""


def test_a_quarantined_name_keeps_a_parameter_that_holds_a_double_colon(tmp_path):
    import json

    from flaky_hunter.quarantine import to_quarantine

    runs = []
    for i, result in enumerate(["pass", "fail"] * 3):
        failure = '<failure message="boom"/>' if result == "fail" else ""
        path = tmp_path / f"r{i}.xml"
        path.write_text(
            f'<testsuite><testcase classname="tests.api.x" name="test_y[a::b]">{failure}'
            "</testcase></testsuite>"
        )
        runs.append(parse_junit(str(path)))
    data = json.loads(to_quarantine(analyze(runs)))
    assert data["tests"][0]["name"] == "test_y[a::b]"


# --- found by fuzzing (Atheris, Dec 2026) -----------------------------------------


@pytest.mark.parametrize(
    "header",
    [
        '<?xml version="1.0" encoding="uft-8"?>',  # LookupError
        '<?xml version="1.0" encoding="no-such-codec"?>',
        '<?xml version="1.0" encoding="shift_jis"?>',  # ValueError: multi-byte encodings...
    ],
)
def test_an_unknown_encoding_is_refused_like_any_bad_file(tmp_path, header):
    # The parser raised LookupError, which the CLI didn't expect: one report with a
    # typo in its XML declaration stopped the whole run instead of being skipped.
    path = tmp_path / "r.xml"
    path.write_text(header + '<testsuite><testcase classname="A" name="t"/></testsuite>')
    with pytest.raises(ReportError):
        parse_junit(str(path))


def test_the_cli_skips_a_file_with_an_unknown_encoding(tmp_path, capsys):
    write_run(tmp_path, "good-1.xml", {"A::t": "pass"})
    (tmp_path / "bad.xml").write_text('<?xml version="1.0" encoding="uft-8"?><testsuite/>')
    assert main([str(tmp_path)]) == EXIT_OK
    assert "bad.xml" in capsys.readouterr().err


def test_suites_with_and_without_a_time_zone_in_one_file_still_parse(tmp_path):
    # Two suites, one timestamp with an offset and one without: comparing them raised
    # TypeError (naive vs aware) and stopped the run. Found by fuzzing.
    path = tmp_path / "r.xml"
    path.write_text(
        "<testsuites>"
        '<testsuite timestamp="2026-12-01T10:00:00"><testcase classname="A" name="t"/></testsuite>'
        '<testsuite timestamp="2026-12-01T09:00:00+00:00">'
        '<testcase classname="A" name="u"/></testsuite>'
        "</testsuites>"
    )
    run = parse_junit(str(path))
    assert run.timestamp is not None and run.timestamp.hour == 9


# ---------- one directory per run (Maven Surefire writes one file per test class) ----------


def _surefire_run(root: Path, run: str, classes: dict[str, str], timestamp: str) -> None:
    """A run as Surefire leaves it: one TEST-<class>.xml per test class."""
    d = root / run / "target" / "surefire-reports"
    d.mkdir(parents=True)
    for cls, outcome in classes.items():
        body = "<failure message='boom'/>" if outcome == "fail" else ""
        (d / f"TEST-{cls}.xml").write_text(
            f'<testsuite name="{cls}" timestamp="{timestamp}">'
            f'<testcase classname="{cls}" name="t">{body}</testcase></testsuite>'
        )


def _surefire_history(tmp_path: Path) -> Path:
    root = tmp_path / "runs"
    # OrderTest flips between runs; VenueTest always passes.
    for i, outcome in enumerate(["pass", "fail", "pass", "fail"]):
        _surefire_run(
            root,
            f"run-{i}",
            {"OrderTest": outcome, "VenueTest": "pass"},
            f"2026-12-0{i + 1}T09:00:00",
        )
    return root


def test_each_subdirectory_is_one_run_when_asked(tmp_path, capsys):
    root = _surefire_history(tmp_path)
    assert main([str(root), "--run-per-dir", "--format", "json"]) == EXIT_OK
    import json

    report = json.loads(capsys.readouterr().out)
    assert report["runs"] == 4
    by_id = {t["test_id"]: t["status"] for t in report["tests"]}
    assert by_id == {"OrderTest::t": "flaky", "VenueTest::t": "stable"}


def test_without_it_every_class_file_counts_as_a_run(tmp_path, capsys):
    # Why the option exists: 4 runs of 2 classes read as 8 one-test "runs", and no test
    # appears in enough of them to be judged.
    root = _surefire_history(tmp_path)
    main([str(root), "--format", "json"])
    import json

    report = json.loads(capsys.readouterr().out)
    assert report["runs"] == 8


def test_a_bad_file_in_a_run_is_skipped_and_the_run_kept(tmp_path, capsys):
    root = _surefire_history(tmp_path)
    (root / "run-0" / "target" / "surefire-reports" / "broken.xml").write_text("<testsuite")
    assert main([str(root), "--run-per-dir", "--format", "json"]) == EXIT_OK
    import json

    out = capsys.readouterr()
    assert json.loads(out.out)["runs"] == 4
    assert "broken.xml" in out.err
