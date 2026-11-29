# shellcheck shell=bash
# shellcheck disable=SC2154,SC2329 # $project comes from lib.sh; the change functions are called by name
# land (docs/land.md) end to end for the node adapter (.agent/land/lang_node.py), shared by typescript.sh and
# javascript.sh: the impact map of a commit, the selection for each kind of change, and gate mode (`land run` and
# `land verify`). Source it after lib.sh, from the project directory, with `typescript` installed in the project.

land_commit() { git add -A && git -c user.name=kit -c user.email=kit@example.invalid commit -qm "$1"; }

# Prints a jq view of the selection for HEAD after committing the change the function made, then resets.
land_selection_after() {
  local change=$1 view=$2
  "$change"
  land_commit "$change"
  (cd "$project" && .agent/bin/land select .agent/reports/land/map HEAD) >"$project/.selection" 2>&1 ||
    printf '{"error": true}\n' >>"$project/.selection"
  jq -r "$view" "$project/.selection"
  git reset -q --hard "$land_base"
}

land_expect() {
  local name=$1 got=$2 expected=$3
  if [[ $got == "$expected" ]]; then ok "$name"; else
    fail "$name"
    printf '       expected:\n%s\n       got:\n%s\n' "$expected" "$got" | sed 's/^/       /'
    [[ ! -f "$project/.selection" ]] || sed 's/^/       /' "$project/.selection"
  fi
}

# The artifact as upload-artifact stores it, the files at the archive's root. Arguments: directory, zip.
land_gate_zip() {
  (cd "$1" && rm -f "$2" && python3 -c 'import sys, zipfile; z = zipfile.ZipFile(sys.argv[1], "w"); [z.write(name) for name in sys.argv[2:]]' "$2" attestation.json results.tsv)
}

# The verifier's conclusion and first problem. Arguments: zip, head.
land_verdict() {
  .agent/bin/land verify .agent/reports/land/map "$1" "$2" .agent/reports/land/gate/verdict >/dev/null 2>&1
  jq -r '"\(.conclusion) \(.problems[0] // "")"' .agent/reports/land/gate/verdict/verdict.json
}

# The whole scenario. Argument: the source extension (ts or js).
run_land_node() {
  local ext=$1 locked units_view gate_dir head_sha first_unit expected
  printf 'node_modules/\n.agent/reports/\n.mutation-originals/\n.stryker-tmp/\nreports/\n.out\n.setup.log\n.selection\n' >.gitignore
  cat >"src/names.$ext" <<EOF
const GREETING = "hello ";

export function greet(name) {
	return GREETING + name;
}
EOF
  cat >"src/names.test.$ext" <<EOF
import { describe, expect, it } from "vitest";
import { greet } from "./names.$ext";

describe("greet", () => {
	it("greets", () => {
		expect(greet("x")).toBe("hello x");
	});
	it("greets the empty name", () => {
		expect(greet("")).toBe("hello ");
	});
});
EOF
  land_commit "land fixture"
  land_base=$(git rev-parse HEAD)
  expect_success "land: map of the full suite (one coverage run per test file)" .agent/bin/land map .agent/reports/land/map/map.json
  land_expect "land: the map run leaves the tree as at HEAD (coverage-v8 is not committed)" "$(git status --porcelain)" ""
  land_expect "land: each test of a file maps to the files that file's run executed" \
    "$(jq -r --arg unit "src/names.test.$ext::greet > greets" '.units[$unit] | join(" ")' .agent/reports/land/map/map.json)" \
    "$(printf '%s\n' "src/names.$ext" "src/names.test.$ext" | LC_ALL=C sort | paste -sd' ' -)"
  land_expect "land: the map names the node adapter and its tools" \
    "$(jq -r '.tools | "\(.language) \(.vitest == .["coverage-v8"])"' .agent/reports/land/map/map.json)" "node true"

  units_view='if .full then "full" else (.units | keys | join("\n")) end'
  locked=$(cat specs/*/tests.lock | LC_ALL=C sort -u)
  body_change() { perl -pi -e 's/return GREETING \+ name;/return GREETING + name + "";/' "src/names.$ext"; }
  expected=$(printf '%s\n' "src/names.test.$ext::greet > greets" "src/names.test.$ext::greet > greets the empty name" "$locked" | LC_ALL=C sort -u)
  land_expect "land: a change inside a function body selects the test files that executed it, and the locked tests" \
    "$(land_selection_after body_change "$units_view")" "$expected"
  constant_change() { perl -pi -e 's/GREETING = "hello "/GREETING = "hi "/' "src/names.$ext"; }
  land_expect "land: a module-level change runs the full suite" "$(land_selection_after constant_change "$units_view")" full
  readme_change() { printf 'notes\n' >README.md; }
  land_expect "land: a README runs the full suite (Vitest records no file reads)" "$(land_selection_after readme_change "$units_view")" full
  new_file() { printf 'export const x = 1;\n' >"src/extra.$ext"; }
  land_expect "land: a new file runs the full suite" "$(land_selection_after new_file "$units_view")" full
  lockfile_change() { printf '\n' >>pnpm-lock.yaml; }
  land_expect "land: a lockfile change runs the full suite" "$(land_selection_after lockfile_change "$units_view")" full
  manifest_change() { jq '.description = "x"' package.json >package.json.new && mv package.json.new package.json; }
  land_expect "land: a package.json change runs the full suite" "$(land_selection_after manifest_change "$units_view")" full
  dynamic_change() { perl -pi -e 's/return GREETING \+ name;/return GREETING + require(name);/' "src/names.$ext"; }
  land_expect "land: a computed require runs the full suite" "$(land_selection_after dynamic_change "$units_view")" full
  test_change() { perl -pi -e 's/it\("greets", /it("greets x", /' "src/names.test.$ext"; }
  land_expect "land: a changed test file runs whole" "$(land_selection_after test_change '.test_files | join(",")')" "src/names.test.$ext"

  # Gate mode: `land run` runs only the selection's test files; `land verify` judges the run's artifact.
  body_change
  land_commit "land: body change"
  rm -rf .agent/reports/results .agent/reports/land/gate
  expect_success "land: gate run of the selection" .agent/bin/land run .agent/reports/land/map .agent/reports/land/gate/out
  gate_dir="$project/.agent/reports/land/gate"
  land_expect "land: the gate run ran the selected test files, not the full suite" \
    "$(cut -f1 .agent/reports/results/test.tsv | LC_ALL=C sort -u) $(jq -r '.selection.full' "$gate_dir/out/attestation.json")" \
    "$expected null"
  head_sha=$(git rev-parse HEAD)
  land_gate_zip "$gate_dir/out" "$gate_dir/honest.zip"
  land_expect "land: the verifier accepts an honest run" "$(land_verdict "$gate_dir/honest.zip" "$head_sha")" "success "
  cp -R "$gate_dir/out" "$gate_dir/narrow"
  first_unit="src/names.test.$ext::greet > greets"
  jq --arg unit "$first_unit" 'del(.selection.units[$unit])' "$gate_dir/out/attestation.json" >"$gate_dir/narrow/attestation.json"
  awk -F'\t' -v unit="$first_unit" '$1 != unit' "$gate_dir/out/results.tsv" >"$gate_dir/narrow/results.tsv"
  land_gate_zip "$gate_dir/narrow" "$gate_dir/narrow.zip"
  land_expect "land: the verifier refuses a narrowed selection" \
    "$(land_verdict "$gate_dir/narrow.zip" "$head_sha" | cut -d' ' -f1-7)" "failure the run's selection leaves out 1"
  git reset -q --hard "$land_base"
}
