# Land: selective, attested test runs

**Status: the owner accepted this design. Trial mode, gate mode and the miss report are implemented for Python,
TypeScript/JavaScript, Rust and Swift packages.** Each decision lists the recommended option first, with its reason, and an independent
red-team review shaped them (see "Review outcome").

## What is implemented

Land has two modes, chosen with the repository variable `GUARDRAILS_LAND`. A PR cannot change that variable, and
the agent's App cannot set it.

- **`shadow` (trial mode)** decides nothing. The full suite still runs and decides every PR. Next to it, land
  reports what it would have selected, and which failing tests that selection would have left out.
- **`gate`** runs only the selection. The default branch's verifier proves the run, and the ruleset requires the
  check `land-python`.

```sh
gh variable set GUARDRAILS_LAND --body shadow -R <owner/repo>   # trial mode
gh workflow run land-map.yml -R <owner/repo>                    # the first map now
gh variable set GUARDRAILS_LAND --body gate -R <owner/repo>     # gate mode; then run `guardrails on <owner/repo>`
gh variable delete GUARDRAILS_LAND -R <owner/repo>              # off; then run `guardrails on <owner/repo>`
```

`guardrails on` follows the variable:
- in gate mode it requires `land-<lang>` from GitHub Actions for each supported language;
- it refuses before any change when no language is supported or the land workflows are missing;
- the inbox raises an alarm when the variable and the ruleset disagree.

The pieces:

- **`.agent/land/land.py`** is the pure core. It is property-tested with Hypothesis in the kit's `make check`.
  It holds:
  - the map, the changed files and the reading of a changed Python file (rules 5 to 7);
  - the selection;
  - `verify`, which compares a run's attestation and results with the selection the default branch computes.
- **`.agent/land/pytest_land.py`** builds the Python map. It records coverage contexts from each test's setup to
  its teardown, plus the repository files a test opens (an `open` audit hook).
- **`.agent/bin/land`** provides `map`, `fetch-map`, `select`, `shadow`, `run`, `fetch-attestation` and
  `verify`.
  - `.agent/bin/land-kinds` classifies changed paths with the kit's own `is_human_owned` and `is_test_path`.
  - `fetch-map` takes the map only from the newest successful `land-map.yml` run of the default branch. It reads
    that run's artifact in memory, and accepts it only if it holds one regular `map.json`.
  - `run` runs the selection the way `make test` runs the suite, and writes the attestation.
- **`land-map.yml`** builds the map on every push to the default branch, nightly at 03:00 UTC, and by hand. A
  red suite fails the run, and every PR then runs in full until a run passes again.
- **`checks-python.yml`**:
  - in trial mode, it adds the report after `make ci`;
  - in gate mode, it fetches the map, runs `make check-land` (the full gate with `land run` in place of
    `make test`), and uploads exactly `attestation.json` and `results.tsv`.
- **`land-verify.yml`** runs from the default branch through `workflow_run`. Its read-only verify job:
  - takes the artifact of that exact run and head through the API;
  - recomputes the selection with the default branch's code and map;
  - writes a verdict.

  A separate report job checks out nothing and posts the verdict as `land-python` on the PR's head.
- **`check.py`** reserves job names starting with `land-`. It lets only `land-verify.yml` write checks, only in
  exactly that shape: a sole `workflow_run` trigger on `checks-python`, `contents: read`, and one writing job
  without a checkout.

**How this differs from the design below:**
- **Opt-in.** It is the repository variable, and `guardrails on` follows it instead of taking a `--land` flag.
  Only the owner sets the variable.
- **The verifier is a land command.** `land verify` in `land-verify.yml` does what the design calls
  `ci-guard-land`; ci-guard's own workflow check gained the exception for it.
- **The verifier accepts only the newest map.** A map that lands between a PR's checks and its verification
  fails the check, and rerunning the checks fixes it. Accepting the second-newest map is not implemented.

