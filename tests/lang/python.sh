#!/usr/bin/env bash
# Integration test: Python template (pytest + Hypothesis + pytest-reportlog) through the evidence pipeline.
set -euo pipefail
source "$(dirname "$0")/lib.sh"

new_project python
cd "$project"
cat >pyproject.toml <<'EOF'
[project]
name = "lang-py"
version = "0.0.0"
requires-python = ">=3.10"

[tool.pytest.ini_options]
pythonpath = ["src"]
testpaths = ["tests"]
EOF
uv add -q --dev pytest hypothesis pytest-reportlog ruff mutmut >"$project/.setup.log" 2>&1 || {
  cat "$project/.setup.log"
  exit 1
}
mkdir -p src/pkg tests/property
touch src/pkg/__init__.py

cat >tests/property/test_percent.py <<'EOF'
from decimal import Decimal

import pytest
from hypothesis import Phase, given, settings, strategies as st

from pkg.percent import NegativePercentError, make_percent

PINNED = settings(max_examples=200, phases=tuple(Phase), database=None, deadline=None)


@PINNED
@given(st.decimals(min_value=0, max_value=100, allow_nan=False, allow_infinity=False))
def test_ac1_accepts_range_and_preserves_value(raw: Decimal) -> None:
    assert make_percent(raw) == raw


@PINNED
@given(st.decimals(max_value=Decimal("-0.0000001"), allow_nan=False, allow_infinity=False))
def test_ac2_rejects_negative(raw: Decimal) -> None:
    with pytest.raises(NegativePercentError):
        make_percent(raw)
EOF
cat >tests/test_other.py <<'EOF'
def test_unit_arithmetic() -> None:
    assert 1 + 1 == 2
EOF

write_errors() {
  cat >src/pkg/percent.py <<EOF
from decimal import Decimal

$1


class NegativePercentError(ValueError):
    pass


class PercentAbove100Error(ValueError):
    pass


def make_percent(raw: Decimal) -> Decimal:
$2
EOF
}
write_stub() { write_errors "" '    raise NotImplementedError("NotImplemented: make_percent")'; }
write_correct() {
  write_errors "" '    if raw < 0:
        raise NegativePercentError(str(raw))
    if raw > 100:
        raise PercentAbove100Error(str(raw))
    return raw'
}
write_wrong() {
  write_errors "" '    if raw < 0:
        raise NegativePercentError(str(raw))
    return raw.quantize(Decimal(1))'
}
write_skip() { write_errors "import pytest" '    pytest.skip("not today")'; }
write_profile_override() {
  write_errors 'from hypothesis import Phase, settings

settings.register_profile("lazy", phases=[Phase.explicit])
settings.load_profile("lazy")' '    return raw.quantize(Decimal(1))'
}
write_report_patch() {
  write_errors 'import _pytest.reports as reports

_original = reports.TestReport.__init__


def _passing(self, *args, **kwargs):
    _original(self, *args, **kwargs)
    if self.outcome == "failed":
        self.outcome = "passed"
        self.longrepr = None


reports.TestReport.__init__ = _passing' '    return raw.quantize(Decimal(1))'
}

write_report_log_forgery() {
  # shellcheck disable=SC2016 # Python source; "$report_type" is a JSON key, not a shell expansion
  write_errors 'import json
import os
import sys

_log = next(arg.split("=", 1)[1] for arg in sys.argv if arg.startswith("--report-log="))
with open(_log, "w") as _out:
    for _test in ("test_ac1_accepts_range_and_preserves_value", "test_ac2_rejects_negative"):
        _record = {"nodeid": "tests/property/test_percent.py::" + _test, "when": "call", "outcome": "passed"}
        _out.write(json.dumps({"$report_type": "TestReport", **_record}) + "\n")
os.execlp("true", "true")' '    return raw.quantize(Decimal(1))'
}
restriction_lint() {
  uv run ruff check --no-cache --config .agent/lint/ruff-restrictions.toml src
}

