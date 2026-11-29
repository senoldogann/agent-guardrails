"""land's commands: the side effects around land.py (git, files, pytest, the GitHub API).

Usage (through .agent/bin/land, from the project root):
  cli.py map <out.json>
      Runs the full suite with pytest_land and writes the impact map of HEAD. Exits with pytest's status, so a red
      suite fails the nightly run; the map is written either way.
  cli.py fetch-map <default-branch> <out-dir>
      Writes <out-dir>/map.json from the newest successful land-map job run (checks-python.yml, nightly or by hand) of the default branch, read through the
      GitHub Actions API, and <out-dir>/status.json with why the map cannot be used (or null).
  cli.py select <map-dir> <head>
      Prints the selection for <head> as JSON.
  cli.py shadow <map-dir> <head> <results-dir> <out-dir>
      Trial mode: compares the selection with the full suite's results of the same head and writes
      <out-dir>/shadow.json and shadow.md. It never fails the run because of what it finds.

The map, its status and the land code are read from the default branch side (the map's own commit for the
owner's no-tests patterns), never from the PR's own configuration.
"""

from __future__ import annotations

import datetime
import io
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

import land
from land import ChangedFile, Context, ImpactMap, Selection

COVERAGE_REQUIREMENT = "coverage==7.10.7"
MAP_WORKFLOW = ".github/workflows/checks-python.yml"
MAP_ARTIFACT = "land-map"
MAP_EVENTS = ("schedule", "workflow_dispatch")
MAX_MAP_AGE = datetime.timedelta(days=7)
MAX_COMMITS_BEHIND = 200
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_MAP_BYTES = 32 * 1024 * 1024
NO_TESTS_FILE = ".github/land-no-tests"
DEFAULT_NO_TESTS = ("*.md", "docs/*", "LICENSE", "LICENSE.*", "*.png", "*.jpg", "*.jpeg", "*.gif", "*.svg")
KINDS_SCRIPT = ".agent/bin/land-kinds"


class LandError(Exception):
    """A step land cannot complete; the message says which and why."""


def git(*args: str) -> str:
    done = subprocess.run(["git", *args], capture_output=True, text=True)
    if done.returncode != 0:
        raise LandError(f"git {' '.join(args)} failed ({done.returncode}): {done.stderr.strip()}")
    return done.stdout


def git_blob_text(blob: str) -> Optional[str]:
    """A blob's text, or None when it is not UTF-8."""
    done = subprocess.run(["git", "cat-file", "blob", blob], capture_output=True)
    if done.returncode != 0:
        raise LandError(f"git cat-file blob {blob} failed: {done.stderr.decode(errors='replace').strip()}")
    try:
        return done.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return None


def tree_blobs(commit: str) -> Dict[str, str]:
    """Every regular file of a commit with its blob id (the content hash land compares)."""
    blobs: Dict[str, str] = {}
    for entry in git("ls-tree", "-r", "-z", "--full-tree", commit).split("\0"):
        if not entry:
            continue
        meta, path = entry.split("\t", 1)
        mode, kind, blob = meta.split(" ")
        if kind == "blob" and mode in ("100644", "100755"):
            blobs[path] = blob
    return blobs


def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def write_json(path: Path, value: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=1, sort_keys=True) + "\n")


def command_map(out: Path) -> int:
    if git("status", "--porcelain").strip():
        raise LandError("the working tree must be clean: the map describes HEAD")
    head = git("rev-parse", "HEAD").strip()
    units_file = out.with_suffix(".units.json")
    environment = dict(os.environ)
    environment["LAND_UNITS_OUT"] = str(units_file.resolve())
    environment["PYTHONPATH"] = str(Path(".agent/land").resolve()) + os.pathsep + environment.get("PYTHONPATH", "")
    units_file.parent.mkdir(parents=True, exist_ok=True)
    status = subprocess.run(
        ["uv", "run", "--with", COVERAGE_REQUIREMENT, "python", "-m", "pytest", "-p", "no:cacheprovider", "-p", "pytest_land"],
        env=environment,
    ).returncode
    if not units_file.is_file():
        raise LandError(f"pytest ended with status {status} before pytest_land wrote {units_file}")
    recorded = json.loads(units_file.read_text())
    units_file.unlink()
    if not isinstance(recorded, dict):
        raise LandError(f"{units_file} is not a JSON object")
    imap = {
        "format": land.MAP_FORMAT,
        "commit": head,
        "created": utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tools": recorded.get("tools"),
        "files": tree_blobs(head),
        "units": recorded.get("units"),
    }
    land.map_from_json(imap)
    write_json(out, imap)
    print(f"land map: {len(imap['files'])} files, {len(recorded.get('units') or {})} test units at {head}; pytest status {status}")
    return status


