"""Trusted, allowlisted Discussion origins; selected once per worker process.

The workflow supplies RSI_SOURCE_REPOSITORY from its validated event. No proposal,
Agent result or generated file can change it. Index remains the default for old
jobs and state. Public Harness provenance is independently pinned to Index.
"""
from dataclasses import dataclass
import os

@dataclass(frozen=True)
class SourceProfile:
    repository: str
    category: str
    state_prefix: str
    task_prefix: str

    @property
    def name(self) -> str:
        return self.repository.split("/", 1)[1]

    def state_branch(self, number: int) -> str:
        if type(number) is not int or number < 1:
            raise ValueError("invalid Discussion number")
        return f"{self.state_prefix}/{number}"

PROFILES = {
    "OpenRSI-Foundation/OpenRSI-Index": SourceProfile(
        "OpenRSI-Foundation/OpenRSI-Index", "Task Ideas", "discussion", ""),
    "OpenRSI-Foundation/OpenRSI-X": SourceProfile(
        "OpenRSI-Foundation/OpenRSI-X", "Ideas", "science-x/discussion", "x-"),
}

def profile(repository: str | None = None) -> SourceProfile:
    name = repository if repository is not None else os.environ.get(
        "RSI_SOURCE_REPOSITORY", "OpenRSI-Foundation/OpenRSI-Index")
    if name not in PROFILES:
        raise ValueError("unsupported Discussion source repository")
    return PROFILES[name]

SOURCE = profile()
