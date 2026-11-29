"""Records, for each test, the repository files it executed or opened: land's Python impact map.

Loaded only by `.agent/bin/land map`, with ``-p pytest_land`` and coverage.py on the path. Coverage starts at
configure time, before the test modules are imported, and every test runs in a coverage context named by its kit
test ID, from the start of its setup to the end of its teardown, so fixtures count for the test that uses them.
Code that runs at import or collection time belongs to no test; land treats a change to such code as affecting
every test (docs/land.md, rule 5). An ``open`` audit hook records the repository files a test opens, so a data
file a test reads is in its unit too.

At the end of the session it writes {"units": {<id>: [<file>, ...]}, "tools": {...}} as JSON to the path in
the environment variable LAND_UNITS_OUT. The test outcome is pytest's own; land does not change it.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Dict, Iterator, Optional, Set, Tuple

import coverage
import pytest

ROOT = Path.cwd().resolve()
EXCLUDED_DIRS = (".agent", ".venv", ".git", ".hypothesis", ".pytest_cache", "node_modules")

_coverage: Optional[coverage.Coverage] = None
_current: Optional[str] = None
_opened: Dict[str, Set[str]] = {}
_units: Dict[str, None] = {}


def kit_test_id(nodeid: str) -> str:
    """pytest's <file>::<Class>::<test[param]> as the kit's <file>::<Class> > <test[param]> (results-pytest-ids)."""
    if "::" not in nodeid:
        return nodeid
    path, rest = nodeid.split("::", 1)
    return path + "::" + rest.replace("::", " > ")


def repository_file(raw: str) -> Optional[str]:
    """A path as a repository-relative one, or None outside the repository or in a directory land ignores."""
    try:
        path = Path(raw)
        absolute = path if path.is_absolute() else Path.cwd() / path
        relative = absolute.resolve().relative_to(ROOT)
    except (OSError, ValueError, RuntimeError):
        return None
    if not relative.parts or relative.parts[0] in EXCLUDED_DIRS:
        return None
    return relative.as_posix()


def _audit(event: str, args: Tuple[object, ...]) -> None:
    if event != "open" or _current is None or not args:
        return
    target = args[0]
    if isinstance(target, (str, bytes, os.PathLike)):
        name = os.fsdecode(target)
        path = repository_file(name)
        if path is not None and os.path.isfile(name):
            _opened.setdefault(_current, set()).add(path)


def pytest_configure(config: pytest.Config) -> None:
    global _coverage
    if os.environ.get("LAND_UNITS_OUT") is None:
        raise pytest.UsageError("pytest_land needs LAND_UNITS_OUT: run it through .agent/bin/land map")
    _coverage = coverage.Coverage(
        data_file=None,
        source=[str(ROOT)],
        omit=[str(ROOT / directory / "*") for directory in EXCLUDED_DIRS],
        config_file=False,
    )
    _coverage.start()
    sys.addaudithook(_audit)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: Optional[pytest.Item]) -> Iterator[None]:
    global _current
    unit = kit_test_id(item.nodeid)
    _units[unit] = None
    _current = unit
    if _coverage is not None:
        _coverage.switch_context(unit)
    yield
    if _coverage is not None:
        _coverage.switch_context("")
    _current = None


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if _coverage is None:
        return
    _coverage.stop()
    data = _coverage.get_data()
    files: Dict[str, Set[str]] = {unit: {unit.split("::", 1)[0]} for unit in _units}
    for measured in data.measured_files():
        path = repository_file(measured)
        if path is None:
            continue
        contexts = data.contexts_by_lineno(measured)
        for names in contexts.values():
            for unit in names:
                if unit in files:
                    files[unit].add(path)
    for unit, opened in _opened.items():
        if unit in files:
            files[unit].update(opened)
    out = {
        "units": {unit: sorted(paths) for unit, paths in sorted(files.items())},
        "tools": {
            "python": "{}.{}".format(*sys.version_info[:2]),
            "pytest": pytest.__version__,
            "coverage": coverage.__version__,
        },
    }
    Path(os.environ["LAND_UNITS_OUT"]).write_text(json.dumps(out, indent=1, sort_keys=True) + "\n")
