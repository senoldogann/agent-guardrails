#!/usr/bin/env bash
# Integration test: Swift template (SwiftPM + swift-testing event stream) through the evidence pipeline.
set -euo pipefail
source "$(dirname "$0")/lib.sh"

new_project swift
cd "$project"
cat >Package.swift <<'EOF'
// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "LangSwift",
    targets: [
        .target(name: "Domain"),
        .testTarget(name: "DomainTests", dependencies: ["Domain"]),
    ]
)
EOF
mkdir -p Sources/Domain Tests/DomainTests
cat >Sources/Domain/NotImplemented.swift <<'EOF'
/// Thrown by stubs until the implementation exists.
public struct NotImplemented: Error, CustomStringConvertible {
    public let symbol: String
    public init(_ symbol: String) { self.symbol = symbol }
    public var description: String { "NotImplemented: \(symbol)" }
}
EOF
cat >Tests/DomainTests/PercentPropertyTests.swift <<'EOF'
import Testing
@testable import Domain

@Suite struct PercentPropertyTests {
    @Test("AC-1: accepts [0, 100] and preserves the value", arguments: [0.0, 0.5, 50.0, 99.75, 100.0])
    func ac1AcceptsRangeAndPreservesValue(value: Double) throws {
        #expect(try Percent.make(value).value == value)
    }

    @Test("AC-2: rejects negatives", arguments: [-0.0001, -1.0, -1e300])
    func ac2RejectsNegative(value: Double) {
        #expect(throws: PercentError.negative(value)) { try Percent.make(value) }
    }
}
EOF

write_other_test() {
  cat >Tests/DomainTests/OtherTests.swift <<EOF
import Testing

@Suite struct OtherTests {
    @Test$1 func unitArithmetic() { #expect(1 + 1 == 2) }
}
EOF
}
write_other_test ""

write_percent() {
  cat >Sources/Domain/Percent.swift <<EOF
public struct Percent: Sendable, Equatable {
    public let value: Double
}

public enum PercentError: Error, Equatable {
    case notFinite(Double)
    case negative(Double)
    case above100(Double)
}

extension Percent {
    public static func make(_ value: Double) throws -> Percent {
$1
    }
}
EOF
}
write_stub() { write_percent '        throw NotImplemented("Percent.make")'; }
write_correct() {
  write_percent '        guard value.isFinite else { throw PercentError.notFinite(value) }
        guard value >= 0 else { throw PercentError.negative(value) }
        guard value <= 100 else { throw PercentError.above100(value) }
        return Percent(value: value)'
}
write_wrong() {
  write_percent '        guard value >= 0 else { throw PercentError.negative(value) }
        return Percent(value: value.rounded())'
}
write_exit() {
  write_percent '        exit(0)'
  sed -i '' '1i\
import Foundation
' Sources/Domain/Percent.swift
}

echo "swift:"
write_stub
lock_tests Tests/DomainTests/PercentPropertyTests.swift <<'EOF'
Tests/DomainTests/PercentPropertyTests.swift::PercentPropertyTests > ac1AcceptsRangeAndPreservesValue(value:)
Tests/DomainTests/PercentPropertyTests.swift::PercentPropertyTests > ac2RejectsNegative(value:)
EOF
run_red_green write_stub write_correct write_wrong

write_correct
write_other_test '(.disabled("later"))'
expect_success "disabled test: make test passes (exit code alone would accept it)" make --no-print-directory test
expect_failure "disabled test: verify-green fails" .agent/bin/verify-green "$ticket"
expect_output "disabled test: verify-green names it" "Tests/DomainTests/OtherTests.swift::OtherTests > unitArithmetic()"
write_other_test ""

write_exit
expect_success "exit(0) in implementation: make test passes (exit code alone would accept it)" make --no-print-directory test
expect_failure "exit(0) in implementation: verify-green fails" .agent/bin/verify-green "$ticket"
expect_failure "exit(0) in implementation: swiftlint rejects it" swiftlint lint --strict --quiet --config .agent/lint/swiftlint.yml Sources Tests

expect_success "make test-mutation: no mutation gate for Swift" make --no-print-directory test-mutation
expect_output "make test-mutation says so" "no mutation gate for Swift"

# land (docs/land.md): the impact map per test target, the selection for each kind of change, and the gate. A second
# library with its own test target shows that a change selects only the test targets that executed it.
write_correct
cat >Package.swift <<'EOF'
// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "LangSwift",
    targets: [
        .target(name: "Domain"),
        .target(name: "Text"),
        .testTarget(name: "DomainTests", dependencies: ["Domain"]),
        .testTarget(name: "TextTests", dependencies: ["Text"]),
    ]
)
EOF
mkdir -p Sources/Text Tests/TextTests
cat >Sources/Text/Shouter.swift <<'EOF'
public struct Shouter: Sendable {
    public let suffix: String

    public init(suffix: String) {
        self.suffix = suffix
    }

    public func shout(_ text: String) -> String {
        return text.uppercased() + suffix
    }
}
EOF
cat >Tests/TextTests/ShouterTests.swift <<'EOF'
import Testing
@testable import Text

