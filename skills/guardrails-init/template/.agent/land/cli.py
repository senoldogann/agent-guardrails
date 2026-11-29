"""land's commands: the side effects around land.py (git, files, pytest, the GitHub API).

Usage (through .agent/bin/land, from the project root):
  cli.py map <out.json>
      Runs the full suite with pytest_land and writes the impact map of HEAD. Exits with pytest's status, so a red
      suite fails the nightly run; the map is written either way.
  cli.py fetch-map <default-branch> <out-dir>
      Writes <out-dir>/map.json from the newest successful land-map.yml run of the default branch (on a merge, nightly
      or by hand), read through the
      GitHub Actions API, and <out-dir>/status.json with why the map cannot be used (or null).
  cli.py select <map-dir> <head>
      Prints the selection for <head> as JSON.
  cli.py shadow <map-dir> <head> <results-dir> <out-dir>
      Trial mode: compares the selection with the full suite's results of the same head and writes
      <out-dir>/shadow.json and shadow.md. It never fails the run because of what it finds.
  cli.py run <map-dir> <out-dir>
      Gate mode: runs only the selection for HEAD (the full suite with `make test` when land requires it), writes the
      normalized results as `make test` does, and <out-dir>/attestation.json and results.tsv. Exits with pytest's
      status.
  cli.py misses <default-branch> <map.json> <results.tsv> <out-dir>
      After a red map run: the merged changes that may have let a now-failing test through (misses.json, misses.md).
  cli.py fetch-attestation <run-id> <head> <out.zip>
      Writes the land-attestation artifact of that checks run, for that head, as GitHub lists it.
  cli.py verify <map-dir> <attestation.zip> <head> <out-dir>
      The default branch's verifier (land-verify.yml): writes <out-dir>/verdict.json from the run's land-attestation
      artifact, judged against the selection this checkout's land code computes for <head>.

The map, its status and the land code are read from the default branch side (the map's own commit for the
owner's no-tests patterns), never from the PR's own configuration.
"""

from __future__ import annotations

import datetime
import io
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

import land
from adapter import Adapter, AdapterError
from land import ChangedFile, Context, ImpactMap, Selection
from lang_node import ADAPTER as NODE
from lang_python import ADAPTER as PYTHON
from lang_rust import ADAPTER as RUST
from lang_swift import ADAPTER as SWIFT

# The language adapters (adapter.py), one per checks-<lang> workflow land supports.
ADAPTERS: Tuple[Adapter, ...] = (PYTHON, NODE, RUST, SWIFT)

MAP_WORKFLOW = ".github/workflows/land-map.yml"
MAP_ARTIFACT = "land-map"
MAP_EVENTS = ("push", "schedule", "workflow_dispatch")
ATTESTATION_ARTIFACT = "land-attestation"
ATTESTATION_FILES = ("attestation.json", "results.tsv")
RESULTS = Path(".agent/reports/results")
MAX_MAP_AGE = datetime.timedelta(days=7)
MAX_COMMITS_BEHIND = 200
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_MAP_BYTES = 32 * 1024 * 1024
NO_TESTS_FILE = ".github/land-no-tests"
DEFAULT_NO_TESTS = ("*.md", "docs/*", "LICENSE", "LICENSE.*", "*.png", "*.jpg", "*.jpeg", "*.gif", "*.svg")
KINDS_SCRIPT = ".agent/bin/land-kinds"


def detect_adapter() -> Adapter:
    """The language adapter of the project at the current directory, by its manifest at the root. A repository with
    the manifests of several languages is refused: one map cannot serve two test runners."""
    found = [adapter for adapter in ADAPTERS if Path(adapter.manifest).is_file()]
    if len(found) != 1:
        names = ", ".join(adapter.manifest for adapter in ADAPTERS)
        raise LandError(f"land needs exactly one of {names} at the repository root, found {len(found)}")
    return found[0]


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
    adapter = detect_adapter()
    head = git("rev-parse", "HEAD").strip()
    found = adapter.build_units()
    imap = {
        "format": land.MAP_FORMAT,
        "commit": head,
        "created": utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tools": dict(found.tools, language=adapter.name),
        "files": tree_blobs(head),
        "units": found.units,
    }
    land.map_from_json(imap)
    write_json(out, imap)
    print(f"land map ({adapter.name}): {len(imap['files'])} files, {len(found.units)} test units at {head}; runner status {found.status}")
    return found.status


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


