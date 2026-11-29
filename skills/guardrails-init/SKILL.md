---
name: guardrails-init
description: Install the agent guardrail kit into the current repository (Makefile command contract, .agent scripts, write-guard and stop-check hooks, base-branch CI guard with per-HEAD merge approval, AGENTS.md section). Use when the user asks to set up agent guardrails or a spec-first ticket workflow in a project.
disable-model-invocation: true
---

# Install agent guardrails into a project

Principle: trust human-defined, deterministic checks and the owner's approval, never the agent's own judgment.
Everything is versioned in the project so the agent, CI and teammates read the same rules.

The template lives in `template/` next to this file (resolve this skill's base directory).

## Prerequisites (check, do not install globally)

- The kit is installed on this machine with the kit's `install.sh`: it provides the `/ticket-spec`,
  `/ticket-implement` and `/process-fix` skills and the global `bash-guard` hook that `AGENTS.md` refers to.
  If `~/.claude/skills/ticket-spec` is missing, say so in the PR description.
- `bash`, GNU make 3.81 or newer (the macOS default works), `jq`, plus the language tools listed at the top
  of `template/makefiles/Makefile.<lang>`.

## Steps

1. **Detect the language** from manifests: `package.json` + `tsconfig.json` → typescript,
   `package.json` without tsconfig → javascript, `pyproject.toml` → python, `Cargo.toml` → rust,
   `Package.swift` → swift. Several or none → stop and ask; do not guess.
   Swift app projects (an `*.xcodeproj` or `*.xcworkspace`, no root `Package.swift`): the gates run on the
   local SwiftPM package that holds the logic. Exactly one tracked `*/Package.swift` outside `.build` →
   swift, with `SWIFT_PKG := <its directory>` and `APP_SCHEME := <the app scheme>` in the copied Makefile
   (check the scheme with `xcodebuild -list`; set `APP_DESTINATION` to `generic/platform=macOS` for a
   macOS app). Several → stop and ask which one. None → stop and recommend moving the domain logic into a
   local package first; the app target itself is outside the test gates and only has to compile.
   Swift CI runs on GitHub's macOS runner, whose toolchain lags behind a developer's newest Xcode: keep
   `swift-tools-version` in Package.swift at the oldest version the package needs (6.0 for swift-testing).
2. **Refuse to overwrite.** If `.agent/`, `Makefile`, `.claude/settings.json`, `.cursor/hooks.json`,
   `.github/workflows/agent-guard.yml`, `.github/workflows/security.yml`, `.github/workflows/agent-notify.yml`,
   `.github/workflows/land-map.yml` or `.github/workflows/land-verify.yml` exist, stop and ask how to merge (an existing Makefile can `include .agent/common.mk`). A job named
   `security`, `guard`, `checks-<lang>` or `land-<name>` in another workflow would collide with the required
   checks: stop and ask to rename it.
3. **Branch** `chore/agent-guardrails` from the up-to-date default branch. If that branch already exists
   locally or remotely, stop and ask (it may hold an earlier, unmerged installation).
4. **Copy the template** with `cp -R`:
   - `template/.agent/` → `.agent/` as a whole. It contains files for every language; keep them all: they are
     inert unless the language Makefile uses them, and keeping the directory identical to the kit makes kit
     updates a clean diff. Lint configs (`.agent/lint/`) and test support (`.agent/test-support/`) are used in
     place by the Makefile; do not copy them elsewhere.
   - `template/.claude/settings.json` → `.claude/settings.json`
   - `template/.cursor/hooks.json` → `.cursor/hooks.json` (guards teammates' Cursor agents, as the Claude
     settings guard their Claude Code)
   - `template/.github/workflows/agent-guard.yml` → `.github/workflows/agent-guard.yml`
   - `template/.github/workflows/security.yml` → `.github/workflows/security.yml` (every language; it needs
     nothing installed in the project)
   - `template/.github/workflows/agent-notify.yml` → `.github/workflows/agent-notify.yml` (team notifications;
     inert until the owner adds a webhook secret, see the kit README)
   - `template/.github/workflows/land-map.yml` and `template/.github/workflows/land-verify.yml` → the same paths
     under `.github/workflows/` (selective test runs, docs/land.md in the kit; inert until the owner sets the
     repository variable `GUARDRAILS_LAND`)
   - `template/makefiles/Makefile.<lang>` → `Makefile`
   - `template/ci/checks-<node|python|rust|swift>.yml` → `.github/workflows/checks-<node|python|rust|swift>.yml`
     (node for typescript and javascript; one file per language in the repo)
   - append `template/gitignore.append` to `.gitignore`
5. **Keep kit files out of the project's own formatter and linter** (they follow the kit's style and are
   updated from the kit, never reformatted): `.agent/`, `.claude/settings.json` and `.cursor/hooks.json`.
   - Biome: `"files": { "includes": ["**", "!.agent", "!.claude/settings.json", "!.cursor/hooks.json"] }` (a list of only
     negations matches nothing; keep any existing positive patterns instead of `"**"`).
   - ruff: `extend-exclude = [".agent"]`. SwiftLint and rustfmt need nothing (no kit sources in their scope).
6. **Install the dev dependencies** listed at the top of the copied `Makefile` with the package manager
   (never global installs) and apply the config lines listed there, if any.
7. **Code owners:** create `.github/CODEOWNERS` if the repository has none, with the owner as code owner of
   everything on its first rule: `* @<owner>` (for a personal repository the repository owner's login from
   `gh repo view --json owner --jq .owner.login`; for an organization ask the owner which user or team).
   Review mode needs it: bots cannot be code owners, so only a human's review can approve a PR. If a
   CODEOWNERS file exists, leave it and mention in the PR description whether its first rule is `* @<owner>`.
8. **Context in one place:** create or update `AGENTS.md` with the project's verified setup, test, lint,
   typecheck and run commands ("Run: none" for a library without an entry point), then append
   `template/AGENTS.section.md` unchanged, including its start and end marker comments (`guardrails off`
   removes exactly that block). `CLAUDE.md` contains only `@AGENTS.md`.
9. **Commit, then verify** (`docs-check` requires `AGENTS.md` to be tracked): commit
   `chore: install agent guardrails kit`, run `make typecheck lint fmt-check test-ids test docs-check` and
   `make ci BASE_SHA=$(git merge-base HEAD origin/<default-branch>)`. Fix only what this installation broke;
   if an existing project check fails, stop and report it.
10. **Open the bootstrap PR** (a normal PR, not a draft) with the verification commands and their real output
   in the description. **Never merge it, never enable auto-merge for it**, whatever general rules say: the
   guard is not on the default branch yet, so the owner reviews and merges this PR by hand. The PR's
   `security` check shows findings that already exist, chiefly vulnerable dependencies in the lockfiles
   (osv-scanner scans all of them). List them in the description with a recommendation for each (upgrade, or
   an owner-accepted line in `.github/security-ignore` with its reason); do not fix or accept them in this PR.
11. **Tell the owner the one step only they can do** (bash-guard blocks it for agents): in their own
    terminal, `guardrails on <bootstrap PR link>`. It refuses unless the kit files in the PR are byte-identical
    to the owner's installed kit, shows the files the agent wrote (Makefile, AGENTS.md, manifests), asks for
    the typed short SHA, merges, and turns on the ruleset and repository settings. From then on the owner
    runs `guardrails` to see what waits for them. Turning the kit off later is `guardrails off <owner/repo>`.
    If they use an agent App (see the kit README), they then install it on this repository and run
    `guardrails on <owner/repo>` once more to switch it to review mode.
