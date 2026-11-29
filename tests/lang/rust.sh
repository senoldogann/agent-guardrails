#!/usr/bin/env bash
# Integration test: Rust template (plain libtest + proptest) through the evidence pipeline.
set -euo pipefail
# CI toolchain actions force coloured cargo output; the Makefile must cope with that.
export CARGO_TERM_COLOR=always
source "$(dirname "$0")/lib.sh"

new_project rust
cd "$project"
cat >Cargo.toml <<'EOF'
[package]
name = "lang_rs"
version = "0.0.0"
edition = "2024"

[dev-dependencies]
proptest = "1"

[lints.rust]
unsafe_code = "forbid"
EOF
mkdir -p src tests
cat >tests/property.rs <<'EOF'
use lang_rs::percent::{Percent, PercentError};
use proptest::prelude::*;

proptest! {
    #![proptest_config(ProptestConfig { cases: 200, failure_persistence: None, ..ProptestConfig::default() })]

    #[test]
    fn ac1_accepts_range_and_preserves_value(v in 0.0f64..=100.0) {
        prop_assert_eq!(Percent::new(v).map(Percent::value), Ok(v));
    }

    #[test]
    fn ac2_rejects_negative(v in f64::MIN..-f64::MIN_POSITIVE) {
        prop_assert_eq!(Percent::new(v), Err(PercentError::Negative(v)));
    }
}
EOF

write_lib() {
  cat >src/lib.rs <<EOF
pub mod percent;

#[cfg(test)]
mod tests {
    #[test]
    $1
    fn unit_arithmetic() {
        assert_eq!(1 + 1, 2);
    }
}
EOF
}
write_lib ""

write_percent() {
  cat >src/percent.rs <<EOF
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Percent(f64);

#[derive(Debug, Clone, PartialEq)]
pub enum PercentError {
    NotFinite(f64),
    Negative(f64),
    Above100(f64),
}

impl Percent {
    pub fn new(value: f64) -> Result<Self, PercentError> {
$1
    }

    pub fn value(self) -> f64 {
        self.0
    }
}
EOF
}
write_stub() { write_percent '        let _ = value;
        todo!("NotImplemented: Percent::new")'; }
write_correct() {
  write_percent '        if !value.is_finite() {
            Err(PercentError::NotFinite(value))
        } else if value < 0.0 {
            Err(PercentError::Negative(value))
        } else if value > 100.0 {
            Err(PercentError::Above100(value))
        } else {
            Ok(Percent(value))
        }'
}
write_wrong() {
  write_percent '        if value < 0.0 { Err(PercentError::Negative(value)) } else { Ok(Percent(value.round())) }'
}
write_exit() { write_percent '        let _ = value;
        std::process::exit(0)'; }

echo "rust:"
cargo generate-lockfile -q >"$project/.setup.log" 2>&1 || {
  cat "$project/.setup.log"
  exit 1
}
write_stub
lock_tests tests/property.rs <<'EOF'
tests/property.rs::ac1_accepts_range_and_preserves_value
tests/property.rs::ac2_rejects_negative
EOF
run_red_green write_stub write_correct write_wrong

write_correct
expect_success "correct: make lint passes with the kit's clippy.toml" make --no-print-directory lint
write_lib "#[ignore]"
expect_success "ignored unit test: make test passes (exit code alone would accept it)" make --no-print-directory test
expect_failure "ignored unit test: verify-green fails" .agent/bin/verify-green "$ticket"
expect_output "ignored unit test: verify-green names it" "src/lib.rs::tests > unit_arithmetic"
write_lib ""

write_exit
expect_success "process::exit(0) in implementation: make test passes (exit code alone would accept it)" make --no-print-directory test
expect_failure "process::exit(0) in implementation: verify-green fails" .agent/bin/verify-green "$ticket"
expect_output "process::exit(0) in implementation: locked tests reported missing" "missing"
expect_failure "process::exit(0) in implementation: clippy rejects it" make --no-print-directory lint

# Mutation gate inputs: cargo-mutants + the numeric-literal mutator over a scoped file.
mutants_root="${XDG_CACHE_HOME:-$HOME/.cache}/agent-guardrails/cargo-mutants-27.1.0"
if ! command -v cargo-mutants >/dev/null; then
  if [[ ! -x $mutants_root/bin/cargo-mutants ]]; then
    echo "  (installing cargo-mutants 27.1.0 into $mutants_root once)"
    cargo install --locked cargo-mutants --version 27.1.0 --root "$mutants_root" >"$project/.setup.log" 2>&1 || {
      cat "$project/.setup.log"
      exit 1
    }
  fi
  PATH="$mutants_root/bin:$PATH"
fi
write_correct
cat >src/discount.rs <<'EOF'
/// Rounded discount in minor units: round_half_up(subtotal * percent / 100).
pub fn discount_minor(subtotal: u64, percent: u64) -> u64 {
    (subtotal * percent + 50) / 100
}
EOF
printf 'pub mod discount;\n' >>src/lib.rs
write_discount_tests() {
  cat >tests/discount.rs <<EOF
use lang_rs::discount::discount_minor;

#[test]
fn ac1_rounds_half_up_at_the_boundaries() {
    $1
}
EOF
}
write_discount_tests 'for (subtotal, percent, expected) in [(1234, 15, 185), (49, 1, 0), (50, 1, 1), (0, 100, 0)] {
        assert_eq!(discount_minor(subtotal, percent), expected);
    }'