**Languages.** Each language is an adapter (`.agent/land/adapter.py`) chosen by the manifest at the repository root.
A repository with the manifests of several languages is refused.

| Language | Unit | Map | Rule 5 reader | Reads recorded |
| --- | --- | --- | --- | --- |
| Python (`pyproject.toml`) | test | coverage.py contexts per test, setup to teardown | Python's `ast` | yes (`open` audit hook) |
| TS/JS (`package.json`) | test file | Vitest V8 coverage, one run per test file (`@vitest/coverage-v8` at Vitest's version, installed for the run only) | the project's `typescript` (5 or 7), through `ts-bodies.mjs` | no |
| Rust (`Cargo.toml`) | test | cargo-llvm-cov 0.9.0, each test alone with its own profile | a scanner for `fn` bodies (comments, raw strings, lifetimes) | no |
| Swift (`Package.swift`) | test target | `swift test --enable-code-coverage` per target, merged with llvm-profdata/llvm-cov | a scanner for `func`/`init`/`deinit`/`subscript` and computed-property bodies | no |

Where reads are not recorded, a changed file the map does not know runs the full suite, including a test file or
fixture. The verifier installs the default branch's node packages, without lifecycle scripts, so it reads TS
sources with the project's own parser.

**Misses (section 5).** A red `land-map.yml` run lists the changes merged since the last green map that may have let
a failing test through: those whose `land-<lang>` check recorded a selection that left out a test they touched in
the newest map, and those with no record. `land-verify.yml` keeps each run's selection in its check's output for
this; a selection larger than GitHub's 60,000 characters of text is not kept, and such a change counts as
unknown. While the newest map run is red, every PR runs the full suite, and the inbox raises an alarm.

**Not yet implemented:** the miss rate in `guardrails report`. The misses are in each red map run's summary.

**Not verified on GitHub yet:**
- that a check run made with `GITHUB_TOKEN` in a `workflow_run` job counts for a ruleset that requires the check
  from GitHub Actions (integration 15368);
- how the artifacts of a re-run are listed.

If either assumption is wrong, PRs cannot merge in gate mode: the check never turns green. Merges never go
through without the check. The safe first step on a real repository is trial mode.

## Goal

Today every PR runs the full test suite (`make ci`, then `make check`). Land changes this in three ways:
- a PR runs only the tests its change can affect;
- what ran, and why, is recorded as an attestation bound to the PR's exact head;
- the merge depends on that attestation.

An agent must not be able to narrow the selection of its own PR.

## What stays as it is

- Rules run from the default branch. Every job that judges a PR reads the PR only as data.
- Locked spec tests always run. The spec gate and the mutation gate are unchanged.
- The owner approves per head, and a push needs a new approval.
- A change to the kit's own files needs the owner's second confirmation (`!!`). Those files are `.agent/`,
  the Makefile, workflows and code owners, and land's code and configuration are among them.
- A merge queue's group commit still runs the full gate (`make check`).
- Land is a speed-up with a proof, not a new way to pass. Anything missing, unreadable, stale or ambiguous
  makes the full suite run. It never fails open.

## How it works

```mermaid
flowchart LR
  N["land-map: default branch,<br/>nightly or by hand,<br/>full suite + coverage"] -->|run artifact| API[(GitHub Actions API)]
  P[PR head] --> C["checks-&lt;lang&gt; (PR copy):<br/>land select + run"]
  C -->|"run artifact:<br/>attestation + results"| API
  API --> V["land-verify (default branch,<br/>workflow_run): recompute,<br/>compare"]
  V --> L["required check land-&lt;lang&gt;<br/>on the PR head"]
  L --> A{Owner approves<br/>the exact commit}
```

### 1. Impact map

The `land-map` workflow runs on the default branch, nightly and by hand. It runs the full suite with coverage per
**test unit**, the smallest piece each language adapter can run alone (decision D5). For each unit it records
which repository files it executed. Coverage is collected over the whole test, setup and teardown included.

| Language | Tool | Unit | How files are found |
| --- | --- | --- | --- |
| Python | coverage.py with pytest-cov `--cov-context=test` (setup, call and teardown) | test ID (`file::test`) | lines per context, plus repository files opened at run time (an `open` audit hook) |
| TypeScript / JS | Vitest with V8 coverage | test file | one coverage run per test file |
| Rust | cargo-llvm-cov with nextest | test (`binary::path`) | nextest runs each test in its own process, and each process writes its own profile (`LLVM_PROFILE_FILE=%p`) |
| Swift | `swift test --enable-code-coverage` (llvm-cov) | test target | one run per test target, because Swift Testing runs all tests in one process |

The map is a canonical JSON document. It holds:
- the commit it was built from and the tool versions;
- the content hash of every tracked file;
- each unit's files;
- the full list of units.

The run uploads the map as its artifact. A copy is pushed to `refs/land/map` for local use only.

**Where the map comes from (D2).** CI never reads the map from a ref. The verifier takes it through the Actions
API from the newest successful `land-map` run, and checks that run's workflow path, its branch (the default
branch) and its event (`schedule` or `workflow_dispatch`). An agent can push any ref, but it cannot create an
Actions run on the default branch that runs other code.

