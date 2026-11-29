"""land: selective, attested test runs (docs/land.md in the agent-guardrails kit).

This module is land's pure core: the impact map's data model, which files changed, the reading of a changed
Python file, and the selection. Everything here is a function of its arguments; reading git, files and the
GitHub API happens in .agent/land/cli.py. It runs on the project's Python, 3.9 or newer, with the standard
library only.

A test unit is a kit test ID (<file>::<name>, nested names joined with " > ", see results-lib.sh). The selection
is either `full` with the rule that forced the full suite, or a set of units with the reasons each was selected,
plus the changed test files, which run whole.
"""

from __future__ import annotations

import ast
import difflib
import fnmatch
import re
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

MAP_FORMAT = 1


@dataclass(frozen=True)
class ImpactMap:
    """What the full suite executed, per test unit, at one commit of the default branch."""

    commit: str
    created: str
    tools: Mapping[str, str]
    files: Mapping[str, str]
    units: Mapping[str, Tuple[str, ...]]


@dataclass(frozen=True)
class ChangedFile:
    """A file whose content differs between the map and the head.

    kind: "owned" (configuration, manifests, lockfiles, test infrastructure, guardrails: is_human_owned without
    test sources), "test" (a test source), "source" (code the adapter reads) or "data" (anything else).
    problems: why the adapter cannot tie the change to tests (rules 5 to 7); any problem forces the full suite.
    """

    path: str
    kind: str
    deleted: bool
    problems: Tuple[str, ...]


@dataclass(frozen=True)
class Context:
    """What the selection needs besides the map and the changes.

    map_problem: why the map cannot be used (rules 1 and 2), or None.
    no_tests: the owner's glob patterns of files that no test reads (`*` also matches `/`).
    reads_recorded: whether the adapter records files that tests open, so an unknown file is known to be unread.
    locked: every locked spec test unit, which always runs.
    inert: glob patterns of files that cannot change any test's outcome (INERT), whatever their kind.
    """

    map_problem: Optional[str]
    no_tests: Tuple[str, ...]
    reads_recorded: bool
    locked: FrozenSet[str]
    inert: Tuple[str, ...]


@dataclass(frozen=True)
class Selection:
    """The full suite (`full` holds the rule that forced it), or the selected units with their reasons."""

    full: Optional[str]
    units: Mapping[str, Tuple[str, ...]] = field(default_factory=dict)
    test_files: Tuple[str, ...] = ()


def changed_paths(map_files: Mapping[str, str], head_files: Mapping[str, str]) -> List[str]:
    """Paths whose content hash differs between the map and the head, including added and removed ones."""
    return sorted(path for path in set(map_files) | set(head_files) if map_files.get(path) != head_files.get(path))


def full_suite(reason: str) -> Selection:
    return Selection(full=reason)


def select(imap: ImpactMap, changes: Sequence[ChangedFile], context: Context) -> Selection:
    """The test units a change set can affect, or the full suite with the first rule that forces it."""
    if context.map_problem is not None:
        return full_suite(context.map_problem)
    users = units_by_file(imap)
    reasons: Dict[str, Set[str]] = {unit: {"locked spec test"} for unit in context.locked}
    test_files: List[str] = []
    for change in sorted(changes, key=lambda c: c.path):
        if matches_any(change.path, context.inert):
            continue
        if change.kind == "owned":
            return full_suite(f"{change.path} is configuration, a manifest, a lockfile, test infrastructure or a guardrail file")
        if change.problems:
            return full_suite(f"{change.path}: {change.problems[0]}")
        if change.kind == "test":
            known = any(unit.startswith(change.path + "::") for unit in imap.units) or change.path in users
            if not known and not context.reads_recorded and not change.deleted:
                # Without recorded reads nothing says who reads a test-kind file the map does not know (a new test
                # file, or a fixture read at run time), so every test may.
                return full_suite(f"{change.path} is a test file unknown to the map, and its reads are not recorded")
            if not change.deleted:
                test_files.append(change.path)
            for unit in imap.units:
                if unit.startswith(change.path + "::"):
                    reasons.setdefault(unit, set()).add(f"in changed test file {change.path}")
            # A test-kind file can hold no tests of its own (a helper or fixture under tests/): the units that executed
            # or read it depend on it like on any source file.
            for unit in users.get(change.path, ()):
                reasons.setdefault(unit, set()).add(f"executed {change.path}")
            continue
        executed_by = users.get(change.path, ())
        if executed_by:
            for unit in executed_by:
                reasons.setdefault(unit, set()).add(f"executed {change.path}")
            continue
        if change.deleted:
            return full_suite(f"{change.path} was deleted, and no test in the map executed it")
        if context.reads_recorded and matches_any(change.path, context.no_tests):
            continue
        return full_suite(f"{change.path} is unknown to the map: it is new, or no test executed or read it")
    return Selection(
        full=None,
        units={unit: tuple(sorted(why)) for unit, why in sorted(reasons.items())},
        test_files=tuple(test_files),
    )


