"""Bounded OpenAI retries, reused from OpenRSI-Index checks/openai_retry.py."""

from __future__ import annotations

import asyncio
import email.utils
import math
import random
import re
import sys
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar

from openai import APIConnectionError, APIStatusError
from automation.runner.provider_errors import failure_kind

INITIAL_DELAY_SECONDS = 5
MAX_DELAY_SECONDS = 300
MAX_RETRIES = 12
RETRY_WINDOW_SECONDS = 1800
FALLBACK_AFTER_502_ERRORS = 3
_PERMANENT_QUOTA_CODES = {
    "insufficient_quota", "billing_hard_limit_reached", "billing_not_active",
    "usage_limit_reached",
}
_T = TypeVar("_T")


def _seconds(value: object) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _server_delay(error: APIStatusError) -> float:
    headers = error.response.headers
    waits = [0.0]
    milliseconds = _seconds(headers.get("retry-after-ms"))
    if milliseconds is not None:
        waits.append(milliseconds / 1000)
    value = headers.get("retry-after")
    seconds = _seconds(value)
    if seconds is not None:
        waits.append(seconds)
    elif value:
        try:
            waits.append(max(0, email.utils.parsedate_to_datetime(value).timestamp() - time.time()))
        except (TypeError, ValueError, OverflowError):
            pass
    # Some token-limit responses supply the cooldown only in the error message.
    hint = re.search(r"try again in\s+([0-9]+(?:\.[0-9]+)?)s\b", error.message, re.I)
    if hint:
        seconds = _seconds(hint.group(1))
        if seconds is not None:
            waits.append(seconds)
    return max(waits)


def _retry_wait(error: APIConnectionError | APIStatusError, attempt: int, deadline: float) -> float | None:
    status = getattr(error, "status_code", None)
    if isinstance(error, APIStatusError):
        if failure_kind(error) in {"provider_refusal", "provider_authentication", "provider_quota"}:
            return None
        # Quota/billing errors also use 429, but waiting cannot repair them.
        if status == 429:
            if error.code in _PERMANENT_QUOTA_CODES or error.type in _PERMANENT_QUOTA_CODES:
                return None
        elif status not in (408, 409) and not 500 <= status <= 599:
            return None
    if attempt >= MAX_RETRIES:
        return None
    backoff = min(INITIAL_DELAY_SECONDS * 2**attempt, MAX_DELAY_SECONDS)
    server_delay = _server_delay(error) if isinstance(error, APIStatusError) else 0
    wait = max(backoff, server_delay) + random.uniform(0, 1)
    if time.monotonic() + wait >= deadline:
        return None
    print(
        f"OpenAI temporary error (status={status}, code omitted); "
        f"retry {attempt + 1}/{MAX_RETRIES} in {wait:.2f}s.",
        file=sys.stderr, flush=True,
    )
    return wait


def retry_openai(
    call: Callable[[], _T],
    *,
    fallback_call: Callable[[], _T] | None = None,
    fallback_after_502: int = FALLBACK_AFTER_502_ERRORS,
    fallback_label: str = "fallback judge",
) -> _T:
    """Retry transient errors, then optionally switch after repeated generic 502s."""
    deadline = time.monotonic() + RETRY_WINDOW_SECONDS
    consecutive_502 = 0
    for attempt in range(MAX_RETRIES + 1):
        try:
            return call()
        except (APIConnectionError, APIStatusError) as error:
            if isinstance(error, APIStatusError) and error.status_code == 502:
                if failure_kind(error) == "provider_transient":
                    consecutive_502 += 1
                    if fallback_call is not None and consecutive_502 > fallback_after_502:
                        print(
                            "OpenAI temporary error (status=502) persisted after "
                            f"{consecutive_502} responses; switching to {fallback_label}.",
                            file=sys.stderr,
                            flush=True,
                        )
                        return retry_openai(fallback_call)
                else:
                    consecutive_502 = 0
            else:
                consecutive_502 = 0
            wait = _retry_wait(error, attempt, deadline)
            if wait is None:
                raise
            time.sleep(wait)
            if time.monotonic() >= deadline:
                raise
    raise AssertionError("unreachable retry state")


async def async_retry_openai(
    call: Callable[[], Awaitable[_T]],
    *,
    fallback_call: Callable[[], Awaitable[_T]] | None = None,
    fallback_after_502: int = FALLBACK_AFTER_502_ERRORS,
    fallback_label: str = "fallback judge",
) -> _T:
    """Async equivalent; never block the event loop during backoff."""
    deadline = time.monotonic() + RETRY_WINDOW_SECONDS
    consecutive_502 = 0
    for attempt in range(MAX_RETRIES + 1):
        try:
            return await call()
        except (APIConnectionError, APIStatusError) as error:
            if isinstance(error, APIStatusError) and error.status_code == 502:
                if failure_kind(error) == "provider_transient":
                    consecutive_502 += 1
                    if fallback_call is not None and consecutive_502 > fallback_after_502:
                        print(
                            "OpenAI temporary error (status=502) persisted after "
                            f"{consecutive_502} responses; switching to {fallback_label}.",
                            file=sys.stderr,
                            flush=True,
                        )
                        return await async_retry_openai(fallback_call)
                else:
                    consecutive_502 = 0
            else:
                consecutive_502 = 0
            wait = _retry_wait(error, attempt, deadline)
            if wait is None:
                raise
            await asyncio.sleep(wait)
            if time.monotonic() >= deadline:
                raise
    raise AssertionError("unreachable retry state")