@Suite struct ShouterTests {
    @Test func shoutsInCapitals() {
        #expect(Shouter(suffix: "!").shout("hi") == "HI!")
    }
}
EOF
printf '.build/\n.swiftpm/\n.agent/reports/\n.out\n.selection\n' >.gitignore
commit() { git add -A && git -c user.name=kit -c user.email=kit@example.invalid commit -qm "$1"; }
commit "land fixture"
land_base=$(git rev-parse HEAD)
expect_success "land: map of the full suite, one coverage run per test target" .agent/bin/land map .agent/reports/land/map/map.json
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
# For each test target: whether its tests' files include each library's source.
target_view='[.units | to_entries[] | "\(.key | split("/")[1]) \(.value | index("Sources/Domain/Percent.swift") != null) \(.value | index("Sources/Text/Shouter.swift") != null)"] | unique | join(",")'
expect_selection "land: each test target's tests map to the sources that target executed, and only those" \
  "$(jq -r "$target_view" .agent/reports/land/map/map.json)" "DomainTests true false,TextTests false true"
ids_of() { make --no-print-directory -s test-ids 2>/dev/null | awk -F'::' -v dir="$1" 'index($1, dir) == 1'; }
domain_ids=$(ids_of Tests/DomainTests/)
text_ids=$(ids_of Tests/TextTests/)
locked=$(cat specs/*/tests.lock)
joined() { printf '%s\n' "$@" | awk 'NF' | LC_ALL=C sort -u | paste -sd, -; }
units_view='if .full then "full" else (.units | keys | join(",")) end'
domain_body() { perl -pi -e 's/guard value <= 100 else/guard value <= 100.0 else/' Sources/Domain/Percent.swift; }
expect_selection "land: a change inside a function body selects its test target's tests and the locked ones, no other target" \
  "$(selection_after domain_body "$units_view")" "$(joined "$domain_ids" "$locked")"
text_body() { perl -pi -e 's/return text.uppercased\(\) \+ suffix/return text.uppercased() + suffix + ""/' Sources/Text/Shouter.swift; }
expect_selection "land: a change inside another target's function body selects that target's tests and the locked ones" \
  "$(selection_after text_body "$units_view")" "$(joined "$text_ids" "$locked")"
stored_property() { perl -pi -e 's/public let suffix: String/public var suffix: String/' Sources/Text/Shouter.swift; }
expect_selection "land: a stored property change runs the full suite (rule 5)" \
  "$(selection_after stored_property '.full // "" | contains("outside a function body")')" true
bundle_read() { perl -pi -e 's/return text.uppercased\(\) \+ suffix/_ = Bundle.main\n        return text.uppercased() + suffix/' Sources/Text/Shouter.swift; }
expect_selection "land: a Bundle read runs the full suite (rule 6)" \
  "$(selection_after bundle_read '.full // "" | contains("reads files")')" true
new_file() { printf 'public let extra = 1\n' >Sources/Text/Extra.swift; }
expect_selection "land: a new file runs the full suite" "$(selection_after new_file "$units_view")" full
manifest_change() { printf '// a note\n' >>Package.swift; }
expect_selection "land: a Package.swift change runs the full suite" "$(selection_after manifest_change "$units_view")" full
resolved_change() { printf '{"pins": [], "version": 3}\n' >Package.resolved; }
expect_selection "land: a Package.resolved change runs the full suite" "$(selection_after resolved_change "$units_view")" full
test_change() { perl -pi -e 's/"HI!"/"HI" + "!"/' Tests/TextTests/ShouterTests.swift; }
expect_selection "land: a changed test file runs with its whole test target" \
  "$(selection_after test_change '"\(.test_files | join(",")) \(.units | keys | join(","))"')" \
  "Tests/TextTests/ShouterTests.swift $(joined "$text_ids" "$locked")"

# Gate mode: `land run` runs only the test targets of the selection and writes the attestation; `land verify` (the
# default branch's verifier) recomputes the selection and judges the run's artifact.
domain_body
commit "land: body change"
rm -rf .agent/reports/results .agent/reports/land/gate
expect_success "land: gate run of the selection" .agent/bin/land run .agent/reports/land/map .agent/reports/land/gate/out
expect_selection "land: the gate run ran the selected test target only, not the full suite" \
  "$(awk -F'\t' '{ split($1, path, "/"); print path[2] }' .agent/reports/results/test.tsv | LC_ALL=C sort -u | paste -sd, -) $(jq -r '.selection.full' .agent/reports/land/gate/out/attestation.json)" \
  "DomainTests null"
gate_zip() { # <dir> <zip>: the artifact as upload-artifact stores it, the files at the archive's root
  (cd "$1" && rm -f "$2" && python3 -c 'import sys, zipfile; z = zipfile.ZipFile(sys.argv[1], "w"); [z.write(name) for name in sys.argv[2:]]' "$2" attestation.json results.tsv)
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
first_unit=$(jq -r '.selection.units | keys | map(select(startswith("Tests/DomainTests/OtherTests.swift"))) | .[0]' "$gate_dir/out/attestation.json")
jq --arg unit "$first_unit" 'del(.selection.units[$unit])' "$gate_dir/out/attestation.json" >"$gate_dir/narrow/attestation.json"
grep -vF "$first_unit" "$gate_dir/out/results.tsv" >"$gate_dir/narrow/results.tsv" || true
gate_zip "$gate_dir/narrow" "$gate_dir/narrow.zip"
expect_selection "land: the verifier refuses a narrowed selection" \
  "$(verdict "$gate_dir/narrow.zip" "$head_sha" | cut -d' ' -f1-7)" "failure the run's selection leaves out 1"
git reset -q --hard "$land_base"
finish swift
