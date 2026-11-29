"""land's verification (land.verify): the default branch's selection against a run's attestation and results.

These are the acceptance criteria of docs/land.md: an agent cannot narrow its own selection, an attestation for
another head or tree does not count, and every required test must have exactly one passing result.
"""

from __future__ import annotations

from typing import Dict, FrozenSet, List, Optional, Tuple

from hypothesis import given, settings
from hypothesis import strategies as st

import land
from land import Attestation, ImpactMap, Selection

HEAD = "a" * 40
TREE = "b" * 40
MAP_COMMIT = "c" * 40
UNITS = {
    "tests/test_a.py::test_one": ("src/a.py", "tests/test_a.py"),
    "tests/test_a.py::test_two": ("src/a.py", "tests/test_a.py"),
    "tests/test_b.py::test_one": ("src/b.py", "tests/test_b.py"),
    "tests/test_c.py::test_one": ("src/c.py", "tests/test_c.py"),
}
IMAP = ImpactMap(commit=MAP_COMMIT, created="2026-11-29T03:00:00Z", tools={}, files={}, units=UNITS)
FILES = frozenset({"tests/test_a.py", "tests/test_b.py", "tests/test_c.py"})
EXPECTED = Selection(full=None, units={"tests/test_a.py::test_one": ("x",), "tests/test_a.py::test_two": ("x",)}, test_files=())


def attestation(units: Tuple[str, ...], full: Optional[str] = None, head: str = HEAD, tree: str = TREE,
                map_commit: str = MAP_COMMIT, test_files: Tuple[str, ...] = ()) -> Attestation:
    return Attestation(head=head, tree=tree, map_commit=map_commit, full=full, units=units, test_files=test_files)


def passed(units: Tuple[str, ...]) -> Dict[str, str]:
    return {unit: "passed" for unit in units}


def problems(expected: Selection, run: Attestation, results: Dict[str, str], doubled: Tuple[str, ...] = (),
             existing: FrozenSet[str] = FILES) -> List[str]:
    return land.verify(expected, IMAP, run, results, doubled, HEAD, TREE, existing)


REQUIRED = tuple(sorted(EXPECTED.units))


def test_an_honest_run_passes() -> None:
    assert problems(EXPECTED, attestation(REQUIRED), passed(REQUIRED)) == []


def test_a_broader_run_passes() -> None:
    everything = tuple(sorted(UNITS))
    assert problems(EXPECTED, attestation(everything), passed(everything)) == []
    assert problems(EXPECTED, attestation((), full="chosen"), passed(everything)) == []


@settings(max_examples=200, deadline=None, database=None)
@given(st.sets(st.sampled_from(REQUIRED), min_size=1))
def test_a_narrowed_selection_fails(left_out: set) -> None:
    kept = tuple(unit for unit in REQUIRED if unit not in left_out)
    found = problems(EXPECTED, attestation(kept), passed(REQUIRED))
    assert any("leaves out" in problem for problem in found)


@settings(max_examples=200, deadline=None, database=None)
@given(st.sets(st.sampled_from(REQUIRED), min_size=1))
def test_a_missing_result_fails_even_when_the_attestation_lists_it(left_out: set) -> None:
    results = passed(tuple(unit for unit in REQUIRED if unit not in left_out))
    assert any("no result" in problem for problem in problems(EXPECTED, attestation(REQUIRED), results))


def test_selecting_less_than_a_required_full_suite_fails() -> None:
    expected = Selection(full="uv.lock is configuration")
    found = problems(expected, attestation(REQUIRED), passed(REQUIRED))
    assert any("requires the full suite" in problem for problem in found)
    assert any("no result" in problem for problem in found)


def test_a_full_run_needs_a_result_for_every_unit_the_map_knows() -> None:
    expected = Selection(full="uv.lock is configuration")
    everything = tuple(sorted(UNITS))
    assert problems(expected, attestation((), full="x"), passed(everything)) == []
    assert problems(expected, attestation((), full="x"), passed(everything[1:])) != []


def test_units_of_deleted_test_files_are_not_required() -> None:
    expected = Selection(full="x")
    kept = tuple(unit for unit in sorted(UNITS) if not unit.startswith("tests/test_c.py"))
    existing = frozenset({"tests/test_a.py", "tests/test_b.py"})
    assert problems(expected, attestation((), full="x"), passed(kept), existing=existing) == []


def test_another_head_tree_or_map_fails() -> None:
    assert any("not the PR's head" in p for p in problems(EXPECTED, attestation(REQUIRED, head="d" * 40), passed(REQUIRED)))
    assert any("tree" in p for p in problems(EXPECTED, attestation(REQUIRED, tree="d" * 40), passed(REQUIRED)))
    assert any("newest map" in p for p in problems(EXPECTED, attestation(REQUIRED, map_commit="d" * 40), passed(REQUIRED)))


def test_a_doubled_failing_or_skipped_result_fails() -> None:
    assert any("more than one" in p for p in problems(EXPECTED, attestation(REQUIRED), passed(REQUIRED), doubled=REQUIRED[:1]))
    failing = dict(passed(REQUIRED), **{REQUIRED[0]: "failed"})
    assert any("did not pass" in p for p in problems(EXPECTED, attestation(REQUIRED), failing))
    skipped = dict(passed(REQUIRED), **{REQUIRED[0]: "skipped"})
    assert any("skipped" in p for p in problems(EXPECTED, attestation(REQUIRED), skipped))


def test_a_changed_test_file_needs_all_its_known_units() -> None:
    expected = Selection(full=None, units={}, test_files=("tests/test_a.py",))
    run = attestation((), test_files=("tests/test_a.py",))
    assert problems(expected, run, passed(REQUIRED)) == []
    assert any("no result" in p for p in problems(expected, run, passed(REQUIRED[:1])))
    assert any("changed test file" in p for p in problems(expected, attestation(()), passed(REQUIRED)))


def test_attestations_and_results_are_read_strictly() -> None:
    good = {"head": HEAD, "tree": TREE, "map_commit": MAP_COMMIT,
            "selection": {"full": None, "units": {"tests/test_a.py::test_one": ["x"]}, "test_files": []}}
    assert land.attestation_from_json(good).units == ("tests/test_a.py::test_one",)
    for broken in ({**good, "head": "main"}, {**good, "selection": []}, [], {**good, "tree": None}):
        try:
            land.attestation_from_json(broken)
        except land.MapError:
            continue
        raise AssertionError(f"accepted {broken!r}")
    results, doubled = land.results_from_tsv("t::a\tpassed\t\nt::a\tfailed\tboom\nt::b\tskipped\twhy\n")
    assert doubled == ("t::a",) and results["t::b"] == "skipped"


def test_inert_github_files_do_not_force_the_full_suite() -> None:
    context = land.Context(map_problem=None, no_tests=(), reads_recorded=True, locked=frozenset(), inert=land.INERT)
    change = land.ChangedFile(path=".github/ISSUE_TEMPLATE/bug.md", kind="owned", deleted=False, problems=())
    assert land.select(IMAP, [change], context).full is None
    workflow = land.ChangedFile(path=".github/workflows/ci.yml", kind="owned", deleted=False, problems=())
    assert land.select(IMAP, [workflow], context).full is not None
