#!/usr/bin/env bash
# Tests land's pure core (the template's .agent/land/land.py): property tests of the selection with Hypothesis and
# the reading of changed Python files. Runs on the oldest Python the kit's project-side Python supports (3.9) with
# pinned test tools, through uv, so the kit needs no Python environment of its own.
set -euo pipefail
kit=$(cd "$(dirname "$0")/.." && pwd -P)
command -v uv >/dev/null || { echo "tests/land.sh needs uv (https://docs.astral.sh/uv/)" >&2; exit 1; }
echo "land"
cd "$kit/tests/land"
uv run --quiet --no-project --python 3.9 --with 'pytest==8.4.2' --with 'hypothesis==6.141.1' \
  python -I -B -m pytest -q -p no:cacheprovider -o pythonpath="$kit/skills/guardrails-init/template/.agent/land" .
# Bytecode and test caches must never be tracked: the template is copied into projects, and ci-guard refuses
# __pycache__ in a PR.
if tracked=$(git -C "$kit" ls-files | grep -E '(^|/)(__pycache__|\.hypothesis)/|\.pyc$'); then
  printf 'FAIL bytecode or a test cache is tracked:\n%s\n' "$tracked"
  exit 1
fi
