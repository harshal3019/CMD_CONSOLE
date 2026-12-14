"""Errors with a user-facing fix hint and a process exit code."""

from __future__ import annotations

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_BLOCKED = 2
EXIT_PARTIAL = 3


class SmartpmError(Exception):
    """An error shown to the user, with an optional exact fix command."""

    exit_code = EXIT_FAILED

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


class BlockedError(SmartpmError):
    """Install refused by the safety check or a pin."""

    exit_code = EXIT_BLOCKED
