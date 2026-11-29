"""Properties of land's test selection (skills/guardrails-init/template/.agent/land/land.py).

The selection is a pure function of the impact map, the changed files and the context, so it is checked with
Hypothesis over random maps and change sets. The properties are the design's (docs/land.md, "How the
acceptance criteria will be tested"): locked tests always run, more changes never select less, every unit that
executed a changed file is selected, every rule that cannot tie a change to tests gives the full suite, and no
change selects only the locked tests.
"""

from __future__ import annotations

from typing import Dict, FrozenSet, List, Optional, Tuple

from hypothesis import given, settings
from hypothesis import strategies as st

import land
from land import ChangedFile, Context, ImpactMap, Selection

SETTINGS = settings(max_examples=300, deadline=None, database=None)

SOURCES = tuple(f"src/pkg/m{i}.py" for i in range(6))
DATA = ("src/pkg/table.json", "README.md", "docs/guide.md")
TEST_FILES = tuple(f"tests/test_t{i}.py" for i in range(4))
UNITS = tuple(f"{test_file}::test_{j}" for test_file in TEST_FILES for j in range(3))


@st.composite
def impact_maps(draw: st.DrawFn) -> ImpactMap:
    units: Dict[str, Tuple[str, ...]] = {}
    for unit in UNITS:
        own_file = unit.split("::", 1)[0]
        executed = draw(st.lists(st.sampled_from(SOURCES + DATA[:1]), unique=True, max_size=4))
        units[unit] = tuple(sorted({own_file, *executed}))
    files = {path: f"hash-{path}" for path in SOURCES + DATA + TEST_FILES}
    return ImpactMap(commit="c0", created="2026-11-29T03:00:00Z", tools={"python": "3.12"}, files=files, units=units)


def changed(path: str, kind: str, problems: Tuple[str, ...] = ()) -> ChangedFile:
    return ChangedFile(path=path, kind=kind, deleted=False, problems=problems)


plain_changes = st.lists(
    st.one_of(
        st.sampled_from(SOURCES).map(lambda path: changed(path, "source")),
        st.sampled_from(TEST_FILES).map(lambda path: changed(path, "test")),
        st.just(changed(DATA[0], "data")),
    ),
    unique_by=lambda change: change.path,
    max_size=6,
)
locked_sets = st.frozensets(st.sampled_from(UNITS), max_size=4)


def context(locked: FrozenSet[str], map_problem: Optional[str] = None) -> Context:
    return Context(map_problem=map_problem, no_tests=("*.md", "docs/*"), reads_recorded=True, locked=locked, inert=land.INERT)


def selected(selection: Selection) -> FrozenSet[str]:
    assert selection.full is None, selection.full
    return frozenset(selection.units)


@SETTINGS
@given(impact_maps(), plain_changes, locked_sets)
def test_locked_tests_are_always_selected(imap: ImpactMap, changes: List[ChangedFile], locked: FrozenSet[str]) -> None:
    selection = land.select(imap, changes, context(locked))
    if selection.full is None:
        assert locked <= selected(selection)


@SETTINGS
@given(impact_maps(), plain_changes, plain_changes, locked_sets)
def test_more_changes_never_select_less(
    imap: ImpactMap, first: List[ChangedFile], extra: List[ChangedFile], locked: FrozenSet[str]
) -> None:
    more = first + [change for change in extra if change.path not in {c.path for c in first}]
    smaller = land.select(imap, first, context(locked))
    larger = land.select(imap, more, context(locked))
    if smaller.full is not None:
        assert larger.full is not None
    elif larger.full is None:
        assert selected(smaller) <= selected(larger)


@SETTINGS
@given(impact_maps(), plain_changes, locked_sets)
def test_every_unit_that_executed_a_changed_file_is_selected(
    imap: ImpactMap, changes: List[ChangedFile], locked: FrozenSet[str]
) -> None:
    selection = land.select(imap, changes, context(locked))
    if selection.full is None:
        paths = {change.path for change in changes}
        touching = {unit for unit, files in imap.units.items() if paths & set(files)}
        assert touching <= selected(selection)


@SETTINGS
@given(impact_maps(), plain_changes, locked_sets)
def test_a_changed_test_file_is_selected_whole(
    imap: ImpactMap, changes: List[ChangedFile], locked: FrozenSet[str]
) -> None:
    selection = land.select(imap, changes, context(locked))
    if selection.full is None:
        for change in changes:
            if change.kind == "test":
                assert change.path in selection.test_files
                assert {u for u in imap.units if u.startswith(change.path + "::")} <= selected(selection)


