#!/usr/bin/env bash
# Smoke tests for the template scripts and hooks against a throwaway git repository with a fake
# language Makefile (test IDs and results come from fixture files instead of a real test runner).
set -euo pipefail

kit=$(cd "$(dirname "$0")/.." && pwd -P)
template="$kit/skills/guardrails-init/template"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
repo="$work/repo"
fake_home="$work/home"
mkdir -p "$repo" "$fake_home/.claude"

passed=0
failed=0
ok() {
  passed=$((passed + 1))
  printf '  ok   %s\n' "$1"
}
fail() {
  failed=$((failed + 1))
  printf '  FAIL %s\n' "$1"
}
show_out() { sed 's/^/       /' "$work/out"; }
expect_success() {
  local name=$1
  shift
  if "$@" >"$work/out" 2>&1; then ok "$name"; else
    fail "$name"
    show_out
  fi
}
expect_failure() {
  local name=$1
  shift
  if "$@" >"$work/out" 2>&1; then
    fail "$name (unexpectedly succeeded)"
    show_out
  else ok "$name"; fi
}
expect_exit() {
  local name=$1 code=$2 actual
  shift 2
  set +e
  "$@" >"$work/out" 2>&1
  actual=$?
  set -e
  if [[ $actual -eq $code ]]; then ok "$name"; else
    fail "$name (exit $actual, want $code)"
    show_out
  fi
}
expect_out() {
  local name=$1 needle=$2
  if grep -F -- "$needle" "$work/out" >/dev/null; then ok "$name"; else
    fail "$name (missing '$needle')"
    show_out
  fi
}

guard() {
  printf '{"tool_input":{"file_path":"%s"}}' "$1" |
    HOME="$fake_home" CLAUDE_PROJECT_DIR="$repo" "$repo/.agent/hooks/write-guard.sh"
}
guard_input() {
  printf '%s' "$1" | HOME="$fake_home" CLAUDE_PROJECT_DIR="$repo" "$repo/.agent/hooks/write-guard.sh"
}
stop_hook() {
  printf '{"session_id":"s1","stop_hook_active":false}' |
    CLAUDE_PROJECT_DIR="$repo" "$repo/.agent/hooks/stop-check.sh"
}
implement() { printf '// IMPLEMENTED\nexport {};\n' >src/domain/percent.ts; }
unimplement() { printf 'export {};\n' >src/domain/percent.ts; }
ci_guard() {
  local head=$1 branch=$2 pr_base=$3 base
  base=$(git merge-base main "$head")
  .agent/bin/ci-guard "$base" "$head" "$branch" main "$pr_base"
}

cd "$repo"
git init -q -b main
git config user.email smoke@example.invalid
git config user.name smoke
cp -R "$template/.agent" .agent
printf '@AGENTS.md\n' >CLAUDE.md
printf '# Project\n\nCurrent state only. API version 2023-06-01 is fine in prose.\n' >AGENTS.md
cat >Makefile <<'EOF'
include .agent/common.mk
typecheck lint fmt-check: ; @echo "$@ ok"
test-ids: ; @cat fixture-ids
test:
	@mkdir -p .agent/reports/results
	@if grep -q IMPLEMENTED src/domain/percent.ts || grep -q WEAK src/domain/percent.prop.test.ts; then s=passed; m=''; else s=failed; m='Error: NotImplemented: makePercent'; fi; \
	{ grep '^src/domain/percent.prop.test.ts::' fixture-ids | while IFS= read -r id; do printf '%s\t%s\t%s\n' "$$id" "$$s" "$$m"; done; \
	  printf '%s\t%s\t%s\n' 'src/other.test.ts::unit' passed ''; } >.agent/reports/results/test.tsv; \
	[ "$$s" = passed ]
test-prop: test
test-mutation:
	@mkdir -p .agent/reports/results
	@while IFS= read -r f; do printf 'fp%s\t%s:1\t%s\tfake mutant\n' "$$(printf '%s' "$$f" | shasum | cut -c1-6)" "$$f" "$$(cat mutants-fixture 2>/dev/null || echo killed)"; done <.agent/reports/mutation/scope.txt >.agent/reports/results/mutants.tsv
EOF
printf '%s\n' 'src/domain/percent.prop.test.ts::AC-1: zero discount keeps price' \
  'src/domain/percent.prop.test.ts::AC-2: full discount gives zero' 'src/other.test.ts::unit' >fixture-ids
mkdir -p src/domain specs/ABC-1
printf 'export {};\n' >src/domain/percent.contract.ts
printf 'export {};\n' >src/domain/percent.ts
printf 'test\n' >src/domain/percent.prop.test.ts
printf 'test\n' >src/other.test.ts
printf -- '- AC-1: zero discount keeps price\n- AC-2: 100%% discount gives zero\n' >specs/ABC-1/acceptance-criteria.md
printf '## Q1: Rounding?\nDecision:\n' >specs/ABC-1/OPEN_QUESTIONS.md
printf 'src/domain/percent.contract.ts\nsrc/domain/percent.prop.test.ts\n' >specs/ABC-1/locked-files
printf 'src/domain/percent.ts\n' >specs/ABC-1/write-allow
cp "$template/gitignore.append" .gitignore
git add AGENTS.md CLAUDE.md .gitignore && git commit -qm init

