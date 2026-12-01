#!/usr/bin/env bash
#
# Fail unless a PR body carries a filled-in `## Local review` section.
#
# A fork PR cannot run @claude-bot (pr-review.yml skips cross-repository PRs),
# so its first review is one the maintainer pays for. The contributor's own
# agent wrote the change and is the cheapest place to review it: CLAUDE.md asks
# it to run `/code-review` before opening the PR and paste the outcome here.
# Nothing can prove the review ran -- this gate only makes skipping it a
# visible choice instead of a silent default.
#
# The section's text inside HTML comments does not count, so the untouched PR
# template (whose hint is a comment) fails.
#
# Usage: printf '%s' "$PR_BODY" | scripts/check-local-review.sh
set -euo pipefail

if python3 -c '
import re, sys
text = sys.stdin.read().replace("\r\n", "\n")  # web-editor bodies are CRLF
body = re.sub(r"<!--.*?-->", "", text, flags=re.S)
m = re.search(r"(?mi)^##[ \t]+Local review[ \t]*$\n(.*?)(?=^#{1,2}[ \t]|\Z)", body, re.S)
sys.exit(0 if m and m.group(1).strip() else 1)
'; then
  exit 0
fi

cat >&2 <<'EOF'
This PR body has no filled-in `## Local review` section.

Before opening a PR from a fork, run `/code-review` locally in Claude Code
(or an equivalent review), fix what it finds, and summarise the outcome
under a `## Local review` heading -- e.g. "Ran /code-review: 3 findings,
all fixed" or "Ran /code-review: no findings".
EOF
exit 1
