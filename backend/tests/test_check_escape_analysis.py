"""Tests for scripts/check-escape-analysis.sh -- the CI gate that fails a fix PR
whose body does not say how the bug got past the process.
"""

import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check-escape-analysis.sh"
TEMPLATE = REPO_ROOT / ".github" / "pull_request_template.md"

FILLED = "## Escape analysis\n- Gate that failed: test gap\n"
PENDING = "## Escape analysis\npending Step 11\n\nRefs #1\n"


def _check(
    body: str, title: str = "fix: a bug (#1)", draft: bool = False
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), title, str(draft).lower()],
        input=body,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    "title", ["fix: a bug", "fix(ui): a bug", "fix!: a bug", "Fix #841: a bug"]
)
def test_every_fix_title_needs_the_section(title: str) -> None:
    proc = _check("## Summary\n- x\n", title)
    assert proc.returncode == 1
    assert "## Escape analysis" in proc.stderr
    assert _check(FILLED, title).returncode == 0


@pytest.mark.parametrize(
    "title", ["feat: fix nothing", "docs: fix a typo", "fixture: add a day", "release"]
)
def test_other_prs_are_not_gated(title: str) -> None:
    proc = _check("## Summary\n- x\n", title)
    assert proc.returncode == 0, proc.stderr


def test_the_pending_stub_is_accepted_only_while_draft() -> None:
    assert _check(PENDING, draft=True).returncode == 0
    ready = _check(PENDING, draft=False)
    assert ready.returncode == 1
    assert "pending Step 11" in ready.stderr


def test_a_draft_still_needs_the_section() -> None:
    assert _check("## Summary\n- x\n", draft=True).returncode == 1


def test_the_untouched_pr_template_fails() -> None:
    assert _check(TEMPLATE.read_text()).returncode == 1