### 2. Selection

`land select <head>` is a pure function of:
- the map;
- the content hashes of the head's files;
- the changed lines;
- the configuration.

It prints the selected units, each with its reason, or `full` with the rule that forced it.

A file counts as **changed** when its content hash at the head differs from the map's, when the map does not
list it, or when it is gone from the head. Comparing hashes needs no git ancestry, so a PR branched before the
map works too. Files merged to the default branch after the map was built count as changed, which keeps an older
map safe, only less selective.

The full suite runs (`full`, with the rule that forced it) when any of these holds:

1. **The map is unusable.** There is no successful `land-map` run, it was built with other tool versions, or
   the newest `land-map` run did not succeed (failed, cancelled or missing). Its misses are not explained yet.
2. **The map is stale.** It is older than 7 days, or more than 200 commits behind the default branch (D6).
3. **A changed file is unknown to the map.** It is new, or no test executed it. The exception is a file that
   matches the owner's `.agent/land/no-tests` patterns, and only for an adapter that records file reads (D7).
4. **A changed file is configuration, a manifest, a lockfile, test infrastructure or a guardrail file.** This
   reuses `is_human_owned` minus test sources.
5. **A changed line is not inside a function body.** That covers module-level code, constants, class bodies,
   decorators, default argument values, type, trait and enum definitions, `const`/`static` and macros. Coverage
   does not tie such code to the tests that depend on it. Each adapter classifies the changed hunks with the
   language's own parser (Python's `ast`, for instance). A file it cannot parse forces the full suite too.
6. **A changed file loads code or data by a name computed at run time, or embeds files.** The adapters match
   these textually:
   - Python: `importlib`, `__import__`;
   - JS and TS: `require(<expr>)`, `import(<expr>)`, `fs.read*`;
   - Rust: `include!`, `include_str!`, `include_bytes!`, `#[path]`;
   - Swift: `Bundle`, `NSClassFromString`, SwiftPM `resources`.
7. **A changed test file cannot be parsed statically into its tests.**

Otherwise the selection contains:
- every unit whose files include a changed file;
- every unit of a changed test file, selected whole;
- every locked spec test of every ticket.

A deleted source file selects the units that executed it.

### 3. Run and attestation

`land run` runs the selection through the existing `make` test targets, which write the normalized results TSV
as today. It then writes the attestation, a canonical JSON document holding:
- the head and its tree hash;
- the map's run ID and hash;
- the tool versions;
- the selected units and their reasons, or `full` and its rule;
- each unit's result;
- the time taken.

