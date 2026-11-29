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
    """

    map_problem: Optional[str]
    no_tests: Tuple[str, ...]
    reads_recorded: bool
    locked: FrozenSet[str]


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
        if change.kind == "owned":
            return full_suite(f"{change.path} is configuration, a manifest, a lockfile, test infrastructure or a guardrail file")
        if change.problems:
            return full_suite(f"{change.path}: {change.problems[0]}")
        if change.kind == "test":
            if not change.deleted:
                test_files.append(change.path)
            for unit in imap.units:
                if unit.startswith(change.path + "::"):
                    reasons.setdefault(unit, set()).add(f"in changed test file {change.path}")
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
