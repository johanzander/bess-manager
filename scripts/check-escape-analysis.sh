#!/usr/bin/env bash
#
# Fail a fix PR whose body has no finished `## Escape analysis` section.
#
# The section says why the process let the bug through (implement-issue Step 9),
# and the weekly escape analysis looks for repeats across all of them. Nothing
# enforced it: #933 and #966 merged without one, and #815, #853 and #872 with
# the `pending Step 11` stub still in place.
#
# A fix PR is one whose title starts with "fix". The stub is accepted while the
# PR is a draft, because the review verdict is part of the evidence.
#
# Usage: printf '%s' "$PR_BODY" | scripts/check-escape-analysis.sh <title> <is-draft>
#   <is-draft>  "true" or "false"
set -euo pipefail

title="${1:?usage: check-escape-analysis.sh <title> <is-draft> < body}"
is_draft="${2:?usage: check-escape-analysis.sh <title> <is-draft> < body}"

if ! grep -Eqi '^fix([^[:alnum:]]|$)' <<<"$title"; then
  echo "Not a fix PR -- an escape analysis is not required."
  exit 0
fi

lib="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib"
section="$(python3 "$lib/pr-section.py" "Escape analysis")"

if [ -z "$section" ]; then
  problem="has no filled-in \`## Escape analysis\` section"
elif [ "$is_draft" != "true" ] && grep -qi 'pending Step 11' <<<"$section"; then
  problem="is ready, but its \`## Escape analysis\` still says \`pending Step 11\`"
else
  exit 0
fi

cat >&2 <<EOF
This fix PR $problem.

Say why the process let the bug through, not what was wrong in the code:
  - Gate that failed: no rule | rule ignored | misdiagnosis | test gap | review missed it
  - Evidence: what shows it
  - Guard chosen: the check, step or rule that stops the next one, or "none, because ..."
EOF
exit 1