def api_get(url: str, token: str) -> bytes:
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read(MAX_ARCHIVE_BYTES + 1)
    except urllib.error.HTTPError as error:
        raise LandError(f"GET {url} answered {error.code}: {error.read(500).decode(errors='replace')}") from error


def api_json(url: str, token: str) -> Dict[str, object]:
    value = json.loads(api_get(url, token))
    if not isinstance(value, dict):
        raise LandError(f"GET {url} did not answer a JSON object")
    return value


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def download_archive(url: str, token: str) -> bytes:
    """An artifact archive: GitHub answers with a redirect to storage, which must not receive the token."""
    opener = urllib.request.build_opener(NoRedirect)
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    try:
        opener.open(request, timeout=60)
        raise LandError(f"GET {url} did not redirect to the archive")
    except urllib.error.HTTPError as error:
        location = error.headers.get("Location")
        if error.code not in (301, 302, 303, 307, 308) or not location:
            raise LandError(f"GET {url} answered {error.code}") from error
    with urllib.request.urlopen(location, timeout=120) as response:
        archive = response.read(MAX_ARCHIVE_BYTES + 1)
    if len(archive) > MAX_ARCHIVE_BYTES:
        raise LandError("the land-map archive is larger than land accepts")
    return archive


def map_from_archive(archive: bytes) -> Dict[str, object]:
    """map.json from the artifact archive, read in memory: exactly one regular file with that name, never extracted."""
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        entries = bundle.infolist()
        if [entry.filename for entry in entries] != ["map.json"] or entries[0].is_dir():
            raise LandError(f"the land-map artifact must hold only map.json, not {[e.filename for e in entries]}")
        if entries[0].file_size > MAX_MAP_BYTES or (entries[0].external_attr >> 16) & 0o170000 not in (0, 0o100000):
            raise LandError("map.json in the land-map artifact is too large or not a regular file")
        value = json.loads(bundle.read(entries[0]))
    if not isinstance(value, dict):
        raise LandError("map.json is not a JSON object")
    return value


def runs_of(payload: Mapping[str, object]) -> List[Dict[str, object]]:
    runs = payload.get("workflow_runs")
    if not isinstance(runs, list):
        raise LandError("the workflow runs answer has no list of runs")
    return [run for run in runs if isinstance(run, dict)]


def newest_map_run(runs: Sequence[Mapping[str, object]], default_branch: str) -> Tuple[Optional[Mapping[str, object]], Optional[str]]:
    """The newest successful land-map run of the default branch, and why the map cannot be trusted (or None).

    Only runs of the default branch's own land-map.yml started by the schedule or by hand count: a run on another
    branch, or of another workflow with the same name, ran other code. A newest completed run that did not
    succeed (failed, cancelled, timed out) is a problem even when an older run succeeded: its failures are not
    explained yet, so land runs the full suite.
    """
    mine = [
        run
        for run in runs
        if run.get("path") == MAP_WORKFLOW and run.get("head_branch") == default_branch and run.get("event") in MAP_EVENTS
    ]
    mine.sort(key=lambda run: (str(run.get("created_at")), int(str(run.get("run_number") or 0)), int(str(run.get("id") or 0))))
    completed = [run for run in mine if run.get("status") == "completed"]
    successful = [run for run in completed if run.get("conclusion") == "success"]
    problem: Optional[str] = None
    if completed and completed[-1].get("conclusion") != "success":
        problem = f"the newest land-map run ({completed[-1].get('html_url')}) concluded {completed[-1].get('conclusion')}"
    return (successful[-1] if successful else None), problem


def command_fetch_map(default_branch: str, out_dir: Path) -> int:
    token = os.environ.get("GITHUB_TOKEN", "")
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    if not token or not repository:
        raise LandError("fetch-map needs GITHUB_TOKEN and GITHUB_REPOSITORY (it runs in GitHub Actions)")
    branch = urllib.parse.quote(default_branch, safe="")
    url = f"{api}/repos/{repository}/actions/workflows/checks-python.yml/runs?branch={branch}&per_page=30"
    run, problem = newest_map_run(runs_of(api_json(url, token)), default_branch)
    if run is None:
        write_json(out_dir / "status.json", {"problem": problem or "no successful land-map run of the default branch"})
        return 0
    artifacts = api_json(f"{api}/repos/{repository}/actions/runs/{run.get('id')}/artifacts", token).get("artifacts")
    named = [a for a in artifacts if isinstance(a, dict) and a.get("name") == MAP_ARTIFACT] if isinstance(artifacts, list) else []
    if len(named) != 1 or named[0].get("expired"):
        write_json(out_dir / "status.json", {"problem": problem or f"run {run.get('html_url')} has no usable {MAP_ARTIFACT} artifact"})
        return 0
    imap = map_from_archive(download_archive(str(named[0].get("archive_download_url")), token))
    land.map_from_json(imap)
    write_json(out_dir / "map.json", imap)
    write_json(out_dir / "status.json", {"problem": problem, "run": run.get("html_url")})
    print(f"land map from {run.get('html_url')}")
    return 0