def archive_files(archive: bytes, names: Sequence[str]) -> Dict[str, bytes]:
    """The files of an artifact archive, read in memory and never extracted: exactly `names`, each a regular file
    within the size limit. Anything else (another name, a directory, a link, a path) refuses the whole archive."""
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        entries = bundle.infolist()
        if sorted(entry.filename for entry in entries) != sorted(names):
            raise LandError(f"the artifact must hold exactly {list(names)}, not {[e.filename for e in entries]}")
        files: Dict[str, bytes] = {}
        for entry in entries:
            if entry.is_dir() or entry.file_size > MAX_MAP_BYTES or (entry.external_attr >> 16) & 0o170000 not in (0, 0o100000):
                raise LandError(f"{entry.filename} in the artifact is too large or not a regular file")
            files[entry.filename] = bundle.read(entry)
    return files


def map_from_archive(archive: bytes) -> Dict[str, object]:
    """map.json from the land-map artifact (see archive_files)."""
    value = json.loads(archive_files(archive, ["map.json"])["map.json"])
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

    Only runs of the default branch's own land-map.yml started by a push to it, the schedule or by hand count: a
    run on another branch, or of another workflow with the same name, ran other code. A newest finished run that
    did not succeed (failed, timed out) is a problem even when an older run succeeded: its failures are not
    explained yet, so land runs the full suite. Cancelled runs are skipped: a newer push cancels the map run of
    the one before (the workflow's concurrency), which says nothing about the suite.
    """
    mine = [
        run
        for run in runs
        if run.get("path") == MAP_WORKFLOW and run.get("head_branch") == default_branch and run.get("event") in MAP_EVENTS
    ]
    mine.sort(key=lambda run: (str(run.get("created_at")), int(str(run.get("run_number") or 0)), int(str(run.get("id") or 0))))
    completed = [run for run in mine if run.get("status") == "completed" and run.get("conclusion") != "cancelled"]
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
    url = f"{api}/repos/{repository}/actions/workflows/land-map.yml/runs?branch={branch}&per_page=30"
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


def change_of(adapter: Adapter, path: str, kind: str, old_blob: Optional[str], new_blob: Optional[str]) -> ChangedFile:
    deleted = new_blob is None
    if kind == "other":
        kind = "source" if path.endswith(adapter.source_suffixes) else "data"
    problems: Tuple[str, ...] = ()
    if kind == "source" and old_blob is not None and new_blob is not None:
        before, after = git_blob_text(old_blob), git_blob_text(new_blob)
        problems = ("is not UTF-8",) if before is None or after is None else adapter.source_problems(before, after)
    elif kind == "test" and new_blob is not None:
        text = git_blob_text(new_blob)
        problems = ("is not UTF-8",) if text is None else adapter.test_problems(text)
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
    adapter = detect_adapter()
    if imap.tools.get("language", adapter.name) != adapter.name:
        return land.full_suite(f"the impact map is of {imap.tools.get('language')}, this project is {adapter.name}"), imap
    paths = land.changed_paths(imap.files, head_files)
    classified = kinds(paths)
    changes = [change_of(adapter, p, classified[p], imap.files.get(p), head_files.get(p)) for p in paths]
    context = Context(
        map_problem=None, no_tests=no_tests_patterns(imap), reads_recorded=adapter.reads_recorded, locked=locked, inert=land.INERT
    )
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


def run_selected(selection: Selection) -> int:
    """Runs the selection: the full suite is the project's own `make test`; an empty selection (no locked test and
    nothing affected) runs nothing; anything else goes to the language adapter, which writes the same normalized
    results `make test` writes."""
    RESULTS.mkdir(parents=True, exist_ok=True)
    tsv = RESULTS / "test.tsv"
    if selection.full is not None:
        return subprocess.run(["make", "--no-print-directory", "test"]).returncode
    if not selection.units and not selection.test_files:
        tsv.write_text("")
        return 0
    return detect_adapter().run_selection(sorted(selection.units), sorted(selection.test_files), tsv)


def command_fetch_attestation(run_id: str, head: str, out: Path) -> int:
    """Writes the land-attestation archive of exactly one checks run: the artifact must belong to run `run_id`
    and to head `head` (GitHub's own record of the run, not anything the run wrote), and must not be expired."""
    token = os.environ.get("GITHUB_TOKEN", "")
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    if not token or not repository:
        raise LandError("fetch-attestation needs GITHUB_TOKEN and GITHUB_REPOSITORY (it runs in GitHub Actions)")
    if not run_id.isdigit() or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
        raise LandError("fetch-attestation needs a run id and a full head SHA")
    listed = api_json(f"{api}/repos/{repository}/actions/runs/{run_id}/artifacts?name={ATTESTATION_ARTIFACT}&per_page=100", token)
    artifacts = listed.get("artifacts")
    candidates = [
        artifact
        for artifact in (artifacts if isinstance(artifacts, list) else [])
        if isinstance(artifact, dict)
        and artifact.get("name") == ATTESTATION_ARTIFACT
        and not artifact.get("expired")
        and isinstance(artifact.get("workflow_run"), dict)
        and str(artifact["workflow_run"].get("id")) == run_id
        and artifact["workflow_run"].get("head_sha") == head
    ]
    if not candidates:
        raise LandError(f"run {run_id} has no {ATTESTATION_ARTIFACT} artifact for {head}")
    newest = max(candidates, key=lambda artifact: (str(artifact.get("created_at")), int(str(artifact.get("id") or 0))))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(download_archive(str(newest.get("archive_download_url")), token))
    return 0


def command_run(map_dir: Path, out_dir: Path) -> int:
    """Runs the selection for HEAD and writes the attestation and the results the verifier reads."""
    if git("status", "--porcelain").strip():
        raise LandError("the working tree must be clean: the attestation describes HEAD")
    head = git("rev-parse", "HEAD").strip()
    started = utc_now()
    selection, imap = selection_for(map_dir, head)
    status = run_selected(selection)
    status_file = map_dir / "status.json"
    map_status = json.loads(status_file.read_text()) if status_file.is_file() else {}
    attestation = {
        "format": 1,
        "head": head,
        "tree": git("rev-parse", "HEAD^{tree}").strip(),
        "map_commit": imap.commit if imap is not None else "0" * 40,
        "map_run": map_status.get("run") if isinstance(map_status, dict) else None,
        "selection": selection_json(selection),
        "seconds": round((utc_now() - started).total_seconds(), 1),
    }
    write_json(out_dir / "attestation.json", attestation)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "results.tsv").write_text((RESULTS / "test.tsv").read_text())
    selected = "the full suite" if selection.full is not None else f"{len(selection.units)} test(s) and {len(selection.test_files)} test file(s)"
    print(f"land run: {selected}; runner status {status}")
    return status


