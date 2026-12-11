"""Contract-level errors.

Backends translate their driver exceptions into these three types so callers
never import ``aiosqlite`` or ``asyncpg`` errors:

* ``NotFound``       -- the row the caller addressed does not exist;
* ``Conflict``       -- unique / limit / state conflict (retryable only after
  the caller changes something, e.g. a used invite code or the 10-orgs limit);
* ``Unavailable``    -- backend is down / timed out; safe to treat as degraded.

Everything derives from ``ContractError``; callers may catch that one type.
"""

from __future__ import annotations


class ContractError(Exception):
    """Base class for every store-level failure."""


class NotFound(ContractError):
    """Requested entity is absent (``get`` returned nothing where a row is required)."""


class Conflict(ContractError):
    """Uniqueness, quota or state-machine conflict."""


class Unavailable(ContractError):
    """Backend unreachable, overloaded or timed out -- degrade, do not crash."""


class ValidationFailed(ContractError):
    """Value violates a CHECK constraint (bad enum, negative duration...)."""


__all__ = [
    "Conflict",
    "ContractError",
    "NotFound",
    "Unavailable",
    "ValidationFailed",
]
