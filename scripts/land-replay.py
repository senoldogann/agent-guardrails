"""Measures land on a Python project's history: what trial mode would have reported, commit by commit.

Usage: python3 scripts/land-replay.py <git-repo> <commits> <map-every> <out.json>

For the last <commits> first-parent commits of the repository's HEAD, oldest first, it:
  - builds an impact map with the kit's pytest_land (the full suite with per-test coverage) on the commit before
    the first one, and again every <map-every> commits, as a nightly map would be;
  - computes land's selection for each commit with the kit's own land.py and land-kinds, against the newest map;
  - runs the full suite on the commit and records each test's outcome and duration;
  - counts a miss when a test that passed on the previous commit fails on this one and the selection left it out.

It works in a git worktree and a virtual environment it creates (the project installed editable, plus pinned
pytest, coverage and pytest-reportlog), and never changes the repository's branches. The JSON it writes holds each
commit's numbers and the totals for the measurement table in docs/land.md.
"""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from types import ModuleType
from typing import Dict, List, Optional, Tuple

KIT = Path(__file__).resolve().parent.parent
TEMPLATE = KIT / "skills" / "guardrails-init" / "template" / ".agent"
TOOLS = ("pytest==8.4.2", "coverage==7.10.7", "pytest-reportlog==1.0.0")
NO_TESTS = ("*.md", "*.rst", "docs/*", "LICENSE*", "CHANGES*", "*.png", "*.svg")


def load_land() -> ModuleType:
    """The kit's own land.py, from the template, so the replay measures exactly what projects run."""
    sys.path.insert(0, str(TEMPLATE / "land"))
    return importlib.import_module("land")


land = load_land()


@dataclass(frozen=True)
class Row:
    commit: str
    subject: str
    full: Optional[str]
    units_total: int
    units_selected: int
    seconds_total: float
    seconds_selected: float
    new_failures: Tuple[str, ...]
    missed: Tuple[str, ...]


def run(args: List[str], cwd: Path) -> str:
    done = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} failed in {cwd} ({done.returncode}): {done.stderr[-2000:]}")
    return done.stdout


def kit_id(nodeid: str) -> str:
    if "::" not in nodeid:
        return nodeid
    path, rest = nodeid.split("::", 1)
    return path + "::" + rest.replace("::", " > ")


def blobs(work: Path, commit: str) -> Dict[str, str]:
    found: Dict[str, str] = {}
    for entry in run(["git", "ls-tree", "-r", "-z", "--full-tree", commit], work).split("\0"):
        if entry:
            meta, path = entry.split("\t", 1)
            mode, kind, blob = meta.split(" ")
            if kind == "blob" and mode in ("100644", "100755"):
                found[path] = blob
    return found


def blob_text(work: Path, blob: str) -> Optional[str]:
    data = subprocess.run(["git", "cat-file", "blob", blob], cwd=work, capture_output=True, check=True).stdout
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def checkout(work: Path, python: Path, commit: str) -> None:
    run(["git", "checkout", "-q", "--detach", commit], work)
    run(["git", "clean", "-qfdx", "-e", ".venv"], work)
    run(["uv", "pip", "install", "-q", "--python", str(python), "-e", "."], work)


