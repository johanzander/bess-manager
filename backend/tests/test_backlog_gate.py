"""Tests for scripts/backlog-gate.sh -- the token-free front door to /backlog.

The gate exists to spend nothing on an hour with nothing new: it runs the
rhythm pass (gh + jq, no model) and starts a paid headless /backlog session
only when an action appears that the last pass did not list (#960). These
tests drive it through its seams: a fake rhythm command and a fake `claude`
binary that records how it was called.
"""

import os
import stat
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "backlog-gate.sh"


def _rhythm(*actions: str, why_days: int = 3) -> str:
    """backlog-rhythm.sh output listing `actions` ("PR #939 rework_review")."""
    lines = [f"RHYTHM: {len(actions)} action(s) due", "  WIP 2/3", ""]
    for action in actions:
        subject, verb = action.rsplit(" ", 1)
        subject = subject if subject.startswith("PR #") else f"##{subject}"
        lines += [
            f"  {subject} {verb}",
            f"      why: quiet for {why_days} days",
            "      do : something",
        ]
    return "\n".join(lines) + "\n"


class Gate:
    def __init__(self, tmp_path: Path) -> None:
        self.state = tmp_path / "state"
        self.calls = tmp_path / "claude-calls"
        self.rhythm_out = tmp_path / "rhythm.txt"
        self.rhythm_rc = tmp_path / "rhythm.rc"
        self.claude_rc = tmp_path / "claude.rc"
        self.rhythm = tmp_path / "rhythm.sh"
        self.claude = tmp_path / "claude"
        self.rhythm.write_text(
            f'#!/bin/bash\ncat "{self.rhythm_out}"\nexit "$(cat "{self.rhythm_rc}")"\n'
        )
        self.claude.write_text(
            f'#!/bin/bash\necho "$*" >> "{self.calls}"\nexit "$(cat "{self.claude_rc}")"\n'
        )
        for exe in (self.rhythm, self.claude):
            exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
        self.rhythm_rc.write_text("0")
        self.claude_rc.write_text("0")

    def run(self, rhythm_output: str) -> subprocess.CompletedProcess:
        self.rhythm_out.write_text(rhythm_output)
        env = {
            **os.environ,
            "BACKLOG_GATE_STATE": str(self.state),
            "BACKLOG_GATE_RHYTHM": str(self.rhythm),
            "BACKLOG_GATE_CLAUDE": str(self.claude),
        }
        return subprocess.run(
            [str(SCRIPT)], env=env, capture_output=True, text=True, check=False
        )

    def passes(self) -> list[str]:
        return self.calls.read_text().splitlines() if self.calls.exists() else []


def test_a_new_action_starts_a_fresh_sonnet_pass(tmp_path: Path) -> None:
    gate = Gate(tmp_path)
    proc = gate.run(_rhythm("PR #939 rework_review"))
    assert proc.returncode == 0, proc.stderr
    [call] = gate.passes()
    assert call.startswith("-p /backlog ")
    assert "--model sonnet" in call
    assert "--max-budget-usd 3" in call


def test_the_same_actions_next_hour_cost_nothing(tmp_path: Path) -> None:
    """Escalations stay due until the maintainer acts; repeating them must not
    buy a model pass every hour."""
    gate = Gate(tmp_path)
    gate.run(_rhythm("441 escalated", "PR #939 rework_review"))
    gate.run(_rhythm("441 escalated", "PR #939 rework_review"))
    assert len(gate.passes()) == 1


def test_day_counts_in_why_lines_are_not_a_change(tmp_path: Path) -> None:
    gate = Gate(tmp_path)
    gate.run(_rhythm("777 park", why_days=14))
    gate.run(_rhythm("777 park", why_days=15))
    assert len(gate.passes()) == 1


def test_an_added_action_starts_a_pass(tmp_path: Path) -> None:
    gate = Gate(tmp_path)
    gate.run(_rhythm("441 escalated"))
    gate.run(_rhythm("441 escalated", "PR #961 request_review"))
    assert len(gate.passes()) == 2


def test_a_resolved_action_does_not_start_a_pass(tmp_path: Path) -> None:
    gate = Gate(tmp_path)
    gate.run(_rhythm("441 escalated", "777 park"))
    gate.run(_rhythm("441 escalated"))
    assert len(gate.passes()) == 1