echo "questions-check"
expect_failure "empty decision fails" .agent/bin/questions-check ABC-1
printf '## Q1: Rounding?\nDecision: tbd\n' >specs/ABC-1/OPEN_QUESTIONS.md
expect_failure "lowercase tbd fails" .agent/bin/questions-check ABC-1
printf '## Q1: Rounding?\ndecision: half-even\n### Q 2: Currency?\nDecision:\n' >specs/ABC-1/OPEN_QUESTIONS.md
expect_failure "'### Q 2' heading is checked too" .agent/bin/questions-check ABC-1
printf '## Q1: Rounding?\nDecision: half-even to 2 decimals\n' >specs/ABC-1/OPEN_QUESTIONS.md
expect_success "decided question passes" .agent/bin/questions-check ABC-1

echo "questions-lint"
expect_failure "question without recommendation and evidence fails" .agent/bin/questions-lint ABC-1
printf '## Q1: Rounding?\nOptions: A) half-even / B) half-up\nRecommendation: A because ledgers sum many lines\nDecision: half-even to 2 decimals\n' >specs/ABC-1/OPEN_QUESTIONS.md
expect_failure "question without evidence fails" .agent/bin/questions-lint ABC-1
printf '## Q1: Rounding?\nOptions: A) half-even / B) half-up\nRecommendation: A because ledgers sum many lines\nEvidence: IEEE 754 default rounding\nDecision: half-even to 2 decimals\n' >specs/ABC-1/OPEN_QUESTIONS.md
expect_success "question with recommendation and evidence passes" .agent/bin/questions-lint ABC-1

echo "docs-check"
expect_success "prose dates allowed" .agent/bin/docs-check
printf 'Keep\n' >.gitignore
expect_failure "CLAUDE.local.md not ignored fails" .agent/bin/docs-check
cp "$template/gitignore.append" .gitignore
mkdir -p docs && printf '# Guide\n## History\n' >docs/guide.md && git add docs/guide.md
expect_failure "history heading in docs/ fails" .agent/bin/docs-check
git rm -q --cached docs/guide.md && rm -r docs
printf '## 2026-11-05 update\n' >>AGENTS.md
expect_failure "dated heading fails" .agent/bin/docs-check
printf '# Project\n\nCurrent state only.\n' >AGENTS.md
printf 'see AGENTS.md\n' >CLAUDE.md
expect_failure "CLAUDE.md not @AGENTS.md fails" .agent/bin/docs-check
printf '@AGENTS.md\n' >CLAUDE.md

echo "spec-lock"
git add -A && git commit -qm base
printf '*\n' >specs/ABC-1/write-allow
expect_failure "bare wildcard rejected" .agent/bin/spec-lock ABC-1
printf 'src/domain/*\n' >specs/ABC-1/write-allow
expect_failure "pattern covering a locked file rejected" .agent/bin/spec-lock ABC-1
printf 'src/*.ts\n' >specs/ABC-1/write-allow
expect_failure "pattern covering a test file rejected" .agent/bin/spec-lock ABC-1
printf 'src/domain/percent.ts\n' >specs/ABC-1/write-allow
expect_success "spec-lock succeeds (run from a subdirectory)" bash -c 'cd src/domain && ../../.agent/bin/spec-lock ABC-1'
expect_out "tests.lock has the 2 locked tests" "and 2 tests"
expect_success "lock-verify passes" .agent/bin/lock-verify ABC-1
expect_success "tests-lock-check passes" .agent/bin/tests-lock-check
cp fixture-ids "$work/ids.bak"
grep -v 'AC-2' "$work/ids.bak" >fixture-ids
expect_failure "tests-lock-check catches a dropped locked test" .agent/bin/tests-lock-check
cp "$work/ids.bak" fixture-ids

echo "trace-check"
expect_success "every AC traced" .agent/bin/trace-check
printf -- '- AC-1: a\n- AC-2: b\n- AC-3: c\n' >specs/ABC-1/acceptance-criteria.md
expect_failure "AC without a locked test fails" .agent/bin/trace-check
printf -- '- AC-1: a\n' >specs/ABC-1/acceptance-criteria.md
expect_failure "test naming an unknown AC fails" .agent/bin/trace-check
printf -- '- AC-1: zero discount keeps price\n- AC-2: 100%% discount gives zero\n' >specs/ABC-1/acceptance-criteria.md
cp specs/ABC-1/tests.lock "$work/tl.bak"
printf '%s\n' 'src/domain/percent.prop.test.ts::AC-1 AC-2 covers both' >specs/ABC-1/tests.lock
expect_failure "one test naming two ACs fails" .agent/bin/trace-check
cp "$work/tl.bak" specs/ABC-1/tests.lock
printf 'Feature: d\n  Scenario Outline: x\n' >specs/ABC-1/d.feature
expect_failure "Scenario Outline in optional feature fails" .agent/bin/trace-check
printf 'Feature: d\n  @wip\n  Scenario: x\n' >specs/ABC-1/d.feature
expect_failure "@wip tag fails" .agent/bin/trace-check
rm specs/ABC-1/d.feature

echo "spec gate"
expect_success "check-spec passes while locked tests fail on NotImplemented" make --no-print-directory check-spec SPEC_TICKET=ABC-1
implement
expect_failure "check-spec fails when locked tests pass against stubs" make --no-print-directory check-spec SPEC_TICKET=ABC-1
expect_success "check passes when implemented" make --no-print-directory check
unimplement
expect_failure "check fails while not implemented" make --no-print-directory check