When land is on, `checks-<lang>` calls `land run` instead of the full test run and uploads exactly two files as an
artifact: `attestation.json` and `results.tsv`. An agent can also run land on its own computer for feedback, but
CI never accepts that result (D10).

### 4. Verification and the merge gate (ci-guard)

`land-verify` runs from the default branch when a `checks-<lang>` run completes (`workflow_run`). It never
executes PR code. Its first job, which has no write permission, runs `.agent/bin/ci-guard-land` from the default
branch. That script shares `guard-lib.sh` with `ci-guard` and works as follows:

1. **The run.** It checks that the triggering run used `.github/workflows/checks-<lang>.yml` (its path, not its
   name), that the run's event was `pull_request` from this repository, and that its head SHA is the PR's
   current head.
2. **The artifact.** It downloads the artifact of that exact run and attempt through the API into
   `$RUNNER_TEMP`, outside the checkout. It accepts exactly two regular files with fixed names and a size limit.
   It refuses links and any other path, and reads them only as JSON and TSV.
3. **The binding.** It checks that the attestation names that head, its tree, and a map that is the newest or
   second-newest successful `land-map` output. The second-newest is accepted so a nightly that finishes
   mid-PR does not fail correct work.
4. **The selection.** It recomputes the selection with the default branch's land code and the map from the
   API, and fails when the attestation's selection is narrower.
5. **The results.** It fails when a selected unit, or a map-known unit of a selected test file, is missing from
   the results, did not pass, or appears twice.

A second job receives only the verdict and the attestation. It holds `checks: write` and reports one check per
language, `land-<lang>`, on the head commit, with the attestation in the check's output. The ruleset requires
`land-<lang>` from GitHub Actions. Neither the agent's App (no checks permission) nor a person's token (only apps
may create check runs) can create such a check.

On a merge queue's group commit, `land-<lang>` is reported as passed only after the API confirms that the
group's `checks-<lang>` run passed the full gate.

A PR that changes land's code, its configuration or the land workflows changes guardrail files, which the owner
confirms separately. The default branch's land code judges that PR until it merges.

### 5. Nightly full run and misses

The nightly `land-map` run is also the default branch's full-suite check. When a test fails there:
- **Misses.** For each PR merged since the previous green nightly, the run reads that PR's attestation from its
  `land-<lang>` check output through the API. A PR whose selection left out the failing test, although its
  changed files are among that test's files in the new map, counts as a miss. So does a merged PR with no
  readable attestation.
- **Other failures.** A failing test that a PR did select and pass is listed separately, as an interaction
  failure: two PRs that pass alone and fail together, or a flaky test.
- **Until the next green nightly**, every PR runs the full suite (rule 1), and the owner's inbox shows an alarm.

The next map already records any dependency the old one missed. `guardrails report` shows the miss rate: misses
divided by the PRs that ran a selection.

### 6. Measurement

`scripts/land-replay.py <repo> <commits> <map-every> <out.json>` measures land on a Python project's history
without any GitHub setup. It replays the last commits one by one:
- it builds the map with the kit's `pytest_land` on the commit before the first one, then again every
  `<map-every>` commits;
- it computes land's selection for each commit with the kit's own `land.py` and `land-kinds`;
- it runs the full suite on that commit;
- it counts a miss when a test that passed on the previous commit fails and the selection left it out.

