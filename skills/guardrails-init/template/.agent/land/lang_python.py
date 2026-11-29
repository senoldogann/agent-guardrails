"""land's Python adapter (see adapter.py): pytest, coverage.py through pytest_land.py, and Python's own parser."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Dict, List, Sequence

import land
from adapter import Adapter, AdapterError, UnitsRun

COVERAGE_REQUIREMENT = "coverage==7.10.7"


def node_id(unit: str) -> str:
    """A kit test ID as pytest's node ID: <file>::<Class> > <test> becomes <file>::<Class>::<test>."""
    if "::" not in unit:
        return unit
    path, rest = unit.split("::", 1)
    return path + "::" + rest.replace(" > ", "::")


def with_path(entry: Path) -> Dict[str, str]:
    environment = dict(os.environ)
    prior = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = str(entry.resolve()) + (os.pathsep + prior if prior else "")
    return environment


def build_units() -> UnitsRun:
    """The full suite under pytest_land, with coverage.py added to the project's environment for this run only."""
    out = Path(".agent/reports/land/units.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    environment = with_path(Path(".agent/land"))
    environment["LAND_UNITS_OUT"] = str(out.resolve())
    status = subprocess.run(
        ["uv", "run", "--with", COVERAGE_REQUIREMENT, "python", "-m", "pytest", "-p", "no:cacheprovider", "-p", "pytest_land"],
        env=environment,
    ).returncode
    if not out.is_file():
        raise AdapterError(f"pytest ended with status {status} before pytest_land wrote {out}")
    recorded = json.loads(out.read_text())
    out.unlink()
    if not isinstance(recorded, dict) or not isinstance(recorded.get("units"), dict) or not isinstance(recorded.get("tools"), dict):
        raise AdapterError(f"{out} is not what pytest_land writes")
    units: Dict[str, List[str]] = {str(unit): [str(path) for path in paths] for unit, paths in recorded["units"].items()}
    tools = {str(name): str(version) for name, version in recorded["tools"].items()}
    return UnitsRun(status=status, units=units, tools=tools)


def run_selection(units: Sequence[str], test_files: Sequence[str], results: Path) -> int:
    """Runs the selection as `make test` runs the suite (the locked integrity plugin and the report log), so
    results-pytest writes the same normalized results."""
    targets = sorted({node_id(unit) for unit in units} | set(test_files))
    results.parent.mkdir(parents=True, exist_ok=True)
    log = results.parent / "test.reportlog.jsonl"
    args_file = results.parent / "land-targets.txt"
    args_file.write_text("".join(target + "\n" for target in targets))
    status = subprocess.run(
        ["uv", "run", "pytest", "-p", "no:cacheprovider", "-p", "pytest_integrity", f"--report-log={log}", f"@{args_file}"],
        env=with_path(Path(".agent/test-support")),
    ).returncode
    converted = subprocess.run([".agent/bin/results-pytest", str(log)], capture_output=True, text=True)
    if converted.returncode != 0:
        raise AdapterError(f"results-pytest failed: {converted.stderr.strip()}")
    results.write_text(converted.stdout)
    return status


ADAPTER = Adapter(
    name="python",
    manifest="pyproject.toml",
    source_suffixes=(".py",),
    reads_recorded=True,
    source_problems=land.python_source_problems,
    test_problems=land.python_test_problems,
    build_units=build_units,
    run_selection=run_selection,
)
