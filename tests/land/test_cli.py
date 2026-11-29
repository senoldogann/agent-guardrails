"""The trust-relevant parts of land's commands: which nightly run supplies the map, and how its artifact is read."""

from __future__ import annotations

import io
import stat
import zipfile
from typing import Dict, List, Tuple

import pytest

import cli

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
        {"path": ".github/workflows/land-map.yml"},
        {"event": "push"},
        {"event": "pull_request"},
    ],
)
def test_runs_of_other_code_never_supply_the_map(override: Dict[str, str]) -> None:
    chosen, _ = cli.newest_map_run([run(1, "2026-11-27", "success"), run(2, "2026-11-28", "success", **override)], BRANCH)
    assert chosen is not None and chosen["id"] == 1


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out"])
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
