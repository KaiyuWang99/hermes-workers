"""Stop every agy under this Hermes root once Google denies it access.

A 403 can mean a suspended account or something narrower, such as one model that the
plan lacks. No list says which texts mean a suspension, so every 403 stops all cards
until an operator has looked.
"""

from __future__ import annotations

import re
from pathlib import Path

from ..config import hermes_root

_DENIAL = re.compile(r"\bError 403\b|terms of service", re.IGNORECASE)


class AccessDenied(RuntimeError):
    """Google denied access, so agy may not start or go on."""


def denial_file() -> Path:
    return hermes_root() / "state" / "antigravity-denied.txt"


def require_access() -> None:
    """Raise if any card or check under this Hermes root has seen Google deny access."""
    marker = denial_file()
    try:
        denial = marker.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return
    raise AccessDenied(
        f"Google denied Antigravity access: {denial} No card starts until you have "
        f"checked the account and deleted {marker}."
    )


def check_failure(failure: str) -> None:
    """Publish a denial at once, so that it also stops the other cards."""
    if _DENIAL.search(failure):
        marker = denial_file()
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(failure + "\n", encoding="utf-8")
        require_access()
