---
name: review-pr
description: Review a bess-manager pull request locally or in CI with the repository's shared blocker, checklist, evidence, and verdict rules.
---

# Pull-request review

Use this skill for every local or CI pull-request review. It is the single
source of truth for review scope and verdict. CI-specific plumbing stays in
`.github/workflows/pr-review.yml`.

## Required reading

Read `docs/agents/rules.md`, `docs/agents/architecture.md`,
`docs/agents/testing.md`, and `.github/pull_request_template.md`.
Read `docs/agents/optimizer-architecture.md` and
`docs/agents/bess-knowledge.md` for optimizer-core changes.

## Inputs

Read both the diff and PR metadata:

```bash
gh pr diff <pr-number>
gh pr view <pr-number> --json title,body,files,headRefName,baseRefName
```

For local review, use the PR number supplied by the user. CI supplies the
number after completing its fork and size gates.

## Review scope

Review all changed production code and directly related tests/docs. Identify
the linked issue and read its diagnosis when present. Walk the full diff,
including call sites and lifecycle effects.

Check correctness, concrete failure scenarios, architecture, separation of
concerns, error handling, security, tests, docs, scope, and whether the PR
matches the linked issue root cause.

## Architecture and code rules

Check `docs/agents/rules.md` and reject changes that:

- introduce `Optional[x]` instead of `x | None`
- use `hasattr`, `getattr(obj, key, default)`, or silent fallbacks
- create a class without approval
- bypass `ha_api_controller` or `METHOD_SENSOR_MAP`
- hardcode entity IDs or device names
- use ad-hoc API responses instead of repository models/conversion helpers
- match exception message strings
- place new exception types outside `core/bess/exceptions.py`
- add side effects outside an existing method's stated contract
- add a workaround for ordering, timing, or dependency problems instead of
  fixing the underlying problem
- duplicate a fact that should have one declaration

For every changed line in an existing method, verify its behavior matches the
method's stated responsibility and consider other call sites and lifecycle
timing.

## Tests

Tests must check behavior rather than implementation details. Reject tests
that depend on internal field names, exact interval counts, or an
algorithm-specific boundary unless that boundary is the behavior under review.

For optimizer, intent, or control-mapping changes, require outcome-level
coverage through a real optimizer-derived scenario and, where execution
simulation exists, `run_scenario_realized` or equivalent realized-cost
coverage. A unit test of the changed helper alone is insufficient.

Confirm the test would catch the regression. A passing suite alone is not
proof.

## PR description

Check whether the PR states scope assessment and, for a fix PR, escape
analysis; includes concrete mutation/regression and outcome-level coverage;
updates directly affected agent-facing docs; updates user-facing docs for
user-facing behavior; and includes the required CHANGELOG entry.

If a structural-looking change lacks a scope assessment, ask for it rather
than guessing.

## Code quality and security

Python must pass Black, Ruff, and mypy without new warnings. TypeScript must
pass ESLint and tsc. Comments must explain only non-obvious WHY, not what code
does.

Reject credentials, tokens, secrets, XSS, SQL injection, command injection, or
other concrete security vulnerabilities.

If the diff changes an HA entity, service call, or REST endpoint, require
mock-HA route/fixture coverage and a scenario under `scripts/mock_ha/scenarios/`
where applicable. Defer only when the feature itself has not merged, and say so
explicitly.

## Fitness of approach

For every substantive change, ask:

1. Is this the best available solution, or merely better than what replaced it?
2. Does it hold for all valid inputs and configurations?
3. Does every added line in an existing method match that method's contract?
4. Does the diff add a workaround for an ordering, timing, or dependency
   problem instead of fixing the underlying problem?
5. Does the PR state scope assessment for local, structural, or second-opinion
   work?
6. Does it duplicate a fact that should have one declaration? Check literal
   values and derived subsets across `backend/` and `core/`.
7. For a fix PR, is `## Escape analysis` present with evidence rather than
   `n/a`? A `pending Step 11` stub is acceptable for a draft awaiting review.

For guidance changes, require a generic principle with origin evidence,
replacement or merger of an existing rule, and a documented second escape or
mechanical guard. Do not raise guidance-budget limits without a stated reason.

## Size gate

CI measures non-test production additions before invoking this skill. If the
workflow reports `oversized=true`, do not perform a line-level review. Submit
`REQUEST_CHANGES` with a proposed split into independently mergeable PRs under
the limit, naming the files and scope of each part and which part should land
first. Include blockers already found that shape the split.

## Findings and verdict

Submit exactly one formal review for the PR.

`REQUEST_CHANGES` is required for a blocker:

- a violation of a rule in `docs/agents/rules.md`
- a confirmed finding in this skill
- a concrete correctness bug with inputs/state leading to a wrong output or
  crash
- an oversized diff that cannot be reviewed safely

Quote real code and give a specific `file:line` for each blocker.

Use `APPROVE` for clean reviews and non-blocking findings. Put nits, design
questions, and other non-blocking observations in the review body.

Never submit a `COMMENTED` review. Prefer inline comments for concrete
findings, but retain every finding in the final summary if inline commenting
is unavailable.

Post exactly one summary review:

```text
gh pr review <pr-number> --approve --body "<summary>"
gh pr review <pr-number> --request-changes --body "<summary>"
```

The summary must state whether the fix matches the linked issue root cause,
whether the regression test would catch the bug, whether the change is
minimal and in scope, and any rule violations with `file:line`.

For local review, post the formal review to GitHub. Do not leave only
session-local inline comments.
