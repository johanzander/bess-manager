#!/usr/bin/env bash
#
# Fail a PR that changes code unless its body carries a filled-in
# `## Local review` section.
#
# Every code PR is reviewed by its author's agent before it opens -- the
# `code-review` skill interactively, a fresh review agent in CI/headless
# implement-issue runs, `/review-pr` for a fork contributor (CLAUDE.md). That
# review applies the same bar as the Stage 4 bot, so its findings land before
# the PR instead of across review rounds. Nothing can prove the review ran;
# this gate makes skipping it a visible choice instead of a silent default.
#
# "Code" is a source file by extension. A PR touching none of them -- docs,
# changelog, version bump, workflow or config -- is not gated; beta release
# PRs are skipped by the workflow itself.
#
# The section's text inside HTML comments does not count, so the untouched PR
# template (whose hint is a comment) fails.
#
# Usage: printf '%s' "$PR_BODY" | scripts/check-local-review.sh <changed-files>
#   <changed-files>  a file listing the PR's changed paths, one per line
set -euo pipefail

changed_files="${1:?usage: check-local-review.sh <changed-files> < body}"

code_re='\.(py|ts|tsx|js|jsx|mjs|cjs|sh|jq)$'
if ! grep -Eq "$code_re" "$changed_files"; then
  echo "No code files changed -- a local review is not required."
  exit 0
fi

lib="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib"
if [ -n "$(python3 "$lib/pr-section.py" "Local review")" ]; then
  exit 0
fi

cat >&2 <<'EOF'
This PR changes code but its body has no filled-in `## Local review` section.

Before opening a PR that changes code, run `/review-pr <pr-number>` locally
Code (or an equivalent review), fix what it finds, and summarise the outcome
under a `## Local review` heading -- e.g. "Ran /review-pr: 3 findings,
all fixed" or "Ran /review-pr: no findings".
EOF
exit 1
