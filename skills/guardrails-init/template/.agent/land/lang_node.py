"""land's TypeScript and JavaScript adapter (see adapter.py): Vitest, its V8 coverage, and the project's own
TypeScript parser through ts-bodies.mjs.

Vitest cannot attribute coverage to a single test, so the unit of the map is the test file: the map runs each test
file alone with V8 coverage and maps every test ID of that file to the repository files the run executed, plus the
test file itself. A selection therefore runs whole test files.

The map run needs @vitest/coverage-v8 at exactly the installed Vitest version. When the project does not have it,
build_units adds it with pnpm and at once restores package.json, the lockfile and pnpm-workspace.yaml byte for
byte, before any test runs: the package stays in node_modules for this run only, and the tests run on a tree that
is exactly HEAD, so the map is of HEAD. A copy of the project elsewhere would change every absolute path the tests
and the coverage see, and installing into a separate directory would load a second Vitest; both are less faithful.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

import land
from adapter import Adapter, AdapterError, UnitsRun

VITEST_CONFIG = ".agent/test-support/vitest.config.ts"
COVERAGE_PACKAGE = "@vitest/coverage-v8"
BODIES_SCRIPT = Path(__file__).resolve().parent / "ts-bodies.mjs"
PARSE_TIMEOUT_SECONDS = 300
# Files pnpm may write when it adds a package; build_units restores each to its state at HEAD.
PNPM_WRITES = ("package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml")
# Directories whose files are never map entries (the kit, dependencies), as in pytest_land.
EXCLUDED_DIRS = (".agent", ".git", "node_modules")
# Characters picomatch reads as glob syntax in an --exclude pattern; each is escaped with a backslash.
GLOB_SYNTAX = re.compile(r"([\\*?\[\]{}()!+@|])")
# Line separators other than \n, \r\n and \r: Python and TypeScript count lines differently around them.
UNUSUAL_LINE_BREAKS = re.compile("[\x0b\x0c\x1c\x1d\x1e\x85  ]")

# Code or data loaded by a name computed at run time, or files embedded or read (rule 6): coverage of the full
# suite cannot tell which change such code affects. require( and import( pass only with one string literal.
DYNAMIC_NODE = re.compile(
    r"\brequire\s*\(\s*(?!(?:'[^'\\\n]*'|\"[^\"\\\n]*\")\s*\))"
    r"|\bimport\s*\(\s*(?!(?:'[^'\\\n]*'|\"[^\"\\\n]*\")\s*[,)])"
    r"|\brequire\s*\.\s*context\b"
    r"|\bimport\s*\.\s*meta\s*\.\s*glob"
    r"|\beval\s*\("
    r"|\bFunction\s*\("
    r"|\.\s*constructor\s*\("
    r"|\b(?:runInThisContext|runInNewContext|runInContext|compileFunction|SourceTextModule)\b"
    r"|\bfs\s*\.\s*(?:read|open)\w*"
    r"|\b(?:readFile|readFileSync|createReadStream|readdir|readdirSync|opendir|opendirSync|readlink|readlinkSync"
    r"|readv|readvSync|openSync|openAsBlob|readJson|readJsonSync|readJSON)\b"
)


class ParserError(Exception):
    """ts-bodies.mjs could not read the texts at all: no node, no `typescript` package, or unusable output."""


@dataclass(frozen=True)
class Reading:
    """ts-bodies.mjs's reading of one text: one class per line ("b" inside a function body, "c" blank or comment
    only, "o" other), or why the text does not parse."""

    lines: Optional[str]
    error: Optional[str]


def read_sources(texts: Sequence[str]) -> Tuple[Reading, ...]:
    """Each text as ts-bodies.mjs reads it with the project's `typescript` package; ParserError when it cannot."""
    try:
        done = subprocess.run(
            ["node", str(BODIES_SCRIPT)],
            input=json.dumps({"texts": list(texts)}),
            capture_output=True,
            text=True,
            timeout=PARSE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ParserError(f"node cannot run {BODIES_SCRIPT.name}: {error}") from error
    if done.returncode != 0:
        raise ParserError(f"{BODIES_SCRIPT.name} failed ({done.returncode}): {done.stderr.strip()[:500]}")
    try:
        value = json.loads(done.stdout)
    except ValueError as error:
        raise ParserError(f"{BODIES_SCRIPT.name} printed no JSON: {error}") from error
    results = value.get("results") if isinstance(value, dict) else None
    if not isinstance(results, list) or len(results) != len(texts):
        raise ParserError(f"{BODIES_SCRIPT.name} did not return one result per text")
    readings: List[Reading] = []
    for result in results:
        lines = result.get("lines") if isinstance(result, dict) else None
        error = result.get("error") if isinstance(result, dict) else None
        if isinstance(lines, str) and re.fullmatch(r"[bco]*", lines) and error is None:
            readings.append(Reading(lines=lines, error=None))
        elif isinstance(error, str) and lines is None:
            readings.append(Reading(lines=None, error=error))
        else:
            raise ParserError(f"{BODIES_SCRIPT.name} returned a result that is neither lines nor an error")
    return tuple(readings)


def node_source_problems(before: str, after: str) -> Tuple[str, ...]:
    """Why a change to a JS or TS source file cannot be tied to the tests that executed it (rules 5 and 6).

    A changed line outside every function body (module-level code, class bodies, decorators, signatures, default
    values, types) is a problem, as is any code loaded or file read by a computed name. Blank lines and comments
    execute nothing and are ignored. Fails closed: a text that does not parse, or no node or `typescript`
    package to parse it with, is a problem too.
    """
    for text in (before, after):
        found = DYNAMIC_NODE.search(text)
        if found is not None:
            return (f"loads code or reads files by a name computed at run time ({found.group(0).strip()})",)
        if UNUSUAL_LINE_BREAKS.search(text) is not None:
            return ("holds a line separator other than \\n, \\r\\n or \\r",)
    try:
        readings = read_sources([before, after])
    except ParserError as error:
        return (f"cannot be parsed: {error}",)
    for label, reading in zip(("before", "after"), readings):
        if reading.lines is None:
            return (f"cannot be parsed ({label} the change): {reading.error}",)
    old_lines, new_lines = land.changed_line_numbers(before, after)
    problems = [
        f"line {number} is outside a function body"
        for number in sorted(new_lines)
        if line_class(readings[1], number) not in ("b", "c")
    ]
    problems += [
        f"removed line {number} was outside a function body"
        for number in sorted(old_lines)
        if line_class(readings[0], number) not in ("b", "c")
    ]
    return tuple(problems)


def line_class(reading: Reading, number: int) -> str:
    """The class of a 1-based line; a line the reading does not cover is "o", outside any body."""
    lines = reading.lines or ""
    return lines[number - 1] if 0 < number <= len(lines) else "o"


def node_test_problems(text: str) -> Tuple[str, ...]:
    """A changed test file runs whole; it only has to parse, so its tests can be told apart (rule 7)."""
    if UNUSUAL_LINE_BREAKS.search(text) is not None:
        return ("holds a line separator other than \\n, \\r\\n or \\r",)
    try:
        reading = read_sources([text])[0]
    except ParserError as error:
        return (f"cannot be parsed: {error}",)
    return () if reading.lines is not None else (f"cannot be parsed: {reading.error}",)


def without_mutation_run() -> Dict[str, str]:
    """The environment for the kit's test targets: MUTATION_RUN would switch the Makefile to the mutation config."""
    environment = dict(os.environ)
    environment.pop("MUTATION_RUN", None)
    return environment


def package_version(name: str) -> Optional[str]:
    """The version of a package installed in the project's node_modules, or None when it is not installed."""
    manifest = Path("node_modules") / name / "package.json"
    if not manifest.is_file():
        return None
    value = json.loads(manifest.read_text())
    version = value.get("version") if isinstance(value, dict) else None
    if not isinstance(version, str):
        raise AdapterError(f"{manifest} has no version")
    return version


def node_version() -> str:
    try:
        done = subprocess.run(["node", "--version"], capture_output=True, text=True)
    except OSError as error:
        raise AdapterError(f"node cannot run: {error}") from error
    if done.returncode != 0:
        raise AdapterError(f"node --version failed ({done.returncode}): {done.stderr.strip()}")
    return done.stdout.strip().lstrip("v")


def vitest_status(args: Sequence[str]) -> int:
    """`vitest run` with the Makefile's config and the given arguments, its output passed through; its exit status."""
    try:
        return subprocess.run(
            ["pnpm", "exec", "vitest", "run", "--config", VITEST_CONFIG, *args], env=without_mutation_run()
        ).returncode
    except OSError as error:
        raise AdapterError(f"pnpm cannot run: {error}") from error


def git_status() -> str:
    done = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True)
    if done.returncode != 0:
        raise AdapterError(f"git status failed ({done.returncode}): {done.stderr.strip()}")
    return done.stdout


