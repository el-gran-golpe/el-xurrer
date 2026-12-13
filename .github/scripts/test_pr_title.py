import pytest

from pr_title import check_title


@pytest.mark.parametrize(
    "kind", "feat fix chore docs refactor perf test build ci style revert".split()
)
def test_positive_id_and_supported_types(kind):
    check_title(f"EGG-134 {kind}: Include the change")


@pytest.mark.parametrize(
    "title",
    [
        "EGG-0 ci: Zero",
        "EGG-01 ci: Leading zero",
        "EGG-١ ci: Non-ASCII digits",
        "EGG-134 some: Unknown",
        "egg-134 ci: Case",
        "EGG-134 ci:  ",
        "EGG-134 ci:no space",
        "EGG-134 ci: First\nsecond",
        "feat: Missing ID",
    ],
)
def test_invalid_title_reports_expected_format(title):
    with pytest.raises(SystemExit, match="EGG-<id> <type>: <summary>"):
        check_title(title)
