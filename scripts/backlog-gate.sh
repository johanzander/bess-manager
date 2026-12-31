#!/bin/bash
# The token-free front door to the unattended Product Owner pass.
#
#   scripts/backlog-gate.sh          # run hourly from launchd or cron
#
# A `/loop /backlog` inside a long session re-reads that session's whole
# context on every tick -- 140-330k tokens -- even when backlog-rhythm.sh has
# nothing new to say. This gate runs the rhythm pass itself (pure gh + jq, no
# model) and starts a FRESH headless /backlog session only when an action
# appears that the previous pass did not list. A quiet hour costs nothing.
#
# Why "new action", not "any action due": escalations owed to the maintainer
# (`escalated`, `surface_discussion`) stay due every tick until a human acts.
# Gating on "due > 0" would pay for a model pass every hour just to repeat
# them. An action that disappears never starts a pass -- something resolved.
# The same holds for an action a pass left unfinished: it is not retried
# hourly, it rides along with the next pass something new starts, since every
# pass reads the whole list.
#
# The fingerprint is each action's subject and verb (`PR #939 rework_review`),
# never its `why:` line, which carries day counts that change daily. An action
# about a reply also carries when it was posted (`##880 unanswered_reply @...`),
# so a newer reply on the same issue is new.
#
# Schedule it (macOS; launchd runs missed jobs after sleep, cron does not):
#   see the install lines at the top of
#   scripts/launchd/com.bess-manager.backlog-gate.plist
#
# Environment (test seams in the shape of RHYTHM_PRS_FILE):
#   BACKLOG_GATE_STATE   state dir      (default ~/.cache/bess-backlog-gate)
#   BACKLOG_GATE_RHYTHM  rhythm command (default scripts/backlog-rhythm.sh)
#   BACKLOG_GATE_CLAUDE  claude binary  (default claude)
#   BACKLOG_GATE_MODEL   model for the pass (default sonnet -- routine PO work;
#                        the pass's own skills escalate what needs judgment)
#   BACKLOG_GATE_BUDGET  per-pass spend cap in USD (default 3)
set -uo pipefail

repo_root=$(cd "$(dirname "$0")/.." && pwd)
cd "$repo_root" || exit 1

state="${BACKLOG_GATE_STATE:-$HOME/.cache/bess-backlog-gate}"
rhythm="${BACKLOG_GATE_RHYTHM:-$repo_root/scripts/backlog-rhythm.sh}"
claude_bin="${BACKLOG_GATE_CLAUDE:-claude}"
model="${BACKLOG_GATE_MODEL:-sonnet}"
budget="${BACKLOG_GATE_BUDGET:-3}"
MAX_FAILURES=2   # passes on one action set before the gate gives up on it
LOG_LINES=5000   # runs.log holds whole pass transcripts; keep it bounded
mkdir -p "$state"
log="$state/gate.log"
stamp() { date '+%Y-%m-%dT%H:%M:%S'; }

# Byte-order collation everywhere: `last` may have been sorted by a manual run
# under en_US.UTF-8 and is then compared under launchd's bare environment, and
# comm needs both inputs sorted the same way.
export LC_ALL=C

# One pass at a time: a long pass must not be joined by the next hour's tick.
# The lock holds the owner's PID, so a pass killed mid-run (shutdown, SIGKILL)
# does not stop the gate for good: a lock whose process is gone is taken over.
if ! mkdir "$state/lock" 2>/dev/null; then
    holder=$(cat "$state/lock/pid" 2>/dev/null)
    if [ -n "$holder" ] && kill -0 "$holder" 2>/dev/null; then
        echo "$(stamp) previous pass still running (pid $holder) -- skipped" >> "$log"
        exit 0
    fi
    echo "$(stamp) taking over a lock left by dead pid ${holder:-unknown}" >> "$log"
fi
echo $$ > "$state/lock/pid"
trap 'rm -rf "$state/lock"' EXIT

if ! out=$("$rhythm" 2>&1); then
    printf '%s rhythm failed:\n%s\n' "$(stamp)" "$out" >> "$log"
    exit 1
fi

# The pass logic (this gate, the rhythm script, the backlog skill) comes from
# this checkout, which nothing else updates. The rhythm pass reports when it is
# behind (it reads the remote through the GitHub API, so it does not fetch);
# fetch and fast-forward only when that cannot lose anything -- on main with a
# clean tree -- and otherwise say so in the log. A `TOOLING freshness unknown`
# line (the check could not run) is logged as-is: nothing to fast-forward to.
if tooling=$(printf '%s\n' "$out" | grep -m1 '^  TOOLING [0-9]'); then
    if [ "$(git branch --show-current)" = main ] \
            && [ -z "$(git status --porcelain -uno)" ] \
            && git fetch --quiet origin main >/dev/null 2>&1 \
            && git merge --quiet --ff-only origin/main >/dev/null 2>&1; then
        echo "$(stamp) fast-forwarded the checkout to origin/main" >> "$log"
    else
        echo "$(stamp) STALE TOOLING, not updated (not a clean main checkout, or the fetch failed):$tooling" >> "$log"
    fi
elif tooling=$(printf '%s\n' "$out" | grep -m1 '^  TOOLING freshness unknown'); then
    echo "$(stamp)$tooling" >> "$log"
fi

current=$(printf '%s\n' "$out" | grep -E '^  (PR #|##)[0-9]+ [a-z_]+( @[0-9TZ:-]+)?$' | sed 's/^  //' | sort -u)
touch "$state/last"
new=$(comm -13 "$state/last" <(printf '%s\n' "$current" | sed '/^$/d'))

record_current() { printf '%s\n' "$current" | sed '/^$/d' > "$state/last"; rm -f "$state/failures"; }

if [ -z "$new" ]; then
    # Nothing new. Still record the current set, so an action that resolves
    # and later recurs counts as new again.
    record_current
    echo "$(stamp) nothing new ($(printf '%s\n' "$current" | sed '/^$/d' | wc -l | tr -d ' ') due)" >> "$log"
    exit 0
fi

printf '%s new: %s\n' "$(stamp)" "$(printf '%s' "$new" | tr '\n' ',')" >> "$log"
# `unattended` tells the skill nobody reads the transcript's questions: it
# executes every action the skill authorises and reports the rest as a table.
if "$claude_bin" -p "/backlog unattended" --model "$model" --permission-mode auto \
        --max-budget-usd "$budget" >> "$state/runs.log" 2>&1; then
    record_current
    echo "$(stamp) pass ok" >> "$log"
    status=0
else
    # Retried on the next tick, so a transient failure does not lose the new
    # actions. Failing MAX_FAILURES times on one set is systemic (an expired
    # login, a budget cap hit every time); retrying hourly would buy a pass
    # every hour, so record the set and give up until something new appears.
    failures=$(( $(cat "$state/failures" 2>/dev/null || echo 0) + 1 ))
    if [ "$failures" -ge "$MAX_FAILURES" ]; then
        record_current
        echo "$(stamp) pass failed $failures times on this set -- GAVE UP until a new action appears; see runs.log" >> "$log"
    else
        echo "$failures" > "$state/failures"
        echo "$(stamp) pass failed -- retrying next tick; see runs.log" >> "$log"
    fi
    status=1
fi

for f in "$log" "$state/runs.log"; do
    if [ -f "$f" ]; then tail -n "$LOG_LINES" "$f" > "$f.tmp" && mv "$f.tmp" "$f"; fi
done
exit "$status"