**First measurement: [pallets/click](https://github.com/pallets/click)**, the last 30 commits of `main` up to
`08b803c` (2026-11-29). The suite had 1,943 to 2,653 tests, on Python 3.12 on an M-series Mac.

| Map refreshed | Commits with a selection | Test time, full suite → land | Units selected (all commits) | Misses |
| --- | --- | --- | --- | --- |
| every 5 commits (like a nightly map) | 2 of 30 | 323 s → 311 s (−4%) | 96% | 0 |
| before every commit (a map per merge) | 8 of 30 | 238 s → 201 s (−16%) | 80% | 0 |

Where a selection was possible, it was small:
- 28 of 1,965 tests for a change to deprecation tests;
- 310 to 323 of about 1,990 for fixes in one module;
- none for a documentation change.

What forced the full suite (with a fresh map):

| Rule | Commits | What changed |
| --- | --- | --- |
| Rule 5, code outside a function body | 11 | Click changes class attributes, imports, signatures and module constants often |
| Rule 4, configuration or guardrail files | 11 | `pyproject.toml`; `.github/` workflows and issue templates |

With a nightly map, a single configuration change on the default branch forces the full suite for every PR
until the next map. Changes are measured against the map (section 2), so the changes already on the default
branch count as changed.

The history had no new test failures, so the zero misses show only that nothing was missed, not how well land
catches failures. Click is also a tightly coupled library: almost every test executes `core.py`. These numbers
are a floor, not a typical result.

The remaining rows of the table are still open:

| Repository | Full suite | Selective (median) | Units selected (median) | Nightly misses |
| --- | --- | --- | --- | --- |
| a TypeScript fixture project | | | | |
| a project with independent modules (an application, not a library) | | | | |
| the kit itself (D11) | | | | |

## What land guarantees

When `land-<lang>` is green on a head:
- the default branch's code computed the selection, from a map that a default-branch run produced;
- every unit linked to a changed file, and every locked spec test, ran in that head's own CI run and passed;
- every change that coverage cannot tie to tests ran the full suite. That covers new files, configuration,
  code outside function bodies, and dynamic loading.

None of the following can turn the check green:
- a narrower attestation;
- an attestation for another head;
- an attestation from another run;
- one the agent wrote itself.

## What land does not guarantee

- **Dependencies the map cannot see**:
  - environment variables, the network, the clock and random seeds;
  - code loaded by a name built at run time that does not match a known pattern;
  - generated code;
  - in TS/JS, Rust and Swift, files read at run time other than through the matched calls.

  A test depending on these may be left out of a PR. The nightly full run catches the miss after the merge, not
  before.
- **Results from PR code that lies.** The tests and the test runner in `checks-<lang>` are the PR's own code, as
  they are today. A `full` run is verified only as strongly as today's checks. Faking results takes a change to
  guardrail files, which the owner confirms, or to test infrastructure, which forces the full suite. Land
  neither worsens nor fixes this.
- **Status mode.** When the agent uses the owner's login and that login can push workflows, the agent can create
  any required check, `land-<lang>` included, from a workflow on a side branch. That is already true of today's
  checks; review mode closes it.
- **Interactions between PRs.** Two PRs that each pass can break the default branch together. Where a merge queue
  is available, it runs the full gate on the group.
- **Precision in Swift**, where whole test targets are selected.

## Turning it off

Land is off unless the owner turns it on, with `guardrails on <repo> --land` (D12). That adds the required checks
`land-<lang>` and the two workflows. `guardrails on <repo> --no-land` removes the required checks, and the
language checks run the full suite again.

## Decisions for the owner

**D1. How the merge depends on the attestation.**
1. *(Recommended)* A `land-<lang>` check per language, reported by the default-branch `workflow_run` workflow
   after `checks-<lang>`. It reads that run's own artifact and recomputes the selection with trusted code.
   `guard` still answers right after a push, and no job waits idle.
2. `ci-guard` polls until the artifact appears. That holds a runner for up to 45 minutes and must restart on
   every push.
3. `checks-<lang>` runs the default branch's selector, with no separate comparison. This is the simplest
   option, but the PR's copy of the workflow decides.

**D2. Where the map comes from.**
1. *(Recommended)* The newest successful default-branch `land-map` run, read through the API. `refs/land/map`
   is an unsigned copy for local use only. The agent cannot replay an old map into CI.
2. A signed blob on `refs/land/map`. The agent can still put back an older map that was validly signed. A
   signed map from before a red nightly repeats the same miss.
3. `.agent/land/map.json`, committed through a nightly PR. The owner would have to approve one PR every night.

**D3. Signing.** The task asked for signed attestations; the review showed the merge gate does not need them.
1. *(Recommended)* No key. The API vouches for what a run produced (map and attestation), and the
   github-actions check holds the attestation as the record. With no key there is no key to leak or rotate, and
   no environment or secret to set up. The record lives in GitHub's check history, not in git.
2. Additionally, SSH-signed git notes (`refs/notes/land`). The key would be a secret of a `land-signing`
   environment limited to the default branch, and the public key would sit in `.agent/land/allowed_signers`.
   This gives an offline, git-native audit record. It adds a key, the environment and its setup, and still does
   not change the gate. The agent can erase notes, so the miss count would still read the check output.
3. Sigstore keyless (gitsign, cosign). Every signature goes into the public Rekor log, which names private
   repositories. GitHub's private artifact attestations need GitHub Enterprise Cloud.

**D4. Where attestations live.** This follows from D3. With option 1, they live in the `land-<lang>` check
output and the run artifact. With option 2, they are also in signed notes.

**D5. Selection unit per language.** *(Recommended)* As in the table: a Python test ID, a TS/JS test file, a Rust
test, a Swift test target. The alternative is test files everywhere. It is simpler, but coarser for Python and
Rust, whose tools give per-test data at no extra cost.

**D6. Staleness.** *(Recommended)* The full suite runs when the map is older than 7 days or more than 200 commits
behind, and while the newest nightly is not green. Changes made since the map count as changed, so these limits
bound cost, not safety.

**D7. Changed files the map does not know.**
1. *(Recommended)* They run the full suite, except files matching `.agent/land/no-tests`, and only for adapters
   that record file reads (Python in the first version). That file, a guardrail file, starts with `*.md`,
   `docs/**`, `LICENSE` and images.
2. Unknown non-code files select nothing. This is faster, but a data file read at run time would then select no
   test.

**D8. Where the commands live.**
1. *(Recommended)* `.agent/bin/land` in the project (`land map|select|run`), plus `make` targets, with
   `.agent/bin/ci-guard-land` for CI. CI needs them without the owner's install, and they version with the
   project's other kit files. The owner's `guardrails` only sets land up and reports on it.
2. `guardrails land select`, as the task named it. That would put the selector in the owner's install, which CI
   cannot use, and make the owner's command the agent's tool.

**D9. Implementation language.** *(Recommended)* Python 3.9+, standard library only, for the map, the selection
and the verification (`.agent/land/land.py`), with thin shell entry points. Its property tests use Hypothesis,
pinned and run with `uv run --with`. Selection is set logic over JSON, which bash and jq express poorly and cannot
property-test. The kit already ships Python (`.agent/workflow/check.py`).

**D10. Local runs.** *(Recommended)* They give the agent feedback only. CI always runs the selection itself and
never accepts a local attestation. Accepting one would trust the agent's computer, which the kit never does.

**D11. The kit's own row in the table.**
1. *(Recommended)* A measurement-only, file-level tracer for the kit's shell tests (bash `xtrace` with
   `BASH_SOURCE`), labelled as not a supported language.
