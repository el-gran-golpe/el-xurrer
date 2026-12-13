"""Check the pull request title format without looking up the Notion task."""

import re
import sys

TITLE = re.compile(
    r"EGG-[1-9][0-9]* (?:feat|fix|chore|docs|refactor|perf|test|build|ci|style|revert): \S[^\r\n]*"
)


def check_title(title: str) -> None:
    if not TITLE.fullmatch(title):
        sys.exit(
            "::error::Expected EGG-<id> <type>: <summary>, e.g. EGG-134 ci: Protect main"
        )


if __name__ == "__main__":
    check_title(sys.argv[1])