def ensure_coverage(vitest: str) -> None:
    """Makes @vitest/coverage-v8 at exactly `vitest`'s version loadable, leaving every tracked file as at HEAD."""
    installed = package_version(COVERAGE_PACKAGE)
    if installed == vitest:
        return
    if installed is not None:
        raise AdapterError(f"the project has {COVERAGE_PACKAGE} {installed}, but Vitest {vitest}; they must match")
    saved: Dict[str, Optional[bytes]] = {name: (Path(name).read_bytes() if Path(name).is_file() else None) for name in PNPM_WRITES}
    try:
        done = subprocess.run(
            ["pnpm", "add", "--save-dev", "--save-exact", f"{COVERAGE_PACKAGE}@{vitest}"], capture_output=True, text=True
        )
    except OSError as error:
        raise AdapterError(f"pnpm cannot run: {error}") from error
    finally:
        for name, content in saved.items():
            if content is None:
                if Path(name).exists():
                    Path(name).unlink()
            else:
                Path(name).write_bytes(content)
    if done.returncode != 0:
        raise AdapterError(f"pnpm add {COVERAGE_PACKAGE}@{vitest} failed ({done.returncode}): {done.stderr.strip()[-2000:]}")
    left = git_status().strip()
    if left:
        raise AdapterError(f"adding {COVERAGE_PACKAGE} changed files land cannot restore:\n{left}")
    if package_version("vitest") != vitest or package_version(COVERAGE_PACKAGE) != vitest:
        raise AdapterError(f"after adding {COVERAGE_PACKAGE}, Vitest and it are not both at {vitest}")


