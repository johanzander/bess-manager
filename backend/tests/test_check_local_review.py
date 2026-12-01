"""Tests for scripts/check-local-review.sh -- the CI gate that fails a fork PR
whose body has no filled-in `## Local review` section.

Fork PRs get no @claude-bot review, so the contributor's agent is asked (in
CLAUDE.md and the PR template) to run `/code-review` locally and report it.
The gate cannot prove the review ran; it only refuses an empty section.
"""

import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check-local-review.sh"
TEMPLATE = REPO_ROOT / ".github" / "pull_request_template.md"


def _check(body: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT)], input=body, capture_output=True, text=True
    )


@pytest.mark.parametrize(
    "body",
    [
        "## Local review\nRan /code-review: no findings\n",
        "## Summary\n- x\n\n## Local review\n\n3 findings, all fixed\n",
        "## local review\nRan /code-review, fixed 2\n",
        # Bodies written in GitHub's web editor arrive with CRLF endings.
        "## Summary\r\n- x\r\n\r\n## Local review\r\nno findings\r\n",
        # Filled section followed by another heading.
        "## Local review\nno findings\n\n## Notes\nmore\n",
        # A deeper sub-heading inside the section is still content.
        "## Local review\n### Findings\n- fixed retry bug\n",
    ],
)
def test_a_filled_section_passes(body: str) -> None:
    proc = _check(body)
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize(
    "body",
    [
        "",
        "## Summary\n- a change\n",
        "## Local review\n",
        "## Local review\n\n   \n",
        # Only the template's hint comment -- invisible on GitHub.
        "## Local review\n<!-- run /code-review -->\n",
        # Empty section; the text below belongs to the next heading.
        "## Local review\n\n## Test plan\n- ran it\n",
        # The phrase in prose is not the section.
        "I did a local review: fine\n",
        # A backticked or inline mention is not a heading.
        "see `## Local review` in the template\n",
    ],
)
def test_a_missing_or_empty_section_fails_and_says_how_to_fix_it(body: str) -> None:
    proc = _check(body)
    assert proc.returncode == 1
    assert "## Local review" in proc.stderr
    assert "/code-review" in proc.stderr


def test_the_untouched_pr_template_fails() -> None:
    template = TEMPLATE.read_text()
    assert _check(template).returncode == 1
    filled = template.rstrip("\n") + "\nRan /code-review: no findings\n"
    assert _check(filled).returncode == 0