echo "write-guard (spec phase)"
expect_exit "inactive guard allows anything" 0 guard "$repo/AGENTS.md"
.agent/bin/start-spec ABC-1 >/dev/null
expect_exit "new file allowed" 0 guard "$repo/src/domain/discount.ts"
expect_exit "file created in this phase editable" 0 guard "$repo/src/domain/discount.ts"
expect_exit "existing unlocked file denied" 2 guard "$repo/src/domain/percent.ts"
expect_exit "own locked file editable when amending" 0 guard "$repo/src/domain/percent.prop.test.ts"
expect_exit "own specs dir allowed" 0 guard "$repo/specs/ABC-1/properties.md"
expect_exit "spec.lock denied" 2 guard "$repo/specs/ABC-1/spec.lock"
expect_exit "tests.lock denied" 2 guard "$repo/specs/ABC-1/tests.lock"
expect_exit "other ticket specs denied" 2 guard "$repo/specs/ABC-2/x.md"
expect_exit ".agent denied" 2 guard "$repo/.agent/active"
expect_exit ".cursor denied (new file)" 2 guard "$repo/.cursor/hooks.json"
expect_exit ".codex denied (new file)" 2 guard "$repo/.codex/hooks.json"
expect_exit "AGENTS.md denied" 2 guard "$repo/AGENTS.md"
expect_exit "home .claude dir denied" 2 guard "$fake_home/.claude/settings.json"
expect_exit "dot-dot path denied" 2 guard "$repo/src/../.agent/active"
# Names the file system resolves without case (macOS), links into guarded paths, and new configuration.
expect_exit ".agent in another case denied" 2 guard "$repo/.AGENT/active"
expect_exit ".claude in another case denied (new file)" 2 guard "$repo/.Claude/settings.local.json"
expect_exit "makefile in lower case denied (make reads it before Makefile)" 2 guard "$repo/makefile"
ln -s "$repo/.agent" "$repo/src/agent-link"
expect_exit "link inside the project into .agent denied" 2 guard "$repo/src/agent-link/hooks/write-guard.sh"
rm "$repo/src/agent-link"
ln -s "$repo/.agent" "$work/agent-link"
expect_exit "link outside the project into .agent denied" 2 guard "$work/agent-link/active"
rm "$work/agent-link"
expect_exit "new GNUmakefile denied in the spec phase" 2 guard "$repo/GNUmakefile"
expect_exit "new uv.toml denied in the spec phase" 2 guard "$repo/uv.toml"
expect_exit "new setup file denied in the spec phase" 2 guard "$repo/src/domain/vitest.setup.ts"
expect_exit "new test file allowed in the spec phase" 0 guard "$repo/src/domain/rate.prop.test.ts"
cp specs/ABC-1/locked-files "$work/locked-files.bak"
printf 'src/domain/percent.ts\n' >>specs/ABC-1/locked-files
expect_exit "a file added to locked-files is not editable until spec-lock locks it" 2 guard "$repo/src/domain/percent.ts"
cp "$work/locked-files.bak" specs/ABC-1/locked-files
expect_exit "input that is not JSON blocks (fails closed)" 2 guard_input 'not json'
expect_out "an internal error says so" "internal error"
# A guard that cannot load its library blocks too: Bash 3.2 runs the EXIT trap with status 0 after a failed source.
mkdir -p "$work/broken/.agent/hooks"
cp "$repo/.agent/hooks/write-guard.sh" "$work/broken/.agent/hooks/write-guard.sh"
# shellcheck disable=SC2016 # the inner script expands its own arguments
expect_exit "a guard that cannot load its library blocks" 2 bash -c \
  'printf "{\"tool_input\":{\"file_path\":\"%s/src/x.ts\"}}" "$1" | HOME="$2" CLAUDE_PROJECT_DIR="$1" "$3"' \
  _ "$repo" "$fake_home" "$work/broken/.agent/hooks/write-guard.sh"