def load_map_dir(map_dir: Path) -> Tuple[Optional[ImpactMap], Optional[str]]:
    """The map and the status fetch-map wrote, as (map, problem); a missing or unreadable map is a problem."""
    status_file = map_dir / "status.json"
    status = json.loads(status_file.read_text()) if status_file.is_file() else {}
    problem = status.get("problem") if isinstance(status, dict) else "status.json is not a JSON object"
    map_file = map_dir / "map.json"
    if not map_file.is_file():
        return None, str(problem or "no impact map")
    try:
        imap = land.map_from_json(json.loads(map_file.read_text()))
    except (ValueError, land.MapError) as error:
        return None, f"the impact map cannot be read: {error}"
    return imap, (str(problem) if problem else None)


def staleness(imap: ImpactMap, head: str, now: datetime.datetime) -> Optional[str]:
    created = datetime.datetime.strptime(imap.created, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    if now - created > MAX_MAP_AGE:
        return f"the impact map is older than {MAX_MAP_AGE.days} days ({imap.created})"
    try:
        git("cat-file", "-e", imap.commit + "^{commit}")
    except LandError:
        return f"the impact map's commit {imap.commit} is not in this clone"
    ancestor = subprocess.run(["git", "merge-base", "--is-ancestor", imap.commit, head], capture_output=True).returncode == 0
    if ancestor:
        behind = int(git("rev-list", "--count", f"{imap.commit}..{head}").strip())
        if behind > MAX_COMMITS_BEHIND:
            return f"the impact map is {behind} commits behind (more than {MAX_COMMITS_BEHIND})"
    return None


def kinds(paths: Sequence[str]) -> Dict[str, str]:
    """owned, test or other for each path, by the kit's own rules (is_human_owned and is_test_path in lib.sh)."""
    if not paths:
        return {}
    done = subprocess.run([KINDS_SCRIPT], input="".join(p + "\n" for p in paths), capture_output=True, text=True)
    if done.returncode != 0:
        raise LandError(f"{KINDS_SCRIPT} failed: {done.stderr.strip()}")
    found: Dict[str, str] = {}
    for line in done.stdout.splitlines():
        kind, path = line.split("\t", 1)
        found[path] = kind
    if set(found) != set(paths):
        raise LandError(f"{KINDS_SCRIPT} did not classify every path")
    return found


def change_of(path: str, kind: str, old_blob: Optional[str], new_blob: Optional[str]) -> ChangedFile:
    deleted = new_blob is None
    if kind == "other":
        kind = "source" if path.endswith(".py") else "data"
    problems: Tuple[str, ...] = ()
    if kind == "source" and old_blob is not None and new_blob is not None:
        before, after = git_blob_text(old_blob), git_blob_text(new_blob)
        problems = ("is not UTF-8",) if before is None or after is None else land.python_source_problems(before, after)
    elif kind == "test" and new_blob is not None:
        text = git_blob_text(new_blob)
        problems = ("is not UTF-8",) if text is None else land.python_test_problems(text)
    return ChangedFile(path=path, kind=kind, deleted=deleted, problems=problems)


def locked_units(head: str, head_files: Mapping[str, str]) -> FrozenSet[str]:
    units: Set[str] = set()
    for path in head_files:
        if path.startswith("specs/") and path.endswith("/tests.lock"):
            text = git_blob_text(head_files[path]) or ""
            units.update(line for line in text.splitlines() if line.strip())
    return frozenset(units)


def no_tests_patterns(imap: ImpactMap) -> Tuple[str, ...]:
    """The owner's patterns as of the map's commit (the default branch), never the PR's own."""
    blob = tree_blobs(imap.commit).get(NO_TESTS_FILE)
    extra: List[str] = []
    if blob is not None:
        extra = [line.strip() for line in (git_blob_text(blob) or "").splitlines() if line.strip() and not line.startswith("#")]
    return DEFAULT_NO_TESTS + tuple(extra)


def selection_for(map_dir: Path, head: str) -> Tuple[Selection, Optional[ImpactMap]]:
    imap, problem = load_map_dir(map_dir)
    head_files = tree_blobs(head)
    locked = locked_units(head, head_files)
    if imap is None:
        return land.full_suite(problem or "no impact map"), None
    problem = problem or staleness(imap, head, utc_now())
    if problem is not None:
        return land.full_suite(problem), imap
    paths = land.changed_paths(imap.files, head_files)
    classified = kinds(paths)
    changes = [change_of(p, classified[p], imap.files.get(p), head_files.get(p)) for p in paths]
    context = Context(map_problem=None, no_tests=no_tests_patterns(imap), reads_recorded=True, locked=locked, inert=land.INERT)
    return land.select(imap, changes, context), imap


def selection_json(selection: Selection) -> Dict[str, object]:
    return {"full": selection.full, "units": {u: list(r) for u, r in selection.units.items()}, "test_files": list(selection.test_files)}


def command_select(map_dir: Path, head: str) -> int:
    selection, _ = selection_for(map_dir, head)
    print(json.dumps(selection_json(selection), indent=1, sort_keys=True))
    return 0


def read_results(results_dir: Path) -> Dict[str, str]:
    results: Dict[str, str] = {}
    tsv = results_dir / "test.tsv"
    if not tsv.is_file():
        raise LandError(f"{tsv} is missing: run the full suite (make test or make ci) first")
    for line in tsv.read_text().splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            results[parts[0]] = parts[1]
    return results


def read_durations(results_dir: Path) -> Dict[str, float]:
    durations: Dict[str, float] = {}
    log = results_dir / "test.reportlog.jsonl"
    if not log.is_file():
        return durations
    for line in log.read_text().splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("$report_type") == "TestReport":
            duration = record.get("duration")
            if isinstance(duration, (int, float)):
                unit = land_unit(str(record.get("nodeid", "")))
                durations[unit] = durations.get(unit, 0.0) + float(duration)
    return durations


def land_unit(nodeid: str) -> str:
    if "::" not in nodeid:
        return nodeid
    path, rest = nodeid.split("::", 1)
    return path + "::" + rest.replace("::", " > ")


def is_selected(unit: str, selection: Selection) -> bool:
    return selection.full is not None or unit in selection.units or unit.split("::", 1)[0] in selection.test_files


def command_shadow(map_dir: Path, head: str, results_dir: Path, out_dir: Path) -> int:
    try:
        selection, imap = selection_for(map_dir, head)
    except LandError as error:
        selection, imap = land.full_suite(f"land could not select: {error}"), None
    results = read_results(results_dir)
    durations = read_durations(results_dir)
    chosen = sorted(unit for unit in results if is_selected(unit, selection))
    missed = sorted(unit for unit, status in results.items() if status in ("failed", "error") and not is_selected(unit, selection))
    report = {
        "head": head,
        "map_commit": imap.commit if imap is not None else None,
        "full": selection.full,
        "units_total": len(results),
        "units_selected": len(chosen),
        "seconds_total": round(sum(durations.values()), 3),
        "seconds_selected": round(sum(durations.get(unit, 0.0) for unit in chosen), 3),
        "would_have_missed": missed,
        "selection": selection_json(selection),
    }
    write_json(out_dir / "shadow.json", report)
    lines = ["### land (trial mode: the full suite decided this run)", ""]
    if selection.full is not None:
        lines.append(f"Selection: **full suite**, because {selection.full}.")
    else:
        lines.append(
            f"Selection: **{len(chosen)} of {len(results)}** test units, "
            f"{report['seconds_selected']} s of {report['seconds_total']} s of test time."
        )
    if missed:
        lines += ["", "**Would have missed** (failed in the full suite, left out by the selection):"]
        lines += [f"- `{unit}`" for unit in missed]
    (out_dir / "shadow.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    return 0


def main(argv: Sequence[str]) -> int:
    commands = {"map": 1, "fetch-map": 2, "select": 2, "shadow": 4}
    if len(argv) < 1 or argv[0] not in commands or len(argv) - 1 != commands[argv[0]]:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        if argv[0] == "map":
            return command_map(Path(argv[1]))
        if argv[0] == "fetch-map":
            return command_fetch_map(argv[1], Path(argv[2]))
        if argv[0] == "select":
            return command_select(Path(argv[1]), argv[2])
        return command_shadow(Path(argv[1]), argv[2], Path(argv[3]), Path(argv[4]))
    except (LandError, land.MapError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