def build_map(work: Path, python: Path, commit: str) -> object:
    out = work / ".land-units.json"
    env = {"LAND_UNITS_OUT": str(out), "PYTHONPATH": str(TEMPLATE / "land"), "PATH": "/usr/bin:/bin", "HOME": str(work)}
    done = subprocess.run([str(python), "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "pytest_land"],
                          cwd=work, capture_output=True, text=True, env=env)
    if not out.is_file():
        raise RuntimeError(f"the map at {commit} failed: {done.stdout[-2000:]}{done.stderr[-2000:]}")
    recorded = json.loads(out.read_text())
    out.unlink()
    return land.ImpactMap(commit=commit, created="2026-11-29T00:00:00Z", tools=recorded["tools"],
                          files=blobs(work, commit), units={u: tuple(p) for u, p in recorded["units"].items()})


def full_suite(work: Path, python: Path) -> Tuple[Dict[str, str], Dict[str, float]]:
    log = work / ".land-report.jsonl"
    env = {"PATH": "/usr/bin:/bin", "HOME": str(work)}
    subprocess.run([str(python), "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--report-log={log}"],
                   cwd=work, capture_output=True, text=True, env=env)
    outcomes: Dict[str, str] = {}
    durations: Dict[str, float] = {}
    for line in log.read_text().splitlines():
        record = json.loads(line)
        if record.get("$report_type") != "TestReport":
            continue
        unit = kit_id(record["nodeid"])
        durations[unit] = durations.get(unit, 0.0) + float(record.get("duration") or 0.0)
        if record["outcome"] == "failed":
            outcomes[unit] = "failed"
        elif record["when"] == "call" and outcomes.get(unit) != "failed":
            outcomes[unit] = record["outcome"]
        else:
            outcomes.setdefault(unit, "passed")
    log.unlink()
    return outcomes, durations


def kinds(paths: List[str]) -> Dict[str, str]:
    done = subprocess.run([str(TEMPLATE / "bin" / "land-kinds")], input="".join(p + "\n" for p in paths),
                          capture_output=True, text=True, check=True)
    return {line.split("\t", 1)[1]: line.split("\t", 1)[0] for line in done.stdout.splitlines()}


def selection_for(work: Path, imap: object, commit: str) -> object:
    head = blobs(work, commit)
    paths = land.changed_paths(imap.files, head)
    classified = kinds(paths)
    changes = []
    for path in paths:
        kind = classified[path]
        old, new = imap.files.get(path), head.get(path)
        if kind == "other":
            kind = "source" if path.endswith(".py") else "data"
        problems: Tuple[str, ...] = ()
        if kind == "source" and old and new:
            before, after = blob_text(work, old), blob_text(work, new)
            problems = ("is not UTF-8",) if before is None or after is None else land.python_source_problems(before, after)
        elif kind == "test" and new:
            text = blob_text(work, new)
            problems = ("is not UTF-8",) if text is None else land.python_test_problems(text)
        changes.append(land.ChangedFile(path=path, kind=kind, deleted=new is None, problems=problems))
    context = land.Context(map_problem=None, no_tests=NO_TESTS, reads_recorded=True, locked=frozenset(), inert=land.INERT)
    return land.select(imap, changes, context)


def replay(repo: Path, count: int, map_every: int) -> List[Row]:
    commits = run(["git", "rev-list", "--first-parent", f"--max-count={count + 1}", "HEAD"], repo).split()[::-1]
    work = Path(tempfile.mkdtemp(prefix="land-replay-"))
    run(["git", "worktree", "add", "-q", "--detach", str(work), commits[0]], repo)
    rows: List[Row] = []
    try:
        run(["uv", "venv", "-q", "--python", "3.12", str(work / ".venv")], work)
        python = work / ".venv" / "bin" / "python"
        run(["uv", "pip", "install", "-q", "--python", str(python), *TOOLS], work)
        checkout(work, python, commits[0])
        imap = build_map(work, python, commits[0])
        previous, _ = full_suite(work, python)
        for index, commit in enumerate(commits[1:]):
            if index > 0 and index % map_every == 0:
                imap = build_map(work, python, commits[index])
            checkout(work, python, commit)
            chosen = selection_for(work, imap, commit)
            outcomes, durations = full_suite(work, python)
            selected = [u for u in outcomes if chosen.full is not None or u in chosen.units
                        or u.split("::", 1)[0] in chosen.test_files]
            new_failures = tuple(u for u, o in outcomes.items() if o == "failed" and previous.get(u) == "passed")
            rows.append(Row(
                commit=commit[:12],
                subject=run(["git", "log", "-1", "--format=%s", commit], work).strip(),
                full=chosen.full,
                units_total=len(outcomes),
                units_selected=len(selected),
                seconds_total=round(sum(durations.values()), 3),
                seconds_selected=round(sum(durations.get(u, 0.0) for u in selected), 3),
                new_failures=new_failures,
                missed=tuple(u for u in new_failures if u not in selected),
            ))
            print(json.dumps(asdict(rows[-1])), flush=True)
            previous = outcomes
    finally:
        subprocess.run(["git", "worktree", "remove", "--force", str(work)], cwd=repo, capture_output=True)
    return rows


def totals(rows: List[Row]) -> Dict[str, float]:
    return {
        "commits": len(rows),
        "selective_commits": sum(1 for r in rows if r.full is None),
        "units_selected_ratio": round(sum(r.units_selected for r in rows) / max(1, sum(r.units_total for r in rows)), 3),
        "median_units_selected_ratio": sorted(r.units_selected / max(1, r.units_total) for r in rows)[len(rows) // 2] if rows else 0.0,
        "seconds_full": round(sum(r.seconds_total for r in rows), 2),
        "seconds_land": round(sum(r.seconds_selected for r in rows), 2),
        "new_failures": sum(len(r.new_failures) for r in rows),
        "missed": sum(len(r.missed) for r in rows),
    }


def main(argv: List[str]) -> int:
    if len(argv) != 4:
        print(__doc__, file=sys.stderr)
        return 2
    repo, out = Path(argv[0]).resolve(), Path(argv[3]).resolve()
    rows = replay(repo, int(argv[1]), int(argv[2]))
    summary = totals(rows)
    out.write_text(json.dumps({"repository": str(repo), "map_every": int(argv[2]), "totals": summary,
                               "commits": [asdict(r) for r in rows]}, indent=1) + "\n")
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