# Another name for a guarded file: on macOS ſ opens s (the ticket's own lock); elsewhere the new name is not ASCII.
expect_exit "a lock file spelled with a Unicode look-alike denied" 2 guard "$repo/specs/ABC-1/ſpec.lock"
expect_exit "a new file with a non-ASCII name denied" 2 guard "$repo/src/domain/ﬁle.ts"
mkdir -p "$repo/src/çeviri"
expect_exit "a new file in an existing non-ASCII directory allowed" 0 guard "$repo/src/çeviri/new.ts"
# A directory spelled another way is the same directory on macOS (Bash 3.2's own pwd -P keeps the spelling).
if [[ -e ${repo%/*}/REPO ]]; then
  expect_exit "the project directory in another case still guards .agent" 2 guard "${repo%/*}/REPO/.agent/active"
fi
expect_exit "a parent directory spelled with a Unicode look-alike still guards specs" 2 guard "$repo/ſpecs/ABC-2/x.md"
# A newline in a name would add a line to the created list.
expect_exit "a name with a newline denied" 2 guard_input "$(jq -n -c --arg f "$repo/x"$'\n'"package.json" '{tool_input: {file_path: $f}}')"
expect_exit "package.json not listed as created by it" 2 guard "$repo/package.json"
# An allowed=1 in the environment does not turn the fail-closed ending off.
# shellcheck disable=SC2016 # the inner script expands its own arguments
expect_exit "an inherited allowed=1 does not allow on an internal error" 2 env allowed=1 bash -c \
  'printf "{\"tool_input\":{\"file_path\":\"%s/src/x.ts\"}}" "$1" | HOME="$2" "$3"' _ "$repo" "$fake_home" "$repo/.agent/hooks/write-guard.sh"
# Configuration inside a test directory configures the tests below it.
expect_exit "new pytest.ini in a test directory denied" 2 guard "$repo/tests/pytest.ini"
expect_exit "new dotfile in a test directory denied" 2 guard "$repo/tests/.env"
expect_exit "new test helper in a test directory allowed" 0 guard "$repo/tests/property/strategies.py"
implement
expect_failure "finish refuses while the spec gate fails" .agent/bin/finish
unimplement
expect_success "finish passes the spec gate" .agent/bin/finish

echo "write-guard (implement phase)"
# Run from a subdirectory by a relative path, as an agent whose shell sits in src/ would: the script finds its siblings.
expect_success "start-implement verifies and activates (run from a subdirectory)" \
  bash -c 'cd src/domain && ../../.agent/bin/start-implement ABC-1'
expect_exit "write-allowed file allowed" 0 guard "$repo/src/domain/percent.ts"
expect_exit "locked test denied" 2 guard "$repo/src/domain/percent.prop.test.ts"
expect_exit "locked contract denied" 2 guard "$repo/src/domain/percent.contract.ts"
expect_exit "file outside write-allow denied" 2 guard "$repo/src/other.ts"
expect_exit "human-owned config denied" 2 guard "$repo/src/domain/vitest.setup.ts"
expect_exit "specs denied" 2 guard "$repo/specs/ABC-1/OPEN_QUESTIONS.md"
expect_exit "locked contract in another case denied" 2 guard "$repo/src/domain/Percent.contract.ts"
expect_out "the case variant is denied as locked" "locked by ABC-1/spec.lock"
expect_exit "conftest in another case denied" 2 guard "$repo/src/domain/CONFTEST.py"
expect_exit "uv.toml denied" 2 guard "$repo/uv.toml"
expect_exit "locked contract spelled with a Unicode look-alike denied" 2 guard "$repo/src/domain/percent.contract.tſ"
expect_exit "locked contract under a parent spelled with a Unicode look-alike denied" 2 guard "$repo/ſrc/domain/percent.contract.ts"
# A write-allowed file that is a hard link of a locked one.
cp src/domain/percent.ts "$work/percent.ts.bak"
ln -f src/domain/percent.contract.ts src/domain/percent.ts
expect_exit "a write-allowed file hard-linked to a locked one denied" 2 guard "$repo/src/domain/percent.ts"
rm src/domain/percent.ts
cp "$work/percent.ts.bak" src/domain/percent.ts
# A lock the guard cannot read could lock anything.
chmod 000 specs/ABC-1/spec.lock
expect_exit "an unreadable lock denies" 2 guard "$repo/src/domain/percent.ts"
chmod 644 specs/ABC-1/spec.lock
expect_exit "write-allowed file allowed again" 0 guard "$repo/src/domain/percent.ts"

echo "stop-check / block / report"
expect_exit "red checks block stop" 2 stop_hook
expect_out "stop message points to block" ".agent/bin/block"
expect_exit "second failure blocks" 2 stop_hook
expect_exit "third failure blocks" 2 stop_hook
expect_exit "fourth failure releases with warning" 0 stop_hook
expect_out "warning emitted" "systemMessage"
.agent/bin/block "Is rounding half-even?" >/dev/null
expect_exit "blocked agent may stop" 0 stop_hook
expect_out "question shown to the human" "Is rounding half-even?"
.agent/bin/unblock >/dev/null
implement
expect_exit "green checks allow stop" 0 stop_hook
expect_success "report-checks renders the fresh log" .agent/bin/report-checks ABC-1
expect_out "report is the real log" "ALL PASSED"
checks_log=.agent/reports/ABC-1/checks.log
cp "$checks_log" "$work/checks.log.bak"
awk '/^\[exit / && !done { for (i = 1; i <= 3000; i++) printf "case %d passed with a long generated input line\n", i; done = 1 } { print }' \
  "$work/checks.log.bak" >"$checks_log"
expect_success "report-checks shortens a log too long for a PR comment" .agent/bin/report-checks ABC-1
expect_out "short report keeps the summary" "ALL PASSED"
expect_out "short report says what it left out" "lines left out; full log in .agent/reports/ABC-1/checks.log"
if [[ $(.agent/bin/report-checks ABC-1 | wc -c) -lt 60000 ]]; then ok "short report fits a PR comment"; else fail "short report fits a PR comment"; fi
cp "$work/checks.log.bak" "$checks_log"
printf '// IMPLEMENTED\nexport const x = 1;\n' >src/domain/percent.ts
expect_failure "report-checks refuses a stale log" .agent/bin/report-checks ABC-1
implement
# An exported CDPATH makes `cd` print the directory it found, or go to another project's .agent/bin: the script
# must still find lock-verify next to itself.
expect_success "finish passes the implement gate (with CDPATH exported)" env CDPATH=.:/nonexistent .agent/bin/finish
unimplement
.agent/bin/start-spec ABC-1 >/dev/null
expect_success "abort leaves without a gate" .agent/bin/abort "ticket dropped"
if [[ ! -f .agent/active ]]; then ok "no active phase after abort"; else fail "no active phase after abort"; fi

echo "escape-check"
git add -A && git commit -qm "spec(ABC-1): lock"
expect_success "spec-commit-ticket names the locking commit" .agent/bin/spec-commit-ticket
expect_out "ticket detected" "ABC-1"
expect_success "clean ts passes" .agent/bin/escape-check ts .
# The kit's own files are tracked in every project, so they must pass the check in each language.
for lang in ts py rs swift; do
  expect_success "the kit's own files pass escape-check $lang" .agent/bin/escape-check "$lang" .
done
# The kit's Python runs on the project's interpreter (the pytest plugin, 3.9 and newer) or the owner's (the workflow
# check, 3.8 and newer). CI's newer Python would accept newer syntax, so each file is parsed with its oldest grammar.
for check in "test-support/pytest_integrity.py 9" "workflow/check.py 8" "land/land.py 9" "land/cli.py 9" "land/pytest_land.py 9" "land/adapter.py 9" "land/lang_python.py 9" "land/lang_node.py 9" "land/lang_rust.py 9" "land/lang_swift.py 9" "land/swift_source.py 9"; do
  read -r file minor <<<"$check"
  expect_success "the kit's $file parses as Python 3.$minor" python3 -I -c \
    'import ast, sys; ast.parse(open(sys.argv[1]).read(), feature_version=(3, int(sys.argv[2])))' ".agent/$file" "$minor"
done
printf '// @ts-ignore\nexport {};\n' >src/domain/percent.ts
git add -A
expect_failure "@ts-ignore fails" .agent/bin/escape-check ts .
git reset -q --hard
printf '#[expect(dead_code)]\nfn x() {}\n' >src/lib.rs
git add -A
expect_failure "rust #[expect] fails" .agent/bin/escape-check rs .
git reset -q --hard

echo "ci-guard"
git checkout -q -b feat/ABC-1-impl
implement
git commit -qam "feat(ABC-1): implement"
expect_success "spec-commit-ticket is empty after implementation" .agent/bin/spec-commit-ticket
expect_success "implementation-only PR passes" ci_guard feat/ABC-1-impl feat/ABC-1-impl main
expect_out "no human-owned paths listed" "no human-owned paths changed"
expect_failure "PR not targeting the default branch fails" ci_guard feat/ABC-1-impl feat/ABC-1-impl release

git checkout -q -b feat/ABC-1-weaken
printf 'weakened\n' >src/domain/percent.prop.test.ts
git commit -qam weaken
expect_failure "changed locked test without re-lock fails" ci_guard feat/ABC-1-weaken feat/ABC-1-weaken main

git checkout -q feat/ABC-1-impl
git checkout -q -b feat/ABC-1-relock
printf 'WEAK\n' >src/domain/percent.prop.test.ts
git commit -qam weaken
.agent/bin/spec-lock ABC-1 >/dev/null
git add -A
git commit -qm relock
expect_failure "HEAD that is a spec commit fails the guard" ci_guard feat/ABC-1-relock feat/ABC-1-relock main
printf '// IMPLEMENTED\nexport const y = 2;\n' >src/domain/percent.ts
git commit -qam "feat(ABC-1): more"
expect_success "amended spec with implementation passes the guard" ci_guard feat/ABC-1-relock feat/ABC-1-relock main
expect_out "re-lock is flagged for review" "specs/ABC-1/spec.lock"
if grep -F "PATHS OUTSIDE" "$work/out" >/dev/null; then fail "a PR inside write-allow lists no paths outside it"; else
  ok "a PR inside write-allow lists no paths outside it"
fi
git checkout -q -b feat/ABC-1-scope
printf 'export const other = 1;\n' >src/other.ts
git add src/other.ts
git commit -qm "feat(ABC-1): touch another module"
expect_success "a path outside write-allow passes the guard" ci_guard feat/ABC-1-scope feat/ABC-1-scope main
expect_out "the owner sees the path outside write-allow" 'PATHS OUTSIDE specs/ABC-1/write-allow'
expect_out "the path is named" '"src/other.ts"'
# Locking a file the base already had does not explain why the PR changed it. The base is a commit of its own, so
# main stays as the later checks expect it.
git checkout -q -b feat/ABC-1-lock-base feat/ABC-1-relock
printf 'export const other = 2;\n' >src/other.ts
git add src/other.ts
git commit -qm "chore: add another module"
lock_base=$(git rev-parse HEAD)
git checkout -q -b feat/ABC-1-lock-existing
printf 'export const other = 3;\n' >src/other.ts
printf 'src/other.ts\n' >>specs/ABC-1/locked-files
.agent/bin/spec-lock ABC-1 >/dev/null
git add -A
git commit -qm "spec(ABC-1): lock another module"
printf '// IMPLEMENTED\nexport const z = 3;\n' >src/domain/percent.ts
git commit -qam "feat(ABC-1): implement again"
expect_success "a PR that locks a file the base had passes the guard" \
  .agent/bin/ci-guard "$lock_base" feat/ABC-1-lock-existing feat/ABC-1-lock-existing main main
expect_out "the owner sees the locked file the PR changed outside write-allow" 'PATHS OUTSIDE specs/ABC-1/write-allow'
git checkout -q feat/ABC-1-relock

echo "ci-run"
git checkout -q feat/ABC-1-impl
expect_success "honest implementation passes ci-run" .agent/bin/ci-run main
git checkout -q feat/ABC-1-relock
expect_failure "test weakened and re-locked mid-PR fails ci-run (spec gate at the last lock)" .agent/bin/ci-run main
expect_out "spec gate ran at the re-lock commit" "=== spec gate for ABC-1"
if [[ -z $(git status --porcelain) ]]; then ok "ci-run restored HEAD"; else fail "ci-run restored HEAD"; fi

echo "mutation gate"
git checkout -q feat/ABC-1-impl
expect_success "scope lists the changed implementation file only" .agent/bin/mutation-scope main
expect_out "implementation file in scope" "src/domain/percent.ts"
expect_success "all mutants killed passes" bash -c 'make --no-print-directory -s test-mutation && .agent/bin/mutation-gate'
printf 'survived\n' >mutants-fixture
expect_failure "a surviving mutant fails" bash -c 'make --no-print-directory -s test-mutation && .agent/bin/mutation-gate'
fp=$(cut -f1 .agent/reports/results/mutants.tsv)
printf '%s  src/domain/percent.ts  proven equivalent: rewrites x*1\n' "$fp" >specs/ABC-1/mutants-accepted
expect_success "an owner-accepted survivor passes" .agent/bin/mutation-gate
printf 'killed\n' >mutants-fixture
make --no-print-directory -s test-mutation
expect_failure "a stale accepted entry fails" .agent/bin/mutation-gate
expect_out "stale entry is named" "stale accepted entry"
printf 'Ignored\n' >mutants-fixture
make --no-print-directory -s test-mutation
rm specs/ABC-1/mutants-accepted
expect_failure "an unknown status fails" .agent/bin/mutation-gate
rm mutants-fixture

git checkout -q feat/ABC-1-impl
git checkout -q -b feat/ABC-1-symlink
ln -s ../other.test.ts src/domain/helper.ts
git add -A
git commit -qm symlink
expect_failure "symlink fails" ci_guard feat/ABC-1-symlink feat/ABC-1-symlink main

git checkout -q feat/ABC-1-impl
git checkout -q -b feat/ABC-1-vendor
mkdir -p src/domain/node_modules/fast-check
printf 'module.exports = {};\n' >src/domain/node_modules/fast-check/index.js
git add -A
git commit -qm vendor
expect_failure "nested node_modules fails" ci_guard feat/ABC-1-vendor feat/ABC-1-vendor main

git checkout -q feat/ABC-1-impl
git checkout -q -b feat/ABC-1-merge
git merge -q --no-ff -m merge feat/ABC-1-symlink
expect_failure "merge commit fails" ci_guard feat/ABC-1-merge feat/ABC-1-merge main

git checkout -q main
git checkout -q -b feat/ABC-2-two
mkdir -p specs/ABC-2 specs/ABC-3
printf 'x\n' >specs/ABC-2/a.md
printf 'x\n' >specs/ABC-3/a.md
git add -A
git commit -qm two
expect_failure "two tickets in one PR fail" ci_guard feat/ABC-2-two feat/ABC-2-two main
git checkout -q -b feat/ABC-2-one main
mkdir -p specs/ABC-2
printf 'x\n' >specs/ABC-2/a.md
git add -A
git commit -qm one
expect_failure "unlocked draft spec is not mergeable" ci_guard feat/ABC-2-one feat/ABC-2-one main
expect_out "draft reason is explained" "spec for ABC-2 is not locked yet"
expect_failure "branch not naming the ticket fails" ci_guard feat/ABC-2-one feat/other main
expect_out "branch mismatch is explained" "does not name ticket ABC-2"

git checkout -q -b chore/fake-approval main
mkdir -p .github/workflows
printf 'on: pull_request\njobs:\n  merge-approval:\n    runs-on: ubuntu-latest\n    steps:\n      - run: "true"\n' >.github/workflows/approve.yml
git add -A
git commit -qm fake
expect_failure "workflow job named like a required check fails" ci_guard chore/fake-approval chore/fake-approval main
expect_out "fake check is explained" "belongs to a required check"
git checkout -q -b chore/checks-token main
mkdir -p .github/workflows
printf 'on: pull_request\npermissions:\n  checks: write\njobs:\n  lint:\n    runs-on: ubuntu-latest\n    steps:\n      - run: make lint\n' >.github/workflows/lint.yml
git add -A
git commit -qm token
expect_failure "workflow with a check-writing token fails" ci_guard chore/checks-token chore/checks-token main
git checkout -q -b chore/quoted-token main
mkdir -p .github/workflows
printf 'on: pull_request\npermissions:\n  statuses: "write"\njobs:\n  lint:\n    runs-on: ubuntu-latest\n    steps:\n      - run: make lint\n' >.github/workflows/lint.yml
git add -A
git commit -qm quoted
expect_failure "a quoted status-writing token fails" ci_guard chore/quoted-token chore/quoted-token main
expect_out "the quoted grant is explained" "requests a write permission"
git checkout -q -b chore/tagged-name main
mkdir -p .github/workflows
printf 'on: pull_request\njobs:\n  lint:\n    name: !!str guard\n    runs-on: ubuntu-latest\n    steps:\n      - run: make lint\n' >.github/workflows/lint.yml
git add -A
git commit -qm tagged
expect_failure "a tagged job name fails" ci_guard chore/tagged-name chore/tagged-name main
expect_out "the tag is explained" "uses a YAML tag"
# The guard reads what YAML means, not how a line looks: escapes, quoted keys, flow mappings and block scalars
# spell the same values, and forms that hide or repeat a value fail closed.
workflow_pr() {
  local branch=$1 file=$2 body=$3
  git checkout -q -b "$branch" main
  mkdir -p .github/workflows
  printf '%b' "$body" >".github/workflows/$file"
  git add -A
  git commit -qm "$branch"
}
lint_job='jobs:\n  lint:\n    runs-on: ubuntu-latest\n    steps:\n      - run: make lint\n'
workflow_pr chore/escaped-token lint.yml "on: pull_request\npermissions:\n  statuses: \"wr\\\\x69te\"\n$lint_job"
expect_failure "an escaped status-writing token fails" ci_guard chore/escaped-token chore/escaped-token main
expect_out "the escaped grant is read as write" "lets its token write statuses in the workflow"
workflow_pr chore/quoted-key lint.yml 'on: pull_request\njobs:\n  lint:\n    "name": guard\n    runs-on: ubuntu-latest\n'
expect_failure "a job name under a quoted key fails" ci_guard chore/quoted-key chore/quoted-key main
expect_out "the quoted key's name is read" 'defines a job or name "guard"'
workflow_pr chore/block-name lint.yml 'on: pull_request\njobs:\n  lint:\n    name: >-\n      security\n    runs-on: ubuntu-latest\n'
expect_failure "a block scalar job name fails" ci_guard chore/block-name chore/block-name main
expect_out "the block scalar's name is read" 'defines a job or name "security"'
workflow_pr chore/flow-write-all lint.yml 'on: pull_request\njobs:\n  lint: {runs-on: ubuntu-latest, permissions: "wr\\x69te-all"}\n'
expect_failure "an escaped write-all in a flow mapping fails" ci_guard chore/flow-write-all chore/flow-write-all main
expect_out "write-all is read" 'grants write-all in job "lint"'
workflow_pr chore/duplicate-key lint.yml "on: pull_request\npermissions:\n  statuses: read\n  Statuses: write\n$lint_job"
expect_failure "a duplicate key fails" ci_guard chore/duplicate-key chore/duplicate-key main
expect_out "the duplicate key is explained" 'defines the key "Statuses" twice'
workflow_pr chore/anchor lint.yml "on: pull_request\npermissions: &read\n  contents: read\n$lint_job"
expect_failure "a YAML anchor fails" ci_guard chore/anchor chore/anchor main
expect_out "the anchor is explained" "uses a YAML anchor"
workflow_pr chore/upper-extension lint.YML "on: pull_request\npermissions:\n  checks: write\n$lint_job"
expect_failure "a workflow with an upper-case extension is checked" ci_guard chore/upper-extension chore/upper-extension main
# Every workflow of head is checked, also one the PR does not change whose name git would quote (non-ASCII).
workflow_pr chore/accented-base "é.yml" "on: pull_request\npermissions: write-all\n$lint_job"
git checkout -q -b chore/accented-pr
printf 'x\n' >notes.md
git add -A
git commit -qm accented
expect_failure "an unchanged workflow with a non-ASCII name is checked" \
  .agent/bin/ci-guard "$(git rev-parse chore/accented-base)" chore/accented-pr chore/accented-pr main main
expect_out "the non-ASCII workflow is named" "workflow .github/workflows/é.yml grants write-all"
git checkout -q -b chore/fenced-name main
printf 'x\n' >'notes```.md'
git add -A
git commit -qm fenced
expect_failure "a file name with a backtick fails" ci_guard chore/fenced-name chore/fenced-name main
expect_out "the name is explained" "control character or backtick"
git checkout -q -b chore/kit-checks main
mkdir -p .github/workflows
cp "$kit"/skills/guardrails-init/template/ci/checks-*.yml .github/workflows/
cp "$kit/skills/guardrails-init/template/.github/workflows/agent-guard.yml" .github/workflows/
cp "$kit/skills/guardrails-init/template/.github/workflows/security.yml" .github/workflows/
cp "$kit/skills/guardrails-init/template/.github/workflows/agent-notify.yml" .github/workflows/
cp "$kit/skills/guardrails-init/template/.github/workflows/land-map.yml" .github/workflows/
cp "$kit/skills/guardrails-init/template/.github/workflows/land-verify.yml" .github/workflows/
git add -A
git commit -qm kit
expect_success "the kit's own workflows pass" ci_guard chore/kit-checks chore/kit-checks main
git checkout -q -b chore/fake-security main
mkdir -p .github/workflows
printf 'on: pull_request\njobs:\n  security:\n    runs-on: ubuntu-latest\n    steps:\n      - run: "true"\n' >.github/workflows/scan.yml
git add -A
git commit -qm fake
expect_failure "another workflow's job named security fails" ci_guard chore/fake-security chore/fake-security main
expect_out "the fake security check is explained" 'defines a job or name "security"'
git checkout -q -b chore/accept-finding main
mkdir -p .github
printf 'semgrep tainted-sql src/db.py # owner: input is a constant\x60\n' >.github/security-ignore
git add -A
git commit -qm accept
expect_success "accepting a security finding passes the guard" ci_guard chore/accept-finding chore/accept-finding main
expect_out "accepted findings are listed for the owner" "SECURITY FINDINGS ACCEPTED (owner decision; check each reason):"
if grep -Fx '  semgrep tainted-sql src/db.py # owner: input is a constant' "$work/out" >/dev/null; then
  ok "an accepted finding is listed without its backtick"
else
  fail "an accepted finding is listed without its backtick"
  show_out
fi

echo "guard trigger"
# A PR may change the guard's steps (the owner confirms them), never its triggers.
guard_trigger_change() {
  local branch=$1 script=$2
  git checkout -q -b "$branch" chore/kit-checks
  awk "$script" .github/workflows/agent-guard.yml >guard.tmp
  mv guard.tmp .github/workflows/agent-guard.yml
  git commit -qam "$branch"
}
guard_trigger_change chore/no-queue-trigger '/^  merge_group:/ {skip = 2} skip > 0 {skip--; next} {print}'
expect_failure "removing the merge_group trigger fails" ci_guard chore/no-queue-trigger chore/no-queue-trigger main
expect_out "the removed trigger is explained" "changes the guard trigger"
guard_trigger_change chore/push-trigger '{print} /^  merge_group:/ {print "    types: [checks_requested]"; print "  push:"; getline}'
expect_failure "adding a push trigger fails" ci_guard chore/push-trigger chore/push-trigger main
guard_trigger_change chore/queue-types '{sub(/\[checks_requested\]/, "[checks_requested, destroyed]"); print}'
expect_failure "another merge_group type fails" ci_guard chore/queue-types chore/queue-types main
guard_trigger_change chore/queue-branches '{print} /^    types: \[checks_requested\]/ {print "    branches: [main]"}'
expect_failure "a branch filter on merge_group fails" ci_guard chore/queue-branches chore/queue-branches main
guard_trigger_change chore/guard-steps '{print} END {print "      - run: echo done"}'
expect_success "changing the guard steps passes (the owner confirms them)" ci_guard chore/guard-steps chore/guard-steps main
expect_out "the changed guard is listed for the owner" "WORKFLOW FILES CHANGED"
guard_trigger_change chore/guard-fake-check '{print} END {print "  security:"; print "    runs-on: ubuntu-latest"; print "    steps:"; print "      - run: \"true\""}'
expect_failure "another required check in the guard workflow fails" ci_guard chore/guard-fake-check chore/guard-fake-check main
expect_out "the fake check in the guard workflow is named" 'defines a job or name "security"'
guard_trigger_change chore/second-on '{print} END {print "on :"; print "  push:"}'
expect_failure "a second trigger key spelled another way fails" ci_guard chore/second-on chore/second-on main

echo "ci-guard-group"
# A merge queue squashes each PR into one commit on top of the group's parent (base_sha). ci-guard-group reads
# the merge_group event payload GitHub writes for the run.
ci_guard_group() {
  jq -n --arg base "$(git rev-parse "$1")" --arg head "$(git rev-parse "$2")" --arg ref "$3" \
    '{merge_group: {base_sha: $base, head_sha: $head, base_ref: $ref, head_ref: "refs/heads/gh-readonly-queue/main/pr-1-x"},
      repository: {default_branch: "main"}}' >"$work/event.json"
  .agent/bin/ci-guard-group "$work/event.json"
}
squash_group() {
  local name=$1 pr=$2
  git checkout -q -b "$name" main
  git merge -q --squash "$pr" >/dev/null 2>&1
  git commit -qm "$pr (#1)"
}
squash_group gh-readonly-queue/main/pr-1 feat/ABC-1-relock
expect_failure "the PR guard refuses a squashed spec and implementation (HEAD touches the lock)" \
  ci_guard gh-readonly-queue/main/pr-1 feat/ABC-1-relock main
expect_success "the group guard passes a squashed spec and implementation" \
  ci_guard_group main gh-readonly-queue/main/pr-1 refs/heads/main
expect_out "the group's ticket is named" "tickets: ABC-1"
expect_failure "a group into another branch fails" ci_guard_group main gh-readonly-queue/main/pr-1 refs/heads/release
# The second PR of a queue lands on the first one's group commit.
git checkout -q -b gh-readonly-queue/main/pr-2 gh-readonly-queue/main/pr-1
git merge -q --squash feat/ABC-2-one >/dev/null 2>&1
git commit -qm "ABC-2 (#2)"
expect_failure "an unlocked spec in a group fails" ci_guard_group gh-readonly-queue/main/pr-1 gh-readonly-queue/main/pr-2 refs/heads/main
expect_out "the draft is named" "spec for ABC-2 is not locked yet"
squash_group gh-readonly-queue/main/pr-4 chore/fake-approval
expect_failure "a fake required check in a group fails" ci_guard_group main gh-readonly-queue/main/pr-4 refs/heads/main
expect_out "the fake check is named" "belongs to a required check"
squash_group gh-readonly-queue/main/pr-7 chore/quoted-key
expect_failure "a quoted job name key in a group fails" ci_guard_group main gh-readonly-queue/main/pr-7 refs/heads/main
expect_out "the quoted key's name is read in the group" 'defines a job or name "guard"'
git checkout -q -b gh-readonly-queue/main/pr-5 main
git merge -q --no-ff -m merge feat/ABC-1-impl
expect_failure "a merge commit in a group fails" ci_guard_group main gh-readonly-queue/main/pr-5 refs/heads/main
squash_group gh-readonly-queue/main/pr-6 feat/ABC-1-weaken
expect_failure "a group that changes a locked test without a new lock fails" \
  ci_guard_group main gh-readonly-queue/main/pr-6 refs/heads/main
expect_out "the lock mismatch is named" "lock mismatch"
printf '{"merge_group": {"base_sha": "main", "head_sha": "HEAD"}, "repository": {"default_branch": "main"}}\n' >"$work/event.json"
expect_failure "an event without commit SHAs is refused" .agent/bin/ci-guard-group "$work/event.json"

printf '\n%d passed, %d failed\n' "$passed" "$failed"
[[ $failed -eq 0 ]]