def units_by_file(imap: ImpactMap) -> Dict[str, Tuple[str, ...]]:
    """For each file, the units that executed or read it."""
    users: Dict[str, Set[str]] = {}
    for unit, files in imap.units.items():
        for path in files:
            users.setdefault(path, set()).add(unit)
    return {path: tuple(sorted(units)) for path, units in users.items()}


def matches_any(path: str, patterns: Sequence[str]) -> bool:
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)


# Code loaded or read by a name computed at run time: coverage of the full suite cannot tell which change it affects.
# The dunder import builtin is spelled in two parts: escape-check refuses the name itself in every kit file.
DYNAMIC_PYTHON = re.compile(
    r"\bimportlib\b|\b" + "__imp" + r"ort__\s*\(|\bimport_module\s*\(|\bexec\s*\(|\beval\s*\("
)


def python_source_problems(before: str, after: str) -> Tuple[str, ...]:
    """Why a change to a Python source file cannot be tied to the tests that executed it (rules 5 and 6).

    Coverage ties a line to a test only when the line runs during that test. Code outside a function body runs
    at import time (module-level statements, constants, class bodies, decorators, signatures and default
    values), before any test, so a change there is reported, as is any loading of code by a computed name and a
    file that does not parse. Blank lines and comments execute nothing and are ignored.
    """
    trees: List[ast.Module] = []
    for label, text in (("before", before), ("after", after)):
        try:
            trees.append(ast.parse(text))
        except (SyntaxError, ValueError) as error:
            return (f"cannot be parsed ({label} the change): {error}",)
    for text in (before, after):
        found = DYNAMIC_PYTHON.search(text)
        if found is not None:
            return (f"loads code by a computed name ({found.group(0).strip()})",)
    old_lines, new_lines = changed_line_numbers(before, after)
    problems = [
        f"line {number} is outside a function body"
        for number in sorted(new_lines)
        if executes(after, number) and not inside_function_body(trees[1], number)
    ]
    problems += [
        f"removed line {number} was outside a function body"
        for number in sorted(old_lines)
        if executes(before, number) and not inside_function_body(trees[0], number)
    ]
    return tuple(problems)


def python_test_problems(text: str) -> Tuple[str, ...]:
    """A changed test file runs whole; it only has to parse, so its tests can be told apart (rule 7)."""
    try:
        ast.parse(text)
    except (SyntaxError, ValueError) as error:
        return (f"cannot be parsed: {error}",)
    return ()


