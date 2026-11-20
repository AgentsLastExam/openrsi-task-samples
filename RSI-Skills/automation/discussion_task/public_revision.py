from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from .models import TaskState

_COMMIT = re.compile(r"[0-9a-f]{40}\Z")


def _existing_public_commit(state_path: Path) -> str:
    try:
        value = json.loads(state_path.read_text(encoding="utf-8"))
        state = TaskState.from_dict(value)
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        TypeError,
        ValueError,
    ) as error:
        raise ValueError("existing State must contain a valid state.json") from error
    return state.public.commit


def select_public_commit(
    *,
    state_path: Path,
    branch_existed: bool,
    remote_main_commit: str,
) -> str:
    if branch_existed:
        return _existing_public_commit(state_path)
    if state_path.exists():
        raise ValueError("new State branch must not already contain state.json")
    if _COMMIT.fullmatch(remote_main_commit) is None:
        raise ValueError("Public main revision must be an exact lowercase commit")
    return remote_main_commit


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument(
        "--branch-existed",
        required=True,
        choices=("true", "false"),
    )
    parser.add_argument("--remote-main-commit", required=True)
    return parser


def main() -> None:
    parser = _parser()
    args = parser.parse_args()
    try:
        commit = select_public_commit(
            state_path=args.state,
            branch_existed=args.branch_existed == "true",
            remote_main_commit=args.remote_main_commit,
        )
    except ValueError as error:
        parser.error(str(error))
    print(commit)


if __name__ == "__main__":
    main()
