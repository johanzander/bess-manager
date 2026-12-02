"""Tests for scripts/check-local-review.sh -- the CI gate that fails a PR that
changes code when its body has no filled-in `## Local review` section.

Every code PR is reviewed by its author's agent before it opens (CLAUDE.md,
implement-issue Step 6), so findings land before the PR instead of across
Stage 4 review rounds. The gate cannot prove the review ran; it only refuses
an empty section. PRs that touch no source file are not gated.
"""

import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check-local-review.sh"
TEMPLATE = REPO_ROOT / ".github" / "pull_request_template.md"

CODE_PR = ["core/bess/huawei_controller.py", "CHANGELOG.md"]


def _check(
    body: str, changed: list[str], tmp_path: Path
) -> subprocess.CompletedProcess[str]:
    files = tmp_path / "changed-files"
    files.write_text("".join(f"{p}\n" for p in changed))
    return subprocess.run(
        ["bash", str(SCRIPT), str(files)], input=body, capture_output=True, text=True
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
def test_a_code_pr_with_a_filled_section_passes(body: str, tmp_path: Path) -> None:
    proc = _check(body, CODE_PR, tmp_path)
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
def test_a_code_pr_without_a_filled_section_fails_and_says_how_to_fix_it(
    body: str, tmp_path: Path
) -> None:
    proc = _check(body, CODE_PR, tmp_path)
    assert proc.returncode == 1
    assert "## Local review" in proc.stderr
    assert "/code-review" in proc.stderr


@pytest.mark.parametrize(
    "path",
    [
        "backend/app.py",
        "frontend/src/components/Chart.tsx",
        "frontend/src/lib/sensorDefinitions.ts",
        "scripts/check-pr-linkage.sh",
        "scripts/lib/pr-linkage.jq",
        "e2e/tests/settings.spec.ts",
    ],
)
def test_each_source_file_type_counts_as_code(path: str, tmp_path: Path) -> None:
    assert _check("## Summary\n- x\n", [path], tmp_path).returncode == 1


@pytest.mark.parametrize(
    "changed",
    [
        # Stable release: version bump + changelog.
        ["bess_manager/config.yaml", "CHANGELOG.md"],
        # Docs and agent guidance.
        ["docs/agents/rules.md", "CLAUDE.md", ".claude/skills/release/SKILL.md"],
        # CI / config chores.
        [".github/workflows/ci.yml", "pyproject.toml", "frontend/package.json"],
    ],
)
def test_a_pr_touching_no_code_is_not_gated(changed: list[str], tmp_path: Path) -> None:
    proc = _check("## Summary\n- chore\n", changed, tmp_path)
    assert proc.returncode == 0, proc.stderr


def test_the_untouched_pr_template_fails(tmp_path: Path) -> None:
    template = TEMPLATE.read_text()
    assert _check(template, CODE_PR, tmp_path).returncode == 1
    filled = template.rstrip("\n") + "\nRan /code-review: no findings\n"
    assert _check(filled, CODE_PR, tmp_path).returncode == 0