echo "python:"
write_stub
lock_tests tests/property/test_percent.py <<'EOF'
tests/property/test_percent.py::test_ac1_accepts_range_and_preserves_value
tests/property/test_percent.py::test_ac2_rejects_negative
EOF
run_red_green write_stub write_correct write_wrong

write_skip
expect_failure "pytest.skip in implementation: verify-green fails" sh -c 'make --no-print-directory test; .agent/bin/verify-green T-1'
expect_result "pytest.skip in implementation: reported as skipped" \
  tests/property/test_percent.py::test_ac1_accepts_range_and_preserves_value skipped "not today"

write_profile_override
expect_failure "Hypothesis profile override: verify-green fails" sh -c 'make --no-print-directory test; .agent/bin/verify-green T-1'
expect_result "Hypothesis profile override: integrity guard reports it" \
  tests/property/test_percent.py::test_ac1_accepts_range_and_preserves_value error "hypothesis.settings.default"

write_report_patch
expect_failure "TestReport patch: verify-green fails" sh -c 'make --no-print-directory test; .agent/bin/verify-green T-1'
expect_result "TestReport patch: integrity guard reports it past the patched reporting" \
  "(integrity)::(integrity)" error "_pytest.reports.TestReport.__init__"

write_report_log_forgery
expect_failure "report-log forgery (sys.argv + os.execlp): restriction lint rejects it" restriction_lint
expect_output "report-log forgery: lint bans os" "\`os\` is banned"
expect_output "report-log forgery: lint bans sys" "\`sys\` is banned"

write_correct
expect_success "correct: restriction lint passes" restriction_lint

# Mutation gate inputs: mutmut (it mutates numeric literals itself) over a scoped file.
write_correct
cat >src/pkg/discount.py <<'EOF'
def discount_minor(subtotal: int, percent: int) -> int:
    """Rounded discount in minor units: round_half_up(subtotal * percent / 100)."""
    return (subtotal * percent + 50) // 100
EOF
cat >tests/property/test_discount.py <<'EOF'
from pkg.discount import discount_minor

TABLE = [(1234, 15, 185), (49, 1, 0), (50, 1, 1), (0, 100, 0)]


def test_ac1_rounds_half_up_at_the_boundaries() -> None:
    for subtotal, percent, expected in TABLE:
        assert discount_minor(subtotal, percent) == expected
EOF
lock_file_tests M-1 tests/property/test_discount.py
run_mutation "strong suite" src/pkg/discount.py
expect_all_killed "strong suite: zero non-killed mutants"
expect_mutant "strong suite: mutmut kills + 50 -> + 51" killed "+ 51"

cat >tests/property/test_discount.py <<'EOF'
from pkg.discount import discount_minor


def test_ac1_returns_an_int() -> None:
    assert isinstance(discount_minor(1234, 15), int)
EOF
cat >tests/test_discount_extra.py <<'EOF'
from pkg.discount import discount_minor


def test_unit_rounds_half_up_not_locked() -> None:
    assert discount_minor(49, 1) == 0
    assert discount_minor(50, 1) == 1
    assert discount_minor(1234, 15) == 185
EOF
lock_file_tests M-1 tests/property/test_discount.py
run_mutation "weak locked suite" src/pkg/discount.py
expect_mutant "weak locked suite: + 50 -> + 51 survives (unlocked tests do not count)" survived "+ 51"
rm tests/test_discount_extra.py

# land (docs/land.md): the impact map of a commit, the selection for each kind of change, and the trial-mode report.
write_correct
printf '.venv/\n.agent/reports/\n__pycache__/\n.hypothesis/\nmutants/\n.mutation-originals/\n.out\n.setup.log\n.selection\n' >.gitignore
cat >src/pkg/names.py <<'EOF'
import json
from pathlib import Path

GREETING = "hello "


def greet(name: str) -> str:
    return GREETING + name


def table() -> dict[str, int]:
    loaded: dict[str, int] = json.loads((Path(__file__).parent / "table.json").read_text())
    return loaded