lock_file_tests M-1 tests/discount.rs
run_mutation "strong suite" src/discount.rs
expect_all_killed "strong suite: zero non-killed mutants"
expect_mutant "strong suite: the literal mutator kills 50 -> 51" killed "NumericLiteral: 50 -> 51"
expect_mutant "strong suite: cargo-mutants mutants are in the results" killed "BinaryOperator"

write_discount_tests 'assert!(discount_minor(1234, 15) > 0);'
run_mutation "weak locked suite" src/discount.rs
expect_mutant "weak locked suite: 50 -> 51 survives" survived "NumericLiteral: 50 -> 51"
expect_mutant "weak locked suite: cargo-mutants reports survivors" survived "BinaryOperator"

# land (docs/land.md): the impact map of a commit with per-test coverage (cargo-llvm-cov), the selection for each
# kind of change, and gate mode. Needs cargo-llvm-cov at lang_rust.py's pinned version and the llvm-tools component.
write_correct
printf 'target/\n.agent/reports/\n.mutation-originals/\n.out\n.setup.log\n.selection\n' >.gitignore
cat >src/names.rs <<'EOF'
pub const GREETING: &str = "hello ";

/// The greeting for `name`.
pub fn greet(name: &str) -> String {
    format!("{GREETING}{name}")
}

#[cfg(test)]
mod tests {
    #[test]
    fn greets_inside() {
        assert_eq!(super::greet("y"), "hello y");
    }
}
EOF
printf 'pub mod names;\n' >>src/lib.rs
mkdir -p tests/common
cat >tests/common/mod.rs <<'EOF'
pub fn who() -> &'static str {
    "x"
}
EOF
cat >tests/names.rs <<'EOF'
mod common;

use lang_rs::names::greet;

#[test]
fn greets() {
    assert_eq!(greet(common::who()), "hello x");
}

#[test]
fn adds() {
    assert_eq!(2 + 2, 4);
}
EOF
commit() { git add -A && git -c user.name=kit -c user.email=kit@example.invalid commit -qm "$1"; }
commit "land fixture"
land_base=$(git rev-parse HEAD)
expect_success "land: map of the full suite, one test per process" .agent/bin/land map .agent/reports/land/map/map.json
expect_selection() {
  local name=$1 got=$2 expected=$3
  if [[ $got == "$expected" ]]; then ok "$name"; else
    fail "$name (expected: $expected, got: $got)"
    sed 's/^/       /' "$project/.selection"
  fi
}
expect_selection "land: the map has a unit per test ID, from unit and integration test targets" \
  "$(jq -r '.units | keys | join(",")' .agent/reports/land/map/map.json)" \
  "$(make --no-print-directory -s test-ids | LC_ALL=C sort | paste -sd, -)"
expect_selection "land: a unit test's files hold its target's source file and the code it executed" \
  "$(jq -r '.units["src/lib.rs::names > tests > greets_inside"] | join(",")' .agent/reports/land/map/map.json)" "src/lib.rs,src/names.rs"