2. Leave the kit out of the table.

**D12. Off by default.** *(Recommended)* Each repository opts in with `guardrails on --land`. Land adds a nightly
workflow and a required check per language, and a small repository gains little from it.

## Open questions

- **Q1.** The nightly at 03:00 UTC, with a manual run possible: is that right?
- **Q2.** Should a miss only be reported (recommended: report it, and run the full suite until the next green
  nightly), or also turn land off for the repository until the owner looks?
- **Q3.** Should a PR that changes only `no-tests` files run just the locked spec tests (recommended), or nothing?
- **Q4.** Some GitHub platform facts must be verified before they are relied on. I propose verifying them in the
  throwaway `guardrails-review-lab`, in a workflow on a branch, with your approval for each workflow it adds:
  - A check run that a `workflow_run` job creates with `GITHUB_TOKEN` carries `app.slug == github-actions`, and
    a ruleset that requires the "GitHub Actions" source accepts it.
  - How a re-run's artifacts are listed per attempt.
  - Which `workflow_run` fields identify the triggering workflow by path.

## Review outcome

One independent red-team reviewer read the first draft, which this version replaces.

**Adopted:**
- Coverage over the whole test, and full-suite fallbacks for code outside function bodies (rule 5).
- Artifact handling: fixed names, outside the checkout, data only, and the write permission in a separate job.
- The map from the Actions API instead of a signed ref, which closes the replay of an old map, with a
  not-green nightly forcing the full suite.