def command_verify(map_dir: Path, archive_path: Path, head: str, out_dir: Path) -> int:
    """The default branch's check of one run: recomputes the selection for `head` with this checkout's land code
    and the map from fetch-map, reads the run's land-attestation artifact as data, and writes verdict.json
    ({conclusion, problems, attestation}). Exits 0 when it could judge; the verdict carries the conclusion."""
    problems: List[str] = []
    attestation_value: object = None
    try:
        files = archive_files(archive_path.read_bytes(), ATTESTATION_FILES)
        attestation_value = json.loads(files["attestation.json"])
        attestation = land.attestation_from_json(attestation_value)
        results, doubled = land.results_from_tsv(files["results.tsv"].decode("utf-8"))
        expected, imap = selection_for(map_dir, head)
        if imap is None:
            problems.append(f"no usable impact map: {expected.full}")
        else:
            existing = frozenset(path for path in tree_blobs(head))
            tree = git("rev-parse", f"{head}^{{tree}}").strip()
            problems += land.verify(expected, imap, attestation, results, doubled, head, tree, existing)
    except (LandError, land.MapError, ValueError, UnicodeDecodeError, zipfile.BadZipFile, OSError) as error:
        problems.append(f"the run's land-attestation cannot be read: {error}")
    verdict = {
        "conclusion": "success" if not problems else "failure",
        "problems": problems,
        "attestation": attestation_value if isinstance(attestation_value, dict) else None,
    }
    write_json(out_dir / "verdict.json", verdict)
    print("\n".join(problems) if problems else "land: the run proves the default branch's selection")
    return 0


def recorded_selection(text: str) -> Optional[Selection]:
    """The selection a land-<lang> check recorded in its output text (land-verify.yml writes the attestation's
    selection there), or None when the text holds none."""
    try:
        value = json.loads(text)
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    full, units, files = value.get("full"), value.get("units"), value.get("test_files")
    if full is not None and not isinstance(full, str):
        return None
    if not isinstance(units, list) or not isinstance(files, list):
        return None
    return Selection(full=full, units={str(u): () for u in units}, test_files=tuple(str(f) for f in files))


