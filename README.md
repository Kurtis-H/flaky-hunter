# flaky-hunter

![CI](https://github.com/Kurtis-H/flaky-hunter/actions/workflows/ci.yml/badge.svg)

**Find the tests that pass sometimes and fail other times**, and tell them apart from tests that are actually broken.

Point it at JUnit XML reports from several CI runs (pytest, Playwright, Jest, Maven and most other frameworks produce them), and it tells you which tests are flaky, which regressed, and which have always been failing.

```
$ flaky-hunter examples/runs
12 runs, 7 tests, 4 flaky or failing

[    flaky] tests.ui.shop::test_search_narrows_list  fail=50% flip=45%  FPFPPPPFFP
[    flaky] tests.ui.chat::test_chat_replies  fail=17% flip=36%  FPPPPPPFPP
[regressed] tests.api.reviews::test_post_review  fail=42% flip=9%  PPPPPFFFFF
[   broken] tests.api.auth::test_token_expiry  fail=100% flip=0%  FFFFFFFFFF
```

The last column is each test's last 10 results, oldest first: P for a pass, F for a failure.

## Why fail rate alone isn't enough

Two tests that both failed 5 out of 12 times can mean completely different things:

| History (P pass, F fail) | Fail rate | Flip rate | What it really is |
|---|---:|---:|---|
| PFPPFPFPFP | 42% | high | **Flaky**: a timing or environment problem |
| PPPPPFFFFF | 42% | low | **Regressed**: a real bug that shipped in run 8 |

**Flip rate** (how often the result changes between consecutive runs) separates them. A regressed test needs a bug fix, and a flaky test needs a stability fix. Retrying a regression only hides it, so that difference matters a lot.

## Statuses

| Status | Meaning | What to do |
|---|---|---|
| `flaky` | Passes and failures mixed | Fix the race or timing issue; quarantine if it flips 30%+ of the time (marked "quarantine") |
| `regressed` | Passed, then failed every run since | Find what changed at the first failing run |
| `broken` | Failed every run | A real failure, not flakiness |
| `recovered` | Failed, then passed every run since | Fixed. Nothing to do |
| `stable` | Passed every run | Nothing to do |
| `insufficient` | Fewer runs than `--min-runs` | Wait for more data |

## Install and use

```bash
pip install git+https://github.com/Kurtis-H/flaky-hunter
flaky-hunter reports/                       # a folder of JUnit XML files (one per run)
flaky-hunter "runs/**/*.xml" --format markdown -o flaky.md
flaky-hunter reports/ --format json         # for dashboards or other tools
flaky-hunter reports/ --fail-on-flaky       # exit 1 if anything is flaky (for CI gates)
```

Try it on the included sample data: `python examples/generate_sample.py && flaky-hunter examples/runs`

## GitHub Action

One CI run only produces one report, so the Action keeps a **rolling history of recent runs in the Actions cache**. It adds each new run, drops the oldest, and analyzes the rest. There's no database and no external service, and it costs nothing.

```yaml
- name: Run tests
  run: npx playwright test   # or pytest --junitxml=reports/junit.xml

- name: Hunt flaky tests
  if: always()               # run even when tests fail - that's when it matters
  uses: Kurtis-H/flaky-hunter@v1.0.1 # or pin its commit SHA, as this repo's own workflows do
  with:
    junit: reports/junit.xml
    history-size: 30
```

There's no release tag yet, so pin a commit from `main`, as above.

**Maven, Gradle and other one-file-per-class reports.** Surefire writes a `TEST-<class>.xml` per test class, so a single CI run is a directory of files. Set `run-per-dir: "true"` and the Action stores everything it's given in one step as one run (the CLI equivalent is `flaky-hunter --run-per-dir RUNS_DIR`, where each subdirectory is a run):

```yaml
- uses: Kurtis-H/flaky-hunter@<commit>
  if: always()
  with:
    junit: target/surefire-reports/*.xml
    run-per-dir: "true"
```

Without it, 30 runs of 40 classes would read as 1,200 one-class "runs", and no test would appear in enough of them to be judged.

Every analysis also writes a one-line notice on the check run, such as `2 flaky of 118 tests over 30 runs`, so a dashboard can read the result through the API without downloading anything. The report appears in the job summary. To also post it as a PR comment:

```yaml
- uses: marocchino/sticky-pull-request-comment@v2
  if: always() && github.event_name == 'pull_request'
  with:
    path: flaky-report.md
```

## Quarantine

A test that flips between pass and fail blocks every build it lands in, for reasons that have nothing to do with the change being built. `--quarantine-file` writes the quarantine candidates (flaky, 5+ runs, flipping at least 30% of the time) as JSON, and test runners read it back so those tests stop blocking while someone fixes them:

```bash
flaky-hunter reports/ --quarantine-file quarantine.json
pytest -p flaky_hunter.pytest_plugin --quarantine quarantine.json
```

The pytest plugin marks each listed test `xfail` (not strict). It still runs and is still reported, so its history keeps building, and it drops off the list by itself once it's stable again. A test that **regressed** (passed, then failed every run) never goes on the list: that's a bug to fix, and quarantining it would hide it. Each entry says how flaky the test was and its most common error.

For Playwright, build `grepInvert` from the titles:

```ts
// playwright.config.ts
import { existsSync, readFileSync } from "node:fs";
const escape = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
const quarantined: { name: string }[] = existsSync("quarantine.json")
  ? JSON.parse(readFileSync("quarantine.json", "utf8")).tests
  : [];
export default defineConfig({
  grepInvert: quarantined.length ? new RegExp(quarantined.map((t) => escape(t.name)).join("|")) : undefined,
});
```

In the GitHub Action, set `quarantine-file: quarantine.json` and upload it, or read it in a later job.

## Testing the tester

flaky-hunter reads XML written by other tools, so its own tests go past examples:

- **Fuzzing ([Atheris](https://github.com/google/atheris)).** [`fuzz/fuzz_parser.py`](fuzz/fuzz_parser.py) feeds coverage-guided random bytes through parsing, analysis and every report format. The rule: any input either parses or is refused with a clear error, and nothing else may escape. The first local runs found three crashes, and each one would have stopped a whole run instead of skipping one bad file:
  - an XML declaration with a misspelled encoding (`uft-8`), which raised `LookupError`;
  - an encoding the XML parser can't read (`utf-7`), which raised `ValueError`;
  - one file mixing suite timestamps with and without a time zone, which raised `TypeError` when the two were compared.

  Each is now a regression test, and CI fuzzes for three minutes on every change.
- **Mutation testing ([mutmut](https://github.com/boxed/mutmut)).** CI fails if fewer than 58% of mutants are killed (61% today). Mutation testing found that the quarantine plugin's test passed with the quarantine inverted, and that a test named `test_y[a::b]` was saved as `b]`. Both are fixed.

## Design decisions

- **Untrusted input is treated as untrusted.** Report files can come from pull requests, including forks. XML is parsed with `defusedxml` (blocking entity-expansion attacks like "billion laughs"), and test names and error messages are escaped before going into markdown, so a malicious test name can't inject HTML into a PR comment. Both behaviors have tests.
- **Errors are grouped by signature.** `Timeout 5012ms` and `Timeout 5098ms` are the same problem, so long numbers (timings, IDs) are normalized. Short numbers like HTTP status codes are kept, because `got 500` and `got 404` are different bugs.
- **Skips don't count.** A skipped test tells you nothing about flakiness, so it's left out of the history entirely.
- **A retry within one run counts as a failure.** If a test appears twice in one report and failed either time, it failed. Retries hide flakiness; this tool exists to surface it.
- **Bad files are skipped, not fatal.** One corrupt report shouldn't block the whole analysis, so it's reported on stderr and the rest continue.
- **One dependency.** Just `defusedxml`. Everything else is standard library.

## Roadmap

- [ ] Detect which commit a regression started at (needs commit SHA per run)
- [ ] Duration trends: flag tests that are getting slower
- [x] Quarantine list output that test runners can read (`--quarantine-file`, and a pytest plugin)

## License

MIT
