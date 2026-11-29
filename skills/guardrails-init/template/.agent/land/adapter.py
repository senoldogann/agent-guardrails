"""The interface every land language adapter implements (lang_python.py, lang_node.py, lang_rust.py, lang_swift.py).

An adapter is the only part of land that knows a language: how its sources are read for rules 5 to 7 of
docs/land.md, how the full suite is run with per-unit coverage for the map, and how a selection is run so the
kit's results-<runner> script writes the normalized results (.agent/reports/results/test.tsv) that `make test`
writes. Everything else (the map, the selection, the verification) is language-independent, in land.py and cli.py.

A unit is a kit test ID (<file>::<name>, see results-lib.sh). An adapter whose runner cannot run single tests maps
every test ID of a test file, or of a test target, to the same files and runs whole files or targets; selection then
stays safe and is only coarser.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Sequence, Tuple


class AdapterError(Exception):
    """A step an adapter cannot complete; the message says which and why."""


@dataclass(frozen=True)
class UnitsRun:
    """What one full-suite run with coverage found: the runner's exit status, each unit's repository files
    (executed or read), and the versions of the tools that measured them."""

    status: int
    units: Dict[str, List[str]]
    tools: Dict[str, str]


@dataclass(frozen=True)
class Adapter:
    """One language.

    name: the language's checks name (checks-<name>, land-<name>): python, node, rust or swift.
    manifest: the file at the repository root that marks a project of this language.
    source_suffixes: suffixes of the source files source_problems reads; other changed files are data.
    reads_recorded: whether the map records the files a test reads at run time, so a file the map does not know is
        known to be unread and may match the owner's no-tests patterns.
    source_problems: (before, after) text of a changed source file -> why coverage cannot tie the change to tests
        (rules 5 and 6). It must fail closed: what it cannot read is a problem.
    test_problems: text of a changed test file -> why its tests cannot be told apart (rule 7).
    build_units: runs the full suite with per-unit coverage in the project root.
    run_selection: runs the given test IDs and test files (never empty) and writes the normalized results to the
        given path; returns the runner's exit status. The full suite is `make test` itself, never this.
    """

    name: str
    manifest: str
    source_suffixes: Tuple[str, ...]
    reads_recorded: bool
    source_problems: Callable[[str, str], Tuple[str, ...]]
    test_problems: Callable[[str], Tuple[str, ...]]
    build_units: Callable[[], UnitsRun]
    run_selection: Callable[[Sequence[str], Sequence[str], Path], int]
