"""Print one `## <heading>` section of the PR body on stdin; nothing if absent.

Text inside HTML comments does not count, so a PR template's hints never read
as content. Shared by the PR-body gates so they agree on what "filled in" means.

Usage: printf '%s' "$PR_BODY" | python3 scripts/lib/pr-section.py "Local review"
"""

import re
import sys


def section(body: str, heading: str) -> str:
    text = body.replace("\r\n", "\n")  # web-editor bodies are CRLF
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    match = re.search(
        rf"^##[ \t]+{re.escape(heading)}[ \t]*$\n(.*?)(?=^#{{1,2}}[ \t]|\Z)",
        text,
        re.S | re.M | re.I,
    )
    return match.group(1).strip() if match else ""


if __name__ == "__main__":
    print(section(sys.stdin.read(), sys.argv[1]))
