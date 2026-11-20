"""Repository reference parsing shared with General checks/rubric_review.py.

Source: OpenRSI-Index 8d170deed4591fc7e4306f2d86ff4d9bcffd1288.
Preserve explicit revisions and evidence paths, including Markdown table fields.
This parser does not require a repository for Science proposals.
"""
from __future__ import annotations

import re
from typing import NamedTuple
from urllib.parse import unquote

class RepositoryReference(NamedTuple):
    owner: str
    repo: str
    ref: str | None
    paths: tuple[str, ...]


_GITHUB_REPO_RE = re.compile(
    r"https://github\.com/(?P<owner>[A-Za-z0-9_.-]+)/"
    r"(?P<repo>[A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)


_REPOSITORY_URL_FIELD_RE = re.compile(
    r"(?im)^[ \t]*(?:[-*][ \t]*)?Repository[ \t]+URL[^:\n]*:[ \t]*"
    r"(?P<value>[^\n]*)$"
)


_GITHUB_BLOB_RE = re.compile(
    r"https://github\.com/(?P<owner>[A-Za-z0-9_.-]+)/"
    r"(?P<repo>[A-Za-z0-9_.-]+?)(?:\.git)?/blob/"
    r"(?P<tail>[^\s)>'\"]+)",
    re.IGNORECASE,
)


_REF_FIELD_RE = re.compile(
    r"(?im)^[ \t]*(?:[-*][ \t]*)?"
    r"(?:Exact[ \t]+(?:commit(?:/tag)?|commit[ \t]+or[ \t]+tag|ref|tag)"
    r"|Repository[ \t]+ref)[^:\n]*:[ \t]*(?P<value>[^\n]*)$"
)


_PATH_FIELD_RE = re.compile(
    r"(?im)^[ \t]*(?:[-*][ \t]*)?Repository[ \t]+evidence[ \t]+paths?"
    r"[^:\n]*:[ \t]*(?P<value>[^\n]*)$"
)


_MARKDOWN_LINK_RE = re.compile(r"\[([^\]\n]+)\]\([^\)\n]+\)")


def _repository_field_value(text: str, pattern: re.Pattern[str]) -> str | None:
    """Read a legacy field line or a field/value pair in a Markdown table."""
    match = pattern.search(text)
    if match:
        return match.group("value")
    for line in text.splitlines():
        cells = re.split(r"(?<!\\)\|", line)
        for label, value in zip(cells, cells[1:]):
            label = label.strip(" \t`*_").rstrip(":")
            match = pattern.fullmatch(f"{label}: {value.strip()}")
            if match:
                return match.group("value")
    return None


def _clean_field_value(value: str) -> str | None:
    # The template allows branch provenance before the resolved immutable SHA.
    sha = re.search(r"\b[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?\b", value)
    if sha:
        return sha.group()
    # A formatted ref can be followed by explanatory prose. An unformatted
    # multi-word field is not a ref: taking its first word turns placeholders
    # such as "Pinned at submission" into a nonexistent branch named "Pinned".
    explicit = re.search(r"`([^`\n]+)`", value) or _MARKDOWN_LINK_RE.search(value)
    if explicit:
        value = explicit.group(1)
    cleaned = unquote(value.strip().strip("`*_ ").rstrip(",.;"))
    if not cleaned or cleaned.lower() in {"-", "n/a", "none", "tbd"}:
        return None
    return None if re.search(r"\s", cleaned) else cleaned


def _clean_repo_path(value: str) -> str | None:
    path = unquote(value.strip().strip("`*_ ").rstrip(",.;:"))
    path = path.removeprefix("./").lstrip("/")
    if not path or path.startswith(("http://", "https://")):
        return None
    if any(part in {"", ".", ".."} for part in path.split("/")):
        return None
    return path


def parse_repository_reference(text: str) -> RepositoryReference | None:
    """Parse the official GitHub repository, exact ref, and evidence paths."""
    repository_field = _repository_field_value(text, _REPOSITORY_URL_FIELD_RE)
    if repository_field is not None:
        repo_match = _GITHUB_REPO_RE.search(repository_field)
        if repo_match is None:
            return None
    else:
        repo_match = next(
            (
                match
                for match in _GITHUB_REPO_RE.finditer(text)
                if not (
                    match.group("owner").lower() == "user-attachments"
                    and match.group("repo").lower() == "assets"
                )
            ),
            None,
        )
    if repo_match is None:
        return None

    owner = repo_match.group("owner")
    repo = repo_match.group("repo").removesuffix(".git")

    ref_value = _repository_field_value(text, _REF_FIELD_RE)
    ref = _clean_field_value(ref_value) if ref_value is not None else None

    paths: list[str] = []
    path_value = _repository_field_value(text, _PATH_FIELD_RE)
    if path_value:
        legacy_paths = _PATH_FIELD_RE.search(text) is not None
        # Linked files are collected below after matching their repository/ref.
        path_value = _MARKDOWN_LINK_RE.sub("", path_value)
        for item in re.split(r"[,;]|<br\s*/?>", path_value, flags=re.IGNORECASE):
            quoted_paths = re.findall(r"`([^`\n]*[/.][^`\n]+)`", item)
            for candidate in quoted_paths or [item]:
                if not (legacy_paths or quoted_paths) and re.search(
                    r"\s", candidate.strip()
                ):
                    continue
                path = _clean_repo_path(candidate)
                if path and path not in paths:
                    paths.append(path)

    for blob_match in _GITHUB_BLOB_RE.finditer(text):
        blob_repo = blob_match.group("repo").removesuffix(".git")
        if blob_match.group("owner").lower() != owner.lower():
            continue
        if blob_repo.lower() != repo.lower():
            continue
        if ref is None:
            continue
        blob_tail = unquote(blob_match.group("tail"))
        ref_prefix = f"{ref}/"
        if not blob_tail.startswith(ref_prefix):
            continue
        path = _clean_repo_path(blob_tail.removeprefix(ref_prefix))
        if path and path not in paths:
            paths.append(path)

    return RepositoryReference(owner, repo, ref, tuple(paths))
