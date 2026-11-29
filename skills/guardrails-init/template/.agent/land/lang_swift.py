"""land's Swift adapter (see adapter.py): SwiftPM's `swift test` with llvm-cov coverage, and swift_source.py's
reading of Swift files.

The unit of selection is the test target. Swift Testing runs a target's tests in one process, in parallel, so its
coverage cannot be split per test: the map runs each test target alone (`--filter '^<Module>\\.'`) with coverage,
and maps every test ID of that target to the repository files the run executed, plus the test's own file. A
selection runs the whole test targets that hold its tests, so a run holds more results than the selection names.

Test targets come from `swift package describe`. Test IDs are the kit's own (`make test-ids`, results-swift):
`Tests/<Module>/<Suite>.swift::...`, so each ID's file lies in its target's directory. The map refuses a run whose
IDs do not match `make test-ids` exactly, so no test can be missing from it.

Coverage: `swift test --enable-code-coverage` writes one raw profile per test process next to the path that
`swift test --show-codecov-path` prints. The adapter merges them with llvm-profdata and exports them with llvm-cov
over every test binary itself, because SwiftPM's own export reads only one binary when each test target is a bundle
of its own. On macOS both tools run through xcrun.

The package must be at the repository root (`SWIFT_PKG := .` in the Makefile, Package.swift there).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, FrozenSet, List, Sequence, Set, Tuple

import land
import swift_source
from adapter import Adapter, AdapterError, UnitsRun

WORK = Path(".agent/reports/land/swift")
EVENT_STREAM = ("--experimental-event-stream-version", "0", "--experimental-event-stream-output")
FAILING = frozenset({"failed", "error"})


@dataclass(frozen=True)
class TestTarget:
    """A SwiftPM test target: its name, its module name (c99name, the first part of its tests' identifiers) and its
    directory relative to the package root."""

    name: str
    module: str
    path: str


def test_targets_from(description: object) -> Tuple[TestTarget, ...]:
    """The test targets of `swift package describe --type json` output, sorted by name."""
    if not isinstance(description, dict) or not isinstance(description.get("targets"), list):
        raise AdapterError("swift package describe did not answer an object with a list of targets")
    found: List[TestTarget] = []
    for target in description["targets"]:
        if not isinstance(target, dict) or target.get("type") != "test":
            continue
        name, module, path = target.get("name"), target.get("c99name"), target.get("path")
        if not isinstance(name, str) or not isinstance(module, str) or not isinstance(path, str):
            raise AdapterError(f"swift package describe lists a test target without name, c99name or path: {target}")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", module) or path.startswith("/") or ".." in path.split("/"):
            raise AdapterError(f"test target {name} has a module name or path land cannot use: {module}, {path}")
        found.append(TestTarget(name=name, module=module, path=path.rstrip("/")))
    return tuple(sorted(found, key=lambda target: target.name))


def target_of(path: str, targets: Sequence[TestTarget]) -> Tuple[TestTarget, ...]:
    """The test target whose directory holds a repository path (none, or one)."""
    return tuple(target for target in targets if path.startswith(target.path + "/"))


def targets_for(paths: Sequence[str], targets: Sequence[TestTarget]) -> Tuple[Tuple[TestTarget, ...], Tuple[str, ...]]:
    """The test targets that hold the given paths, and the paths that lie in no test target."""
    chosen: Set[TestTarget] = set()
    outside: List[str] = []
    for path in paths:
        holders = target_of(path, targets)
        if holders:
            chosen.update(holders)
        else:
            outside.append(path)
    return tuple(sorted(chosen, key=lambda target: target.name)), tuple(sorted(set(outside)))


def filter_for(targets: Sequence[TestTarget]) -> str:
    """The `swift test --filter` regex that matches exactly the tests of the given targets."""
    return "^(" + "|".join(sorted(re.escape(target.module) for target in targets)) + r")\."


def unit_file(unit: str) -> str:
    return unit.split("::", 1)[0]


def covered_paths(export: object) -> Tuple[str, ...]:
    """The file names in an `llvm-cov export -summary-only` document with at least one executed line or function."""
    if not isinstance(export, dict) or not isinstance(export.get("data"), list):
        raise AdapterError("llvm-cov export did not answer an object with a data list")
    names: Set[str] = set()
    for data in export["data"]:
        files = data.get("files") if isinstance(data, dict) else None
        if not isinstance(files, list):
            raise AdapterError("an llvm-cov export data entry has no list of files")
        for entry in files:
            summary = entry.get("summary") if isinstance(entry, dict) else None
            name = entry.get("filename") if isinstance(entry, dict) else None
            if not isinstance(name, str) or not isinstance(summary, dict):
                raise AdapterError(f"an llvm-cov export file entry has no filename or summary: {str(entry)[:200]}")
            if executed(summary, "lines") or executed(summary, "functions"):
                names.add(name)
    return tuple(sorted(names))


def executed(summary: Dict[str, object], measure: str) -> bool:
    counts = summary.get(measure)
    if not isinstance(counts, dict) or not isinstance(counts.get("covered"), int):
        raise AdapterError(f"an llvm-cov export summary has no {measure} count")
    covered = counts["covered"]
    return isinstance(covered, int) and covered > 0


def run_text(command: Sequence[str]) -> str:
    """A command's standard output; AdapterError with its status and error output when it fails."""
    done = subprocess.run(list(command), capture_output=True, text=True)
    if done.returncode != 0:
        raise AdapterError(f"{' '.join(command)} failed ({done.returncode}): {done.stderr.strip()[-2000:]}")
    return done.stdout


def check_package_root() -> None:
    """land runs `swift test` in the package at the repository root, as the Makefile must."""
    makefile = Path("Makefile")
    text = makefile.read_text() if makefile.is_file() else ""
    found = re.search(r"^SWIFT_PKG\s*:?=\s*(\S*)\s*$", text, re.MULTILINE)
    if found is None or found.group(1) != ".":
        raise AdapterError("land runs Swift tests only for the package at the repository root: the Makefile must set SWIFT_PKG := .")


def test_targets() -> Tuple[TestTarget, ...]:
    output = run_text(["swift", "package", "--package-path", ".", "describe", "--type", "json"])
    try:
        description: object = json.loads(output)
    except ValueError as error:
        raise AdapterError(f"swift package describe did not print JSON: {error}: {output[:500]}") from error
    targets = test_targets_from(description)
    if not targets:
        raise AdapterError("Package.swift declares no test target")
    return targets


def swift_test_command(events: Path, options: Sequence[str]) -> List[str]:
    """`swift test` as the Makefile's test target runs it (Swift Testing only, the event stream), plus options."""
    return ["swift", "test", "--package-path", ".", "--disable-xctest", *EVENT_STREAM, str(events.resolve()), *options]


def run_and_convert(command: Sequence[str], events: Path, results: Path) -> int:
    """Runs swift test and writes its normalized results with results-swift; returns swift test's exit status."""
    events.parent.mkdir(parents=True, exist_ok=True)
    results.parent.mkdir(parents=True, exist_ok=True)
    for stale in (events, results):
        if stale.exists():
            stale.unlink()
    status = subprocess.run(list(command)).returncode
    converted = subprocess.run([".agent/bin/results-swift", str(events), "."], capture_output=True, text=True)
    if converted.returncode != 0:
        raise AdapterError(f"results-swift failed after swift test ended with status {status}: {converted.stderr.strip()}")
    results.write_text(converted.stdout)
    return status


def llvm_tool(name: str) -> List[str]:
    """An LLVM tool of the active Swift toolchain: through xcrun on macOS, from PATH elsewhere."""
    if shutil.which("xcrun") is not None:
        return ["xcrun", name]
    if shutil.which(name) is not None:
        return [name]
    raise AdapterError(f"{name} is not on PATH and there is no xcrun to find it")


def test_binaries(bin_dir: Path) -> List[Path]:
    """The test executables SwiftPM built: <name>.xctest bundles on macOS (the executable inside), plain files
    elsewhere."""
    binaries: List[Path] = []
    for bundle in sorted(bin_dir.glob("*.xctest")):
        executable = bundle / "Contents" / "MacOS" / bundle.stem if bundle.is_dir() else bundle
        if not executable.is_file():
            raise AdapterError(f"the test bundle {bundle} has no executable at {executable}")
        binaries.append(executable)
    if not binaries:
        raise AdapterError(f"swift test built no test bundle in {bin_dir}")
    return binaries


def executed_files(codecov_dir: Path, root: Path, tracked: FrozenSet[str]) -> FrozenSet[str]:
    """The tracked repository files the last swift test run executed, from its raw coverage profiles."""
    raw = sorted(codecov_dir.glob("*.profraw"))
    if not raw:
        raise AdapterError(f"swift test --enable-code-coverage wrote no raw profile in {codecov_dir}")
    profile = (WORK / "coverage.profdata").resolve()
    run_text([*llvm_tool("llvm-profdata"), "merge", "-sparse", "-o", str(profile), *[str(path) for path in raw]])
    binaries = test_binaries(codecov_dir.parent)
    objects: List[str] = []
    for binary in binaries[1:]:
        objects += ["-object", str(binary)]
    output = run_text([*llvm_tool("llvm-cov"), "export", "-summary-only", "-instr-profile", str(profile), str(binaries[0]), *objects])
    try:
        export: object = json.loads(output)
    except ValueError as error:
        raise AdapterError(f"llvm-cov export did not print JSON: {error}") from error
    files: Set[str] = set()
    for name in covered_paths(export):
        resolved = Path(name).resolve()
        if resolved == root or root not in resolved.parents:
            continue
        relative = resolved.relative_to(root).as_posix()
        if relative in tracked:
            files.add(relative)
    return frozenset(files)


def tool_version(command: Sequence[str]) -> str:
    done = subprocess.run(list(command), capture_output=True, text=True)
    if done.returncode != 0:
        raise AdapterError(f"{' '.join(command)} failed ({done.returncode}): {done.stderr.strip()}")
    return " ".join((done.stdout + done.stderr).split())


def build_units() -> UnitsRun:
    """Each test target alone with coverage; every test ID of a target maps to the files that target's run executed."""
    check_package_root()
    targets = test_targets()
    expected = {line.strip() for line in run_text(["make", "--no-print-directory", "-s", "test-ids"]).splitlines() if line.strip()}
    codecov_lines = run_text(["swift", "test", "--package-path", ".", "--show-codecov-path"]).strip().splitlines()
    if not codecov_lines:
        raise AdapterError("swift test --show-codecov-path printed nothing")
    codecov_dir = Path(codecov_lines[-1]).parent
    tracked = frozenset(path for path in run_text(["git", "ls-files", "-z"]).split("\0") if path)
    root = Path.cwd().resolve()
    units: Dict[str, List[str]] = {}
    status = 0
    for target in targets:
        if codecov_dir.is_dir():
            for stale in codecov_dir.glob("*.profraw"):
                stale.unlink()
        print(f"land map: test target {target.name} with coverage", file=sys.stderr)
        events = WORK / f"{target.module}.events.jsonl"
        results = WORK / f"{target.module}.tsv"
        command = swift_test_command(events, ["--enable-code-coverage", "--filter", filter_for([target])])
        run_status = run_and_convert(command, events, results)
        outcomes, doubled = land.results_from_tsv(results.read_text())
        if doubled:
            raise AdapterError(f"test target {target.name} reported these tests more than once: {', '.join(doubled[:10])}")
        if run_status != 0 or any(outcome in FAILING for outcome in outcomes.values()):
            status = run_status if run_status != 0 else 1
        if not outcomes:
            continue
        files = executed_files(codecov_dir, root, tracked)
        for unit in outcomes:
            if target_of(unit_file(unit), targets) != (target,):
                raise AdapterError(f"test {unit} ran in test target {target.name} but its file is not in {target.path}/")
            units[unit] = sorted(files | {unit_file(unit)})
    missing = sorted(expected - set(units))
    extra = sorted(set(units) - expected)
    if missing or extra:
        raise AdapterError(
            f"the per-target runs do not match make test-ids: missing {', '.join(missing[:10]) or 'none'}; "
            f"not listed {', '.join(extra[:10]) or 'none'}"
        )
    tools = {"swift": tool_version(["swift", "--version"]), "llvm-cov": tool_version([*llvm_tool("llvm-cov"), "--version"])}
    return UnitsRun(status=status, units=units, tools=tools)


def run_selection(units: Sequence[str], test_files: Sequence[str], results: Path) -> int:
    """Runs the whole test targets that hold the selected tests and the changed test files, as `make test` runs the
    suite. A changed test file in no test target leaves land unable to tell which tests it affects: then every test
    target runs."""
    check_package_root()
    targets = test_targets()
    chosen, outside = targets_for([*(unit_file(unit) for unit in units), *test_files], targets)
    options: List[str] = []
    if outside:
        print(f"land: {', '.join(outside)} lie in no test target; every test target runs", file=sys.stderr)
    elif len(chosen) < len(targets):
        options = ["--filter", filter_for(chosen)]
    return run_and_convert(swift_test_command(results.parent / "test.events.jsonl", options), results.parent / "test.events.jsonl", results)


ADAPTER = Adapter(
    name="swift",
    manifest="Package.swift",
    source_suffixes=(".swift",),
    reads_recorded=False,
    source_problems=swift_source.source_problems,
    test_problems=swift_source.test_problems,
    build_units=build_units,
    run_selection=run_selection,
)