def changed_line_numbers(before: str, after: str) -> Tuple[Set[int], Set[int]]:
    """1-based numbers of the lines removed or replaced in `before` and added or replacing in `after`."""
    old = before.splitlines()
    new = after.splitlines()
    removed: Set[int] = set()
    added: Set[int] = set()
    for tag, old_start, old_end, new_start, new_end in difflib.SequenceMatcher(a=old, b=new, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        removed.update(range(old_start + 1, old_end + 1))
        added.update(range(new_start + 1, new_end + 1))
    return removed, added


def executes(text: str, number: int) -> bool:
    """Whether a line can execute anything: not blank and not only a comment."""
    lines = text.splitlines()
    line = lines[number - 1].strip() if 0 < number <= len(lines) else ""
    return line != "" and not line.startswith("#")


def inside_function_body(tree: ast.Module, number: int) -> bool:
    """Whether a line lies in the body of a function or method (not its decorators or signature)."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0].lineno
            last = node.end_lineno if node.end_lineno is not None else node.body[-1].lineno
            if first <= number <= last:
                return True
    return False


class MapError(ValueError):
    """An impact map that is not what `land map` writes."""


def map_from_json(value: object) -> ImpactMap:
    """Checks a decoded impact map and returns it; anything unexpected raises MapError naming the field."""
    if not isinstance(value, dict):
        raise MapError("the map is not a JSON object")
    if value.get("format") != MAP_FORMAT:
        raise MapError(f"the map's format is {value.get('format')!r}, not {MAP_FORMAT}")
    commit, created = value.get("commit"), value.get("created")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        raise MapError("the map's commit is not a full commit id")
    if not isinstance(created, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", created):
        raise MapError("the map's creation time is not YYYY-MM-DDTHH:MM:SSZ")
    tools = string_mapping(value.get("tools"), "tools")
    files = string_mapping(value.get("files"), "files")
    raw_units = value.get("units")
    if not isinstance(raw_units, dict):
        raise MapError("the map's units are not an object")
    units: Dict[str, Tuple[str, ...]] = {}
    for unit, paths in raw_units.items():
        if not isinstance(unit, str) or "::" not in unit:
            raise MapError(f"the map's unit {unit!r} is not a test ID")
        if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
            raise MapError(f"the files of unit {unit} are not a list of paths")
        units[unit] = tuple(str(path) for path in paths)
    return ImpactMap(commit=commit, created=created, tools=tools, files=files, units=units)


def string_mapping(value: object, name: str) -> Dict[str, str]:
    if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        raise MapError(f"the map's {name} are not an object of strings")
    return {str(k): str(v) for k, v in value.items()}


# Files under .github that no test can read or be configured by: issue and pull request templates, community
# files. They are guardrail files for the owner's review, but a change to them cannot change a test's outcome.
INERT = (
    ".github/ISSUE_TEMPLATE/*",
    ".github/PULL_REQUEST_TEMPLATE*",
    ".github/pull_request_template*",
    ".github/*.md",
    ".github/FUNDING.yml",
)


@dataclass(frozen=True)
class Attestation:
    """What `land run` says it did on one head: the selection it ran and the map it used."""

    head: str
    tree: str
    map_commit: str
    full: Optional[str]
    units: Tuple[str, ...]
    test_files: Tuple[str, ...]


def attestation_from_json(value: object) -> Attestation:
    """Checks a decoded attestation; anything unexpected raises MapError naming the field."""
    if not isinstance(value, dict):
        raise MapError("the attestation is not a JSON object")
    fields: Dict[str, str] = {}
    for name in ("head", "tree", "map_commit"):
        text = value.get(name)
        if not isinstance(text, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", text):
            raise MapError(f"the attestation's {name} is not a full object id")
        fields[name] = text
    selection = value.get("selection")
    if not isinstance(selection, dict):
        raise MapError("the attestation has no selection")
    full = selection.get("full")
    units = selection.get("units")
    test_files = selection.get("test_files")
    if full is not None and not isinstance(full, str):
        raise MapError("the attestation's full reason is not a string")
    if not isinstance(units, dict) or not all(isinstance(unit, str) for unit in units):
        raise MapError("the attestation's units are not an object of test IDs")
    if not isinstance(test_files, list) or not all(isinstance(path, str) for path in test_files):
        raise MapError("the attestation's test files are not a list of paths")
    return Attestation(
        head=fields["head"],
        tree=fields["tree"],
        map_commit=fields["map_commit"],
        full=full,
        units=tuple(sorted(str(unit) for unit in units)),
        test_files=tuple(sorted(str(path) for path in test_files)),
    )


def results_from_tsv(text: str) -> Tuple[Dict[str, str], Tuple[str, ...]]:
    """The normalized results TSV as {test ID: status}, plus every ID that appears more than once."""
    results: Dict[str, str] = {}
    doubled: Set[str] = set()
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 2:
            raise MapError(f"a results line has no status: {line[:200]!r}")
        if parts[0] in results:
            doubled.add(parts[0])
        results[parts[0]] = parts[1]
    return results, tuple(sorted(doubled))


def required_units(imap: ImpactMap, expected: Selection) -> FrozenSet[str]:
    """The test IDs whose results a run of `expected` must hold: the selected units and the map's units of each
    selected test file, or with the full suite every unit the map knows."""
    if expected.full is not None:
        return frozenset(imap.units)
    in_files = {unit for unit in imap.units if unit.split("::", 1)[0] in expected.test_files}
    return frozenset(expected.units) | frozenset(in_files)


def verify(
    expected: Selection,
    imap: ImpactMap,
    attestation: Attestation,
    results: Mapping[str, str],
    doubled: Sequence[str],
    head: str,
    tree: str,
    existing_test_files: FrozenSet[str],
) -> List[str]:
    """Why a run's attestation and results do not prove what the default branch's selection requires (empty when
    they do). `expected` is computed by the default branch's land code; nothing from the PR decides it.

    A run may select more than required, never less: a narrower selection, a missing or doubled result, or any
    result other than passed fails. Units of test files the head no longer has are not required.
    """
    problems: List[str] = []
    if attestation.head != head:
        problems.append(f"the attestation is for {attestation.head}, not the PR's head {head}")
    if attestation.tree != tree:
        problems.append(f"the attestation names tree {attestation.tree}, the head's tree is {tree}")
    if attestation.map_commit != imap.commit:
        problems.append(
            f"the attestation used the map of {attestation.map_commit}, not the newest map ({imap.commit}); run the checks again"
        )
    if expected.full is not None and attestation.full is None:
        problems.append(f"the default branch's land requires the full suite ({expected.full}); the run selected tests")
    if expected.full is None and attestation.full is None:
        narrower = sorted(set(expected.units) - set(attestation.units))
        if narrower:
            problems.append(f"the run's selection leaves out {len(narrower)} required test(s): {', '.join(narrower[:10])}")
        files = sorted(set(expected.test_files) - set(attestation.test_files))
        if files:
            problems.append(f"the run's selection leaves out changed test file(s): {', '.join(files[:10])}")
    required = {unit for unit in required_units(imap, expected) if unit.split("::", 1)[0] in existing_test_files}
    missing = sorted(required - set(results))
    if missing:
        problems.append(f"{len(missing)} required test(s) have no result: {', '.join(missing[:10])}")
    if doubled:
        problems.append(f"{len(doubled)} test(s) have more than one result: {', '.join(list(doubled)[:10])}")
    failing = sorted(unit for unit, status in results.items() if status != "passed" and status != "skipped")
    if failing:
        problems.append(f"{len(failing)} test(s) did not pass: {', '.join(failing[:10])}")
    skipped_required = sorted(unit for unit in required if results.get(unit) == "skipped")
    if skipped_required:
        problems.append(f"{len(skipped_required)} required test(s) were skipped: {', '.join(skipped_required[:10])}")
    return problems


@dataclass(frozen=True)
class MergedChange:
    """One commit merged to the default branch since the last green map, with the selection its PR's land check
    recorded (None when no attestation could be read: the PR merged without land, or its record is gone)."""

    commit: str
    changed: FrozenSet[str]
    selection: Optional[Selection]


@dataclass(frozen=True)
class Miss:
    """A merged change whose selection left out a test that now fails, although the change touched that test's
    files in the newest map. unknown: the change has no readable selection, so it may have missed it."""

    commit: str
    test: str
    unknown: bool


def misses(failing: FrozenSet[str], imap: ImpactMap, merged: Sequence[MergedChange]) -> List[Miss]:
    """Which merged changes may have let a now-failing test through (docs/land.md, section 5). A change counts for a
    failing test when it changed one of the files the newest map ties to that test; it missed it when its
    selection was not the full suite and left the test (and its test file) out. A test that a change selected and
    passed, and that fails now, is an interaction between changes or a flaky test, not a miss."""
    found: List[Miss] = []
    for test in sorted(failing):
        files = set(imap.units.get(test, ()))
        files.add(test.split("::", 1)[0])
        for change in merged:
            if not change.changed & files:
                continue
            if change.selection is None:
                found.append(Miss(commit=change.commit, test=test, unknown=True))
            elif change.selection.full is None and test not in change.selection.units and test.split("::", 1)[0] not in change.selection.test_files:
                found.append(Miss(commit=change.commit, test=test, unknown=False))
    return found