- No signature on the gate (D3).
- Hash-based change detection instead of git ancestry.
- One check per language, and the merge queue's group commit.
- `no-tests` only where reads are recorded, and the embed macros in rule 6.
- The miss count read from the check output, not from erasable notes.
- Tolerance for a nightly that lands mid-PR.
- Text on status mode.

**Also adopted:** the reviewer pointed out that `guard-lib.sh` refuses every workflow that can write checks. The
exception for `land-verify.yml` must be exact: that path, a `workflow_run` trigger on the named checks workflows,
and nothing else. The names `land-<lang>` join `check.py`'s list of reserved required-check names.

**Not adopted:** reverse import closure as a cheaper alternative to the full suite in rule 5. It is deferred to a
later version, because the full suite is simpler and certainly safe.

## How the acceptance criteria will be tested

| Criterion | Test |
| --- | --- |
| The agent cannot narrow its selection | `ci-guard-land` fixtures: an attestation with one unit removed fails, and so do results missing a selected unit or holding a duplicate. |
| A new file, lockfile or config change runs the full suite | Property tests over random maps and change sets, plus one fixture case per rule (also a constant changed at module level). |
| Another head, another run, or a forged attestation fails | `ci-guard-land` fixtures cover: <br>• a head or tree mismatch; <br>• a map that is not among the newest two; <br>• an artifact from another run or attempt; <br>• extra or linked files in the artifact; <br>• an attestation that names a local run. |
| Changing land code or configuration needs the owner's second confirmation | `changes_enforcement` and approval tests for `.agent/land/*`, `.agent/bin/land*` and the land workflows. The guard tests cover the exact `land-verify` exception. |
| End to end in four languages | One fixture repository per language in `tests/lang/`: build the map, change one source file, then select, run and verify. Unrelated units must be left out, and a module-level change must give `full`. |
| Nothing is weakened | The kit's `make check`, the mutation gate and the `security` check pass. Existing tests only gain cases. |

Selection properties checked with Hypothesis:
- the locked tests are always selected;
- adding changed files never shrinks the selection;
- every unit whose files meet the changed files is selected;
- every rule from 1 to 7 forces `full`;
- an empty change set selects only the locked tests.

## Implementation plan (one Conventional Commit each, tests first)

1. `docs: design land` (this file, once the owner has decided).
2. `test(land): property tests for selection`, then `feat(land): select tests from an impact map`.
3. `feat(land): build the impact map for Python`, then the TS/JS, Rust and Swift adapters, one commit each.
4. `feat(land): run the selection and write the attestation`.
5. `feat(guard): verify land attestations from the default branch` (`ci-guard-land`, `land-verify.yml`, the
   guard exception).
6. `feat(cli): turn land on and off` (`guardrails on --land`, the rulesets, the inbox alarm, the report's miss
   rate).
7. `feat(land): nightly full run and miss report` (`land-map.yml`).
8. `test(lang): land end to end in four languages`.
9. `docs: land measurements` (the README table, plus the limits in the README and `pilot.md`).