@SETTINGS
@given(impact_maps(), plain_changes, locked_sets, st.data())
def test_changes_coverage_cannot_tie_to_tests_run_the_full_suite(
    imap: ImpactMap, changes: List[ChangedFile], locked: FrozenSet[str], data: st.DataObject
) -> None:
    trigger = data.draw(
        st.sampled_from(
            [
                changed("pyproject.toml", "owned"),
                changed("uv.lock", "owned"),
                changed("tests/conftest.py", "owned"),
                changed("src/pkg/new_module.py", "source"),
                changed("assets/logo.png", "data"),
                changed(SOURCES[0], "source", ("line 3 is outside a function body",)),
                changed(SOURCES[1], "source", ("loads code by a computed name (importlib)",)),
                changed(TEST_FILES[0], "test", ("cannot be parsed",)),
            ]
        )
    )
    others = [change for change in changes if change.path != trigger.path]
    selection = land.select(imap, others + [trigger], context(locked))
    assert selection.full is not None


@SETTINGS
@given(impact_maps(), plain_changes, locked_sets, st.sampled_from(["no map", "map older than 7 days"]))
def test_an_unusable_map_runs_the_full_suite(
    imap: ImpactMap, changes: List[ChangedFile], locked: FrozenSet[str], problem: str
) -> None:
    assert land.select(imap, changes, context(locked, map_problem=problem)).full == problem


@SETTINGS
@given(impact_maps(), locked_sets)
def test_no_change_selects_only_the_locked_tests(imap: ImpactMap, locked: FrozenSet[str]) -> None:
    assert selected(land.select(imap, [], context(locked))) == locked


@SETTINGS
@given(impact_maps(), locked_sets)
def test_unknown_files_matching_no_tests_select_nothing_only_when_reads_are_recorded(
    imap: ImpactMap, locked: FrozenSet[str]
) -> None:
    docs_only = [changed("docs/new.md", "data")]
    assert selected(land.select(imap, docs_only, context(locked))) == locked
    blind = Context(map_problem=None, no_tests=("*.md", "docs/*"), reads_recorded=False, locked=locked, inert=land.INERT)
    assert land.select(imap, docs_only, blind).full is not None


@SETTINGS
@given(impact_maps(), st.sampled_from(SOURCES), locked_sets)
def test_a_deleted_file_selects_the_units_that_executed_it(imap: ImpactMap, path: str, locked: FrozenSet[str]) -> None:
    selection = land.select(imap, [ChangedFile(path=path, kind="source", deleted=True, problems=())], context(locked))
    users = {unit for unit, files in imap.units.items() if path in files}
    if users:
        assert users <= selected(selection)
    else:
        assert selection.full is not None


@SETTINGS
@given(
    st.dictionaries(st.sampled_from(SOURCES + DATA), st.sampled_from(["a", "b"]), max_size=8),
    st.dictionaries(st.sampled_from(SOURCES + DATA), st.sampled_from(["a", "b"]), max_size=8),
)
def test_changed_paths_are_those_whose_content_differs(before: Dict[str, str], after: Dict[str, str]) -> None:
    paths = land.changed_paths(before, after)
    assert paths == sorted(p for p in set(before) | set(after) if before.get(p) != after.get(p))


@SETTINGS
@given(impact_maps(), locked_sets)
def test_a_changed_test_helper_selects_the_units_that_executed_it(imap: ImpactMap, locked: FrozenSet[str]) -> None:
    helper = "tests/helpers.py"
    users = {unit for unit in list(imap.units)[:3]}
    units = {unit: tuple(sorted(set(files) | ({helper} if unit in users else set()))) for unit, files in imap.units.items()}
    with_helper = ImpactMap(commit=imap.commit, created=imap.created, tools=imap.tools, files=imap.files, units=units)
    assert users <= selected(land.select(with_helper, [changed(helper, "test")], context(locked)))


@SETTINGS
@given(impact_maps(), locked_sets)
def test_an_unknown_test_file_runs_the_full_suite_where_reads_are_not_recorded(imap: ImpactMap, locked: FrozenSet[str]) -> None:
    fixture = changed("tests/fixtures/data.json", "test")
    blind = Context(map_problem=None, no_tests=(), reads_recorded=False, locked=locked, inert=land.INERT)
    assert land.select(imap, [fixture], blind).full is not None
    assert land.select(imap, [fixture], context(locked)).full is None