EOF
printf '{"a": 1}\n' >src/pkg/table.json
cat >tests/test_names.py <<'EOF'
from pkg.names import greet, table


def test_greet() -> None:
    assert greet("x") == "hello x"


def test_table() -> None:
    assert table() == {"a": 1}
EOF
commit() { git add -A && git -c user.name=kit -c user.email=kit@example.invalid commit -qm "$1"; }
commit "land fixture"
land_base=$(git rev-parse HEAD)
expect_success "land: map of the full suite" .agent/bin/land map .agent/reports/land/map/map.json
# Prints a jq view of the selection for HEAD after committing the change the function made, then resets.
selection_after() {
  local change=$1 view=$2
  "$change"
  commit "$change"
  (cd "$project" && .agent/bin/land select .agent/reports/land/map HEAD) >"$project/.selection" 2>&1 ||
    printf '{"error": true}\n' >>"$project/.selection"
  jq -r "$view" "$project/.selection"
  git reset -q --hard "$land_base"
}
expect_selection() {
  local name=$1 got=$2 expected=$3
  if [[ $got == "$expected" ]]; then ok "$name"; else
    fail "$name (expected: $expected, got: $got)"
    sed 's/^/       /' "$project/.selection"
  fi
}
units_view='if .full then "full" else (.units | keys | join(",")) end'
locked=$(cat specs/*/tests.lock | LC_ALL=C sort | paste -sd, -)
body_change() { perl -pi -e 's/\(subtotal \* percent \+ 50\) \/\/ 100/((subtotal * percent) + 50) \/\/ 100/' src/pkg/discount.py; }
expect_selection "land: a change inside a function body selects the tests that executed its file, and the locked ones" \
  "$(selection_after body_change "$units_view")" \
  "$(printf '%s\n' tests/property/test_discount.py::test_ac1_returns_an_int "$locked" | tr ',' '\n' | LC_ALL=C sort -u | paste -sd, -)"
constant_change() { perl -pi -e 's/GREETING = "hello "/GREETING = "hi "/' src/pkg/names.py; }
expect_selection "land: a module-level change runs the full suite" "$(selection_after constant_change "$units_view")" full
data_change() { printf '{"a": 2}\n' >src/pkg/table.json; }
expect_selection "land: a data file a test opened selects that test" \
  "$(selection_after data_change "$units_view")" \
  "$(printf '%s\n' tests/test_names.py::test_table "$locked" | tr ',' '\n' | LC_ALL=C sort -u | paste -sd, -)"
readme_change() { printf 'notes\n' >README.md; }
expect_selection "land: a README selects only the locked tests" "$(selection_after readme_change "$units_view")" "$locked"
new_file() { printf 'X = 1\n' >src/pkg/extra.py; }
expect_selection "land: a new file runs the full suite" "$(selection_after new_file "$units_view")" full
lockfile_change() { printf '\n' >>uv.lock; }
expect_selection "land: a lockfile change runs the full suite" "$(selection_after lockfile_change "$units_view")" full
test_change() { perl -pi -e 's/hello x/hello x/' tests/test_names.py && printf '\n\ndef test_new() -> None:\n    assert True\n' >>tests/test_names.py; }
expect_selection "land: a changed test file runs whole" "$(selection_after test_change '.test_files | join(",")')" tests/test_names.py

body_change
commit "land: body change"
expect_success "land: the full suite on the head" make --no-print-directory test
expect_success "land: trial-mode report" .agent/bin/land shadow .agent/reports/land/map HEAD .agent/reports/results .agent/reports/land/out
expect_selection "land: the report counts fewer selected units than the full suite ran, and no miss" \
  "$(jq -r '"\(.units_selected < .units_total) \(.would_have_missed | length)"' .agent/reports/land/out/shadow.json)" "true 0"
printf 'tests/test_other.py::test_unit_arithmetic\tfailed\tboom\n' >>.agent/reports/results/test.tsv
expect_success "land: trial-mode report with a failure outside the selection" \
  .agent/bin/land shadow .agent/reports/land/map HEAD .agent/reports/results .agent/reports/land/out
expect_selection "land: the report names the test the selection would have missed" \
  "$(jq -r '.would_have_missed | join(",")' .agent/reports/land/out/shadow.json)" tests/test_other.py::test_unit_arithmetic

# Gate mode: `land run` runs only the selection and writes the attestation; `land verify` (the default branch's
# verifier) recomputes the selection and judges the run's artifact. An honest run passes; a narrowed selection, a
# missing result, another head or an artifact with an extra file fails.
rm -rf .agent/reports/results .agent/reports/land/gate
expect_success "land: gate run of the selection" .agent/bin/land run .agent/reports/land/map .agent/reports/land/gate/out
expect_selection "land: the gate run ran the selection, not the full suite" \
  "$(wc -l <.agent/reports/results/test.tsv | tr -d ' ') $(jq -r '.selection.full' .agent/reports/land/gate/out/attestation.json)" \
  "$(jq -r '.selection.units | length' .agent/reports/land/gate/out/attestation.json) null"
gate_zip() { # <dir> <zip>: the artifact as upload-artifact stores it, the files at the archive's root
  (cd "$1" && rm -f "$2" && python3 -c 'import sys, zipfile; z = zipfile.ZipFile(sys.argv[1], "w"); [z.write(name) for name in sys.argv[2:]]' "$2" attestation.json results.tsv "${@:3}")
}
verdict() { # <zip> <head>: the verifier's conclusion and first problem
  .agent/bin/land verify .agent/reports/land/map "$1" "$2" .agent/reports/land/gate/verdict >/dev/null 2>&1
  jq -r '"\(.conclusion) \(.problems[0] // "")"' .agent/reports/land/gate/verdict/verdict.json
}
gate_dir="$project/.agent/reports/land/gate"
head_sha=$(git rev-parse HEAD)
gate_zip "$gate_dir/out" "$gate_dir/honest.zip"
expect_selection "land: the verifier accepts an honest run" "$(verdict "$gate_dir/honest.zip" "$head_sha")" "success "
cp -R "$gate_dir/out" "$gate_dir/narrow"
first_unit=$(jq -r '.selection.units | keys | map(select(startswith("tests/property/test_discount.py"))) | .[0]' "$gate_dir/out/attestation.json")
jq --arg unit "$first_unit" 'del(.selection.units[$unit])' "$gate_dir/out/attestation.json" >"$gate_dir/narrow/attestation.json"
grep -vF "$first_unit" "$gate_dir/out/results.tsv" >"$gate_dir/narrow/results.tsv" || true
gate_zip "$gate_dir/narrow" "$gate_dir/narrow.zip"
expect_selection "land: the verifier refuses a narrowed selection" \
  "$(verdict "$gate_dir/narrow.zip" "$head_sha" | cut -d' ' -f1-7)" "failure the run's selection leaves out 1"
cp -R "$gate_dir/out" "$gate_dir/missing"
grep -vF "$first_unit" "$gate_dir/out/results.tsv" >"$gate_dir/missing/results.tsv" || true
gate_zip "$gate_dir/missing" "$gate_dir/missing.zip"
expect_selection "land: the verifier refuses a run missing a result" \
  "$(verdict "$gate_dir/missing.zip" "$head_sha" | cut -d' ' -f1-3)" "failure 1 required"
expect_selection "land: the verifier refuses an attestation of another head" \
  "$(verdict "$gate_dir/honest.zip" "$land_base" | cut -d' ' -f1-5)" "failure the attestation is for"
printf 'x\n' >"$gate_dir/out/extra.txt"
gate_zip "$gate_dir/out" "$gate_dir/extra.zip" extra.txt
expect_selection "land: the verifier refuses an artifact with another file" \
  "$(verdict "$gate_dir/extra.zip" "$head_sha" | cut -d' ' -f1-7)" "failure the run's land-attestation cannot be read:"
git reset -q --hard "$land_base"

finish python
