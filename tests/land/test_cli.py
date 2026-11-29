"""The trust-relevant parts of land's commands: which nightly run supplies the map, and how its artifact is read."""

from __future__ import annotations

import io
import stat
import zipfile
from typing import Dict, List, Tuple

import pytest

import cli
import lang_python

BRANCH = "main"


def run(run_id: int, created: str, conclusion: str, **overrides: str) -> Dict[str, object]:
    fields: Dict[str, object] = {
        "id": run_id,
        "run_number": run_id,
        "created_at": created,
        "status": "completed",
        "conclusion": conclusion,
        "path": cli.MAP_WORKFLOW,
        "head_branch": BRANCH,
        "event": "schedule",
        "html_url": f"https://example.invalid/runs/{run_id}",
    }
    fields.update(overrides)
    return fields


def test_the_newest_successful_default_branch_run_supplies_the_map() -> None:
    chosen, problem = cli.newest_map_run([run(1, "2026-11-27", "success"), run(2, "2026-11-28", "success")], BRANCH)
    assert chosen is not None and chosen["id"] == 2 and problem is None


@pytest.mark.parametrize(
    "override",
    [
        {"head_branch": "feat/x"},
        {"path": ".github/workflows/checks-python.yml"},
        {"event": "workflow_run"},
        {"event": "pull_request"},
    ],
)
def test_runs_of_other_code_never_supply_the_map(override: Dict[str, str]) -> None:
    chosen, _ = cli.newest_map_run([run(1, "2026-11-27", "success"), run(2, "2026-11-28", "success", **override)], BRANCH)
    assert chosen is not None and chosen["id"] == 1


@pytest.mark.parametrize("conclusion", ["failure", "timed_out"])
def test_a_newest_run_that_did_not_succeed_is_a_problem(conclusion: str) -> None:
    chosen, problem = cli.newest_map_run([run(1, "2026-11-27", "success"), run(2, "2026-11-28", conclusion)], BRANCH)
    assert chosen is not None and problem is not None and conclusion in problem


def test_no_successful_run_gives_no_map() -> None:
    assert cli.newest_map_run([run(1, "2026-11-27", "failure")], BRANCH)[0] is None


def archive(entries: List[Tuple[str, bytes, int]]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        for name, data, mode in entries:
            info = zipfile.ZipInfo(name)
            info.external_attr = mode << 16
            bundle.writestr(info, data)
    return buffer.getvalue()


REGULAR = stat.S_IFREG | 0o644


def test_the_artifact_holding_only_map_json_is_read() -> None:
    assert cli.map_from_archive(archive([("map.json", b'{"format": 1}', REGULAR)])) == {"format": 1}


@pytest.mark.parametrize(
    "entries",
    [
        [("map.json", b"{}", REGULAR), ("extra.txt", b"x", REGULAR)],
        [("../map.json", b"{}", REGULAR)],
        [(".agent/bin/land", b"#!/bin/sh", REGULAR)],
        [("map.json", b"/etc/passwd", stat.S_IFLNK | 0o777)],
        [("map.json", b"[]", REGULAR)],
    ],
)
def test_any_other_artifact_is_refused(entries: List[Tuple[str, bytes, int]]) -> None:
    with pytest.raises(cli.LandError):
        cli.map_from_archive(archive(entries))


def test_a_cancelled_newer_run_is_skipped() -> None:
    chosen, problem = cli.newest_map_run([run(1, "2026-11-27", "success"), run(2, "2026-11-28", "cancelled")], BRANCH)
    assert chosen is not None and chosen["id"] == 1 and problem is None


def test_a_push_to_the_default_branch_supplies_the_map() -> None:
    chosen, _ = cli.newest_map_run([run(1, "2026-11-27", "success"), run(2, "2026-11-28", "success", event="push")], BRANCH)
    assert chosen is not None and chosen["id"] == 2


def test_the_attestation_artifact_holds_exactly_its_two_files() -> None:
    good = archive([("attestation.json", b"{}", REGULAR), ("results.tsv", b"", REGULAR)])
    assert set(cli.archive_files(good, cli.ATTESTATION_FILES)) == {"attestation.json", "results.tsv"}
    for entries in (
        [("attestation.json", b"{}", REGULAR)],
        [("attestation.json", b"{}", REGULAR), ("results.tsv", b"", REGULAR), ("extra", b"", REGULAR)],
        [("attestation.json", b"{}", REGULAR), ("results.tsv", b"x", stat.S_IFLNK | 0o777)],
    ):
        with pytest.raises(cli.LandError):
            cli.archive_files(archive(entries), cli.ATTESTATION_FILES)


def test_kit_test_ids_become_pytest_node_ids() -> None:
    assert lang_python.node_id("tests/test_a.py::TestCart > test_total[1-2]") == "tests/test_a.py::TestCart::test_total[1-2]"


def test_a_land_check_records_its_selection_for_the_miss_report() -> None:
    selection = cli.recorded_selection('{"full": null, "units": ["tests/a.py::t"], "test_files": ["tests/b.py"]}')
    assert selection is not None and selection.full is None
    assert list(selection.units) == ["tests/a.py::t"] and selection.test_files == ("tests/b.py",)
    assert cli.recorded_selection('{"full": "uv.lock changed", "units": [], "test_files": []}').full == "uv.lock changed"
    for broken in ("", "not json", "[]", '{"full": 1, "units": [], "test_files": []}', '{"full": null}'):
        assert cli.recorded_selection(broken) is None
