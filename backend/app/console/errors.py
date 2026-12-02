"""Refusals the console can show without a traceback."""

from __future__ import annotations


class ControlError(Exception):
    """A refusal with a message that is safe to print. It carries no response body."""