def collected_ids() -> List[str]:
    """Every kit test ID, exactly as `make test-ids` prints them."""
    try:
        done = subprocess.run(
            ["make", "--no-print-directory", "-s", "test-ids"], capture_output=True, text=True, env=without_mutation_run()
        )
    except OSError as error:
        raise AdapterError(f"make cannot run: {error}") from error
    if done.returncode != 0:
        raise AdapterError(f"make test-ids failed ({done.returncode}): {done.stderr.strip()[-2000:]}")
    ids = [line for line in done.stdout.splitlines() if line.strip()]
    if not ids or not all("::" in unit for unit in ids):
        raise AdapterError("make test-ids printed no test IDs, or a line that is not one")
    return ids


def repository_file(raw: str, root: Path) -> Optional[str]:
    """A path as a repository-relative one, or None outside the repository or in a directory land ignores."""
    try:
        relative = Path(raw).resolve().relative_to(root)
    except (OSError, ValueError, RuntimeError):
        return None
    if not relative.parts or relative.parts[0] in EXCLUDED_DIRS:
        return None
    return relative.as_posix()


def executed_files(coverage_json: Path, root: Path) -> Set[str]:
    """The repository files with any executed statement or function in a V8 coverage report (istanbul JSON)."""
    report = json.loads(coverage_json.read_text())
    if not isinstance(report, dict):
        raise AdapterError(f"{coverage_json} is not a coverage report")
    files: Set[str] = set()
    for raw, entry in report.items():
        if not isinstance(entry, dict):
            raise AdapterError(f"{coverage_json} has an entry for {raw} that is not an object")
        counts: List[object] = []
        for key in ("s", "f"):
            measured = entry.get(key)
            if not isinstance(measured, dict):
                raise AdapterError(f"{coverage_json} has no {key} counts for {raw}")
            counts += list(measured.values())
        if any(isinstance(count, int) and count > 0 for count in counts):
            path = repository_file(str(raw), root)
            if path is not None:
                files.add(path)
    return files


