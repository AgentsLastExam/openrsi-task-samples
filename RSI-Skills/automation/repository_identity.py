"""Canonical identities for records persisted before the GitHub renames."""

PUBLIC_REPOSITORY = "OpenRSI-Foundation/OpenRSI-Index"
LEGACY_PUBLIC_REPOSITORIES = (
    "RSI-Index/RSI-Index-Public",
    "RSI-Index/RSIs-First-Exam",
    "OpenRSI-Foundation/RSI-Index-Public",
    "OpenRSI-Foundation/RSIs-First-Exam",
)
_RENAMED_REPOSITORIES = {
    **dict.fromkeys(LEGACY_PUBLIC_REPOSITORIES, PUBLIC_REPOSITORY),
    "RSI-Index/RSI-Skills": "OpenRSI-Foundation/RSI-Skills",
    "RSI-Index/RSI-Task-State": "OpenRSI-Foundation/RSI-Task-State",
}


def canonical_repository(repository: str) -> str:
    return _RENAMED_REPOSITORIES.get(repository, repository)


def canonical_discussion_url(url: str, number: int) -> str:
    if url in {
        f"https://github.com/{repository}/discussions/{number}"
        for repository in LEGACY_PUBLIC_REPOSITORIES
    }:
        return f"https://github.com/{PUBLIC_REPOSITORY}/discussions/{number}"
    return url


def canonical_task_url(url: str | None, repository_name: str | None) -> str | None:
    if repository_name and url == f"https://github.com/RSI-Index/{repository_name}":
        return f"https://github.com/OpenRSI-Foundation/{repository_name}"
    return url
