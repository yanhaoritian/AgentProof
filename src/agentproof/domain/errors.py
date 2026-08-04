"""Errors raised by deterministic domain rules."""

from typing import Any


class InvalidStateTransition(ValueError):
    """A state edge or one of its mandatory guards is invalid."""

    def __init__(
        self,
        machine: str,
        current_state: Any,
        target_state: Any,
        *,
        reason: str | None = None,
    ) -> None:
        self.machine = machine
        self.current_state = current_state
        self.target_state = target_state
        self.reason = reason

        current = getattr(current_state, "value", current_state)
        target = getattr(target_state, "value", target_state)
        message = f"invalid {machine} state transition: {current!s} -> {target!s}"
        if reason:
            message = f"{message} ({reason})"
        super().__init__(message)
