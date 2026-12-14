"""Process-wide import token (V35-08 片 1b, design §11).

One semantics only: **refuse, never wait**. The event loop is single-threaded, so
a module-level holder is atomic with respect to other coroutines — and because
the holder takes the token *before* its first ``await`` and releases it in
``finally``, the interval covers the whole asynchronous operation (D25): a
``wait_idle`` or a slow ``on_load`` cannot be interleaved with an install.

The per-plugin "busy" set stays where it was in 片 1: :class:`PluginManager`.
Two places for one bit would be one place too many, so this module owns only the
install token, and the manager consults it.
"""

from __future__ import annotations

__all__ = ["acquire", "release", "holder", "busy", "reset"]

#: Who holds the install token (a request label, for messages and tests).
_HOLDER: str | None = None


def holder() -> str | None:
    """The current holder's label, or None when no install is running."""
    return _HOLDER


def busy() -> bool:
    """True while any import/rollback/uninstall holds the token."""
    return _HOLDER is not None


def acquire(label: str) -> bool:
    """Take the token. False means "someone else is installing" — never wait."""
    global _HOLDER
    if _HOLDER is not None:
        return False
    _HOLDER = label
    return True


def release(label: str) -> None:
    """Release the token; a stale label cannot release someone else's."""
    global _HOLDER
    if label == _HOLDER:
        _HOLDER = None


def reset() -> None:
    """Test helper: forget the holder (never called from production paths)."""
    global _HOLDER
    _HOLDER = None