def ran_files(report_json: Path, root: Path) -> Set[str]:
    """The repository-relative test files a Vitest JSON report holds."""
    report = json.loads(report_json.read_text())
    results = report.get("testResults") if isinstance(report, dict) else None
    if not isinstance(results, list):
        raise AdapterError(f"{report_json} is not a Vitest JSON report")
    names = [result.get("name") for result in results if isinstance(result, dict)]
    return {repository_file(str(name), root) or str(name) for name in names}


def file_coverage(test_file: str, all_files: Sequence[str], work: Path, root: Path) -> Tuple[int, Set[str]]:
    """Runs one test file alone with V8 coverage; returns Vitest's status and the files the run executed.

    Vitest selects test files by a case-insensitive substring of their path, so every other test file the filter
    would match is excluded by name; the report must then hold exactly this file.
    """
    report = work / "report.json"
    coverage_dir = work / "coverage"
    excludes: List[str] = []
    for other in all_files:
        if other != test_file and test_file.lower() in other.lower():
            excludes += ["--exclude", GLOB_SYNTAX.sub(r"\\\1", other)]
    status = vitest_status(
        [
            "--reporter=default", "--reporter=json", f"--outputFile.json={report}",
            "--coverage.enabled=true", "--coverage.provider=v8", "--coverage.reporter=json",
            f"--coverage.reportsDirectory={coverage_dir}", "--coverage.clean=true", "--coverage.reportOnFailure=true",
            *excludes, test_file,
        ]
    )
    if not report.is_file() or not (coverage_dir / "coverage-final.json").is_file():
        raise AdapterError(f"Vitest ended with status {status} on {test_file} without its report or coverage")
    ran = ran_files(report, root)
    if ran != {test_file}:
        raise AdapterError(f"running {test_file} alone ran {sorted(ran)}")
    executed = executed_files(coverage_dir / "coverage-final.json", root)
    report.unlink()
    return status, executed


def build_units() -> UnitsRun:
    """Each test file alone under Vitest with V8 coverage; every test ID of a file maps to that run's files."""
    vitest = package_version("vitest")
    if vitest is None:
        raise AdapterError("vitest is not installed in node_modules: install the project's dependencies first")
    ensure_coverage(vitest)
    ids = collected_ids()
    by_file: Dict[str, List[str]] = {}
    for unit in ids:
        by_file.setdefault(unit.split("::", 1)[0], []).append(unit)
    root = Path.cwd().resolve()
    work_root = Path(".agent/reports/land")
    work_root.mkdir(parents=True, exist_ok=True)
    units: Dict[str, List[str]] = {}
    worst = 0
    with tempfile.TemporaryDirectory(dir=str(work_root)) as work:
        for test_file in sorted(by_file):
            status, executed = file_coverage(test_file, sorted(by_file), Path(work), root)
            worst = worst or status
            files = sorted(executed | {test_file})
            for unit in by_file[test_file]:
                units[unit] = files
    tools = {"node": node_version(), "vitest": vitest, "coverage-v8": vitest}
    return UnitsRun(status=worst, units=units, tools=tools)


def run_selection(units: Sequence[str], test_files: Sequence[str], results: Path) -> int:
    """Runs the test files holding the selected units, and the given test files, as `make test` runs the suite
    (vitest_results in the Makefile: same config and reporters), and converts the report with results-vitest.
    Test files the head no longer has are not run; when none is left, the results are empty."""
    files = sorted(path for path in {unit.split("::", 1)[0] for unit in units} | set(test_files) if Path(path).is_file())
    results.parent.mkdir(parents=True, exist_ok=True)
    report = results.parent / "test.vitest.json"
    if report.exists():
        report.unlink()
    if not files:
        results.write_text("")
        return 0
    status = vitest_status(["--reporter=default", "--reporter=json", f"--outputFile.json={report}", *files])
    converted = subprocess.run([".agent/bin/results-vitest", str(report)], capture_output=True, text=True)
    if converted.returncode != 0:
        raise AdapterError(f"results-vitest failed: {converted.stderr.strip()}")
    results.write_text(converted.stdout)
    return status


ADAPTER = Adapter(
    name="node",
    manifest="package.json",
    source_suffixes=(".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"),
    reads_recorded=False,
    source_problems=node_source_problems,
    test_problems=node_test_problems,
    build_units=build_units,
    run_selection=run_selection,
)