def merged_selection(api: str, repository: str, token: str, commit: str, check: str) -> Optional[Selection]:
    """The selection the land check of the PR that `commit` merged recorded on that PR's head, or None."""
    pulls = json.loads(api_get(f"{api}/repos/{repository}/commits/{commit}/pulls", token))
    heads = [str(pr["head"]["sha"]) for pr in pulls if isinstance(pr, dict) and pr.get("merged_at") and isinstance(pr.get("head"), dict)] if isinstance(pulls, list) else []
    for head in heads:
        runs = api_json(f"{api}/repos/{repository}/commits/{head}/check-runs?check_name={check}&per_page=100", token).get("check_runs")
        done = [run for run in (runs if isinstance(runs, list) else []) if isinstance(run, dict) and run.get("status") == "completed"]
        if done:
            newest = max(done, key=lambda run: (str(run.get("completed_at")), int(str(run.get("id") or 0))))
            output = newest.get("output")
            text = output.get("text") if isinstance(output, dict) else None
            if isinstance(text, str):
                return recorded_selection(text)
    return None


def command_misses(default_branch: str, map_file: Path, results_file: Path, out_dir: Path) -> int:
    """After a red map run on the default branch (land-map.yml): which changes merged since the last green map may
    have let a now-failing test through (land.misses). Writes misses.json and misses.md; exits 0 when it could
    judge, whatever it found."""
    token = os.environ.get("GITHUB_TOKEN", "")
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    if not token or not repository:
        raise LandError("misses needs GITHUB_TOKEN and GITHUB_REPOSITORY (it runs in GitHub Actions)")
    imap = land.map_from_json(json.loads(map_file.read_text()))
    results, _ = land.results_from_tsv(results_file.read_text())
    failing = frozenset(unit for unit, status in results.items() if status in ("failed", "error"))
    branch = urllib.parse.quote(default_branch, safe="")
    runs = runs_of(api_json(f"{api}/repos/{repository}/actions/workflows/land-map.yml/runs?branch={branch}&per_page=30", token))
    previous, _ = newest_map_run(runs, default_branch)
    since = str(previous.get("head_sha")) if previous is not None else ""
    head = git("rev-parse", "HEAD").strip()
    span = f"{since}..{head}" if since else head
    commits = git("rev-list", "--first-parent", "--max-count=100", span).split()
    check = "land-" + str(imap.tools.get("language", "python"))
    merged = [
        land.MergedChange(
            commit=commit,
            changed=frozenset(path for path in git("diff-tree", "--no-commit-id", "--name-only", "-r", "-m", "--first-parent", commit).split("\n") if path),
            selection=merged_selection(api, repository, token, commit, check),
        )
        for commit in commits
    ]
    found = land.misses(failing, imap, merged)
    write_json(out_dir / "misses.json", {
        "since": since or None,
        "failing": sorted(failing),
        "misses": [{"commit": m.commit, "test": m.test, "unknown": m.unknown} for m in found],
    })
    lines = [f"### land: the full suite failed on the default branch ({len(failing)} test(s))", ""]
    sure = [m for m in found if not m.unknown]
    unsure = [m for m in found if m.unknown]
    lines.append(f"{len(sure)} miss(es): a merged change left out a test it touched, which now fails.")
    lines += [f"- `{m.commit[:12]}` left out `{m.test}`" for m in sure]
    if unsure:
        lines += ["", f"{len(unsure)} change(s) touched a failing test and have no land record (merged without land's check):"]
        lines += [f"- `{m.commit[:12]}` and `{m.test}`" for m in unsure]
    if failing and not found:
        lines += ["", "No merged change left out a failing test it touched: an interaction between changes, a flaky test, or a dependency the map cannot see."]
    lines += ["", "Every PR runs the full suite until the map run passes again."]
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "misses.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    return 0


def main(argv: Sequence[str]) -> int:
    commands = {"map": 1, "fetch-map": 2, "fetch-attestation": 3, "select": 2, "shadow": 4, "run": 2, "verify": 4, "misses": 4}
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
        if argv[0] == "misses":
            return command_misses(argv[1], Path(argv[2]), Path(argv[3]), Path(argv[4]))
        if argv[0] == "fetch-attestation":
            return command_fetch_attestation(argv[1], argv[2], Path(argv[3]))
        if argv[0] == "run":
            return command_run(Path(argv[1]), Path(argv[2]))
        if argv[0] == "verify":
            return command_verify(Path(argv[1]), Path(argv[2]), argv[3], Path(argv[4]))
        return command_shadow(Path(argv[1]), argv[2], Path(argv[3]), Path(argv[4]))
    except (LandError, AdapterError, land.MapError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