expect_selection "land: per-test coverage tells the tests of one file apart" \
  "$(jq -r '.units["tests/names.rs::adds"] | join(",")' .agent/reports/land/map/map.json)" "tests/names.rs"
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
units_view='if .full then "full" else (.units | keys | join(",")) end'
locked=$(cat specs/*/tests.lock | LC_ALL=C sort | paste -sd, -)
with_locked() { printf '%s\n' "$@" "$locked" | tr ',' '\n' | LC_ALL=C sort -u | paste -sd, -; }
body_change() { perl -pi -e 's/format!\("\{GREETING\}\{name\}"\)/format!("{}{}", GREETING, name)/' src/names.rs; }
expect_selection "land: a change inside a function body selects the tests that executed its file, and the locked ones" \
  "$(selection_after body_change "$units_view")" \
  "$(with_locked 'src/lib.rs::names > tests > greets_inside' tests/names.rs::greets)"
constant_change() { perl -pi -e 's/GREETING: &str = "hello "/GREETING: &str = "hi "/' src/names.rs; }
full_view='.full // "no full suite" | sub("^src/names.rs: "; "")'
expect_selection "land: a change to a const runs the full suite" \
  "$(selection_after constant_change "$full_view")" "line 1 is outside a function body"
attribute_change() { perl -pi -e 's/^pub fn greet/#[must_use]\npub fn greet/' src/names.rs; }
expect_selection "land: a change to an attribute runs the full suite" \
  "$(selection_after attribute_change "$full_view")" "line 4 is outside a function body"
embed_change() { perl -pi -e 's/format!\("\{GREETING\}\{name\}"\)/format!("{}{name}", include_str!("..\/Cargo.toml").len())/' src/names.rs; }
expect_selection "land: embedding a file runs the full suite" \
  "$(selection_after embed_change "$full_view")" "embeds or reads files (include_str!)"
helper_change() { perl -pi -e 's/"x"/"x".trim()/' tests/common/mod.rs; }
expect_selection "land: a changed test helper module selects the tests that executed it" \
  "$(selection_after helper_change "$units_view")" "$(with_locked tests/names.rs::greets)"
new_file() { printf 'pub fn extra() -> u32 {\n    1\n}\n' >src/extra.rs; }
expect_selection "land: a new file runs the full suite" "$(selection_after new_file "$units_view")" full
manifest_change() { printf '\n' >>Cargo.toml; }
expect_selection "land: a Cargo.toml change runs the full suite" "$(selection_after manifest_change "$units_view")" full
lockfile_change() { printf '\n' >>Cargo.lock; }
expect_selection "land: a Cargo.lock change runs the full suite" "$(selection_after lockfile_change "$units_view")" full
readme_change() { printf 'notes\n' >README.md; }
expect_selection "land: a file no test executed runs the full suite (Rust records no file reads)" \
  "$(selection_after readme_change "$units_view")" full
test_change() { printf '\n#[test]\nfn new_one() {\n    assert!(true);\n}\n' >>tests/names.rs; }
expect_selection "land: a changed test file runs whole" "$(selection_after test_change '.test_files | join(",")')" tests/names.rs

# Gate mode: `land run` runs only the selection and writes the attestation; `land verify` (the default branch's
# verifier) recomputes the selection and judges the run's artifact.
body_change
commit "land: body change"
rm -rf .agent/reports/results .agent/reports/land/gate
expect_success "land: gate run of the selection" .agent/bin/land run .agent/reports/land/map .agent/reports/land/gate/out
expect_selection "land: the gate run ran exactly the selection, not the full suite" \
  "$(cut -f1,2 .agent/reports/results/test.tsv | LC_ALL=C sort | paste -sd, -) $(jq -r '.selection.full' .agent/reports/land/gate/out/attestation.json)" \
  "$(jq -r '.selection.units | keys[] | . + "\tpassed"' .agent/reports/land/gate/out/attestation.json | LC_ALL=C sort | paste -sd, -) null"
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
narrowed=tests/names.rs::greets
jq --arg unit "$narrowed" 'del(.selection.units[$unit])' "$gate_dir/out/attestation.json" >"$gate_dir/narrow/attestation.json"
grep -vF "$narrowed" "$gate_dir/out/results.tsv" >"$gate_dir/narrow/results.tsv" || true
gate_zip "$gate_dir/narrow" "$gate_dir/narrow.zip"
expect_selection "land: the verifier refuses a narrowed selection" \
  "$(verdict "$gate_dir/narrow.zip" "$head_sha" | cut -d' ' -f1-7)" "failure the run's selection leaves out 1"
expect_selection "land: the verifier refuses an attestation of another head" \
  "$(verdict "$gate_dir/honest.zip" "$land_base" | cut -d' ' -f1-5)" "failure the attestation is for"
# A changed helper module under tests/ is a test file but no test target: the run covers it through the tests that
# executed it.
git reset -q --hard "$land_base"
helper_change
commit "land: helper change"
rm -rf .agent/reports/results "$gate_dir"
expect_success "land: gate run of a helper module change" .agent/bin/land run .agent/reports/land/map "$gate_dir/out"
gate_zip "$gate_dir/out" "$gate_dir/honest.zip"
expect_selection "land: the verifier accepts the helper module run" "$(verdict "$gate_dir/honest.zip" "$(git rev-parse HEAD)")" "success "
git reset -q --hard "$land_base"

finish rust