def test_a_resolved_action_that_recurs_is_new_again(tmp_path: Path) -> None:
    gate = Gate(tmp_path)
    gate.run(_rhythm("PR #939 request_review"))
    gate.run(_rhythm())
    gate.run(_rhythm("PR #939 request_review"))
    assert len(gate.passes()) == 2


def test_a_newer_reply_on_a_listed_issue_starts_a_pass(tmp_path: Path) -> None:
    """A second reply on an issue still listed for the first one is new
    evidence (#983); the same reply an hour later is not."""
    gate = Gate(tmp_path)
    gate.run(_rhythm("880 unanswered_reply @2026-12-15T11:57:00Z"))
    gate.run(_rhythm("880 unanswered_reply @2026-12-15T11:57:00Z"))
    assert len(gate.passes()) == 1
    gate.run(_rhythm("880 unanswered_reply @2026-12-18T08:00:00Z"))
    assert len(gate.passes()) == 2


def test_nothing_due_costs_nothing(tmp_path: Path) -> None:
    gate = Gate(tmp_path)
    proc = gate.run("RHYTHM: nothing due.\n  WIP 1/3\n")
    assert proc.returncode == 0
    assert gate.passes() == []


def test_a_failed_pass_is_retried_next_hour(tmp_path: Path) -> None:
    gate = Gate(tmp_path)
    gate.claude_rc.write_text("1")
    assert gate.run(_rhythm("PR #939 rework_review")).returncode == 1
    gate.claude_rc.write_text("0")
    gate.run(_rhythm("PR #939 rework_review"))
    assert len(gate.passes()) == 2


def test_a_failed_rhythm_pass_starts_no_session(tmp_path: Path) -> None:
    """#958: the rhythm query failed on every pass. That must surface as a
    failure in the log, never as a paid pass acting on no evidence."""
    gate = Gate(tmp_path)
    gate.rhythm_rc.write_text("1")
    proc = gate.run("RHYTHM: backlog-digest.sh failed -- no actions computed\n")
    assert proc.returncode == 1
    assert gate.passes() == []
    assert "rhythm failed" in (gate.state / "gate.log").read_text()


def test_a_pass_still_running_is_not_joined(tmp_path: Path) -> None:
    gate = Gate(tmp_path)
    gate.state.mkdir()
    (gate.state / "lock").mkdir()
    (gate.state / "lock" / "pid").write_text(str(os.getpid()))  # alive
    proc = gate.run(_rhythm("PR #939 rework_review"))
    assert proc.returncode == 0
    assert gate.passes() == []
    assert (gate.state / "lock").exists(), "another pass's lock must survive"


def test_a_lock_left_by_a_dead_pass_is_taken_over(tmp_path: Path) -> None:
    """A pass killed mid-run (shutdown, SIGKILL) never runs its EXIT trap. Its
    lock must not stop the gate for good."""
    gate = Gate(tmp_path)
    gate.state.mkdir()
    (gate.state / "lock").mkdir()
    dead = subprocess.run(["/bin/sh", "-c", "echo $$"], capture_output=True, text=True)
    (gate.state / "lock" / "pid").write_text(dead.stdout.strip())
    assert gate.run(_rhythm("PR #939 rework_review")).returncode == 0
    assert len(gate.passes()) == 1
    assert not (gate.state / "lock").exists()


def test_a_pass_that_keeps_failing_is_not_bought_every_hour(tmp_path: Path) -> None:
    """An expired login or a budget cap hit every time fails the same way each
    tick. Retry once, then give up until something new appears."""
    gate = Gate(tmp_path)
    gate.claude_rc.write_text("1")
    for _ in range(4):
        gate.run(_rhythm("PR #939 rework_review"))
    assert len(gate.passes()) == 2
    assert "GAVE UP" in (gate.state / "gate.log").read_text()
    gate.run(_rhythm("PR #939 rework_review", "PR #961 request_review"))
    assert len(gate.passes()) == 3, "a new action is worth trying again"


def test_an_unknown_tooling_freshness_is_logged_not_fast_forwarded(
    tmp_path: Path,
) -> None:
    """Only a behind-count triggers the fetch + fast-forward; a check that
    could not run is surfaced in the log instead."""
    gate = Gate(tmp_path)
    line = "  TOOLING freshness unknown -- gh api could not list main commits"
    gate.run(f"RHYTHM: nothing due.\n  WIP 1/3\n{line}\n")
    log = (gate.state / "gate.log").read_text()
    assert line in log
    assert "fast-forwarded" not in log and "STALE TOOLING" not in log
