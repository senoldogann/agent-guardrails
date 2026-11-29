"""land.misses: which merged changes let a now-failing test through (docs/land.md, section 5)."""

from __future__ import annotations

from typing import FrozenSet, List, Optional

from hypothesis import given, settings
from hypothesis import strategies as st

import land
from land import ImpactMap, MergedChange, Selection

UNITS = {
    "tests/test_a.py::test_a": ("src/a.py", "tests/test_a.py"),
    "tests/test_b.py::test_b": ("src/b.py", "tests/test_b.py"),
}
IMAP = ImpactMap(commit="c" * 40, created="2026-11-29T03:00:00Z", tools={}, files={}, units=UNITS)


def change(commit: str, changed: List[str], selection: Optional[Selection]) -> MergedChange:
    return MergedChange(commit=commit, changed=frozenset(changed), selection=selection)


def test_a_change_that_left_out_the_failing_test_it_touched_is_a_miss() -> None:
    narrow = Selection(full=None, units={"tests/test_b.py::test_b": ("x",)}, test_files=())
    found = land.misses(frozenset({"tests/test_a.py::test_a"}), IMAP, [change("c1", ["src/a.py"], narrow)])
    assert [(m.commit, m.test, m.unknown) for m in found] == [("c1", "tests/test_a.py::test_a", False)]


def test_a_change_that_selected_the_test_or_ran_in_full_is_no_miss() -> None:
    selected = Selection(full=None, units={"tests/test_a.py::test_a": ("x",)}, test_files=())
    full = Selection(full="uv.lock changed")
    failing = frozenset({"tests/test_a.py::test_a"})
    assert land.misses(failing, IMAP, [change("c1", ["src/a.py"], selected), change("c2", ["src/a.py"], full)]) == []


def test_a_change_that_did_not_touch_the_test_is_no_miss() -> None:
    narrow = Selection(full=None, units={}, test_files=())
    assert land.misses(frozenset({"tests/test_a.py::test_a"}), IMAP, [change("c1", ["src/b.py"], narrow)]) == []


def test_a_change_without_a_record_is_an_unknown() -> None:
    found = land.misses(frozenset({"tests/test_a.py::test_a"}), IMAP, [change("c1", ["src/a.py"], None)])
    assert [m.unknown for m in found] == [True]


@settings(max_examples=200, deadline=None, database=None)
@given(st.frozensets(st.sampled_from(sorted(UNITS)), min_size=1), st.lists(st.sampled_from(["src/a.py", "src/b.py", "README.md"]), max_size=3))
def test_full_suite_changes_are_never_misses(failing: FrozenSet[str], changed: List[str]) -> None:
    assert land.misses(failing, IMAP, [change("c1", changed, Selection(full="x"))]) == []
