"""Turn a person's npm name into a mark that is always the same but cannot be turned back.

We need to know that "the same person published this" and "someone new published that". We do not
need to know who they are, and npm's terms do not allow copying people's names or addresses. The
mark is keyed: without the key, nobody can hash a list of known names and look for matches.
"""

from __future__ import annotations

import hashlib
import hmac


class People:
    """Makes the marks. One key for the whole deployment, kept outside the repository."""

    def __init__(self, key: bytes) -> None:
        if len(key) < 16:
            raise ValueError("the key for people's marks must be at least 16 bytes")
        self._key = key

    def mark(self, name: str) -> str:
        """16 hex characters. npm names ignore case, so the mark does too."""
        return hmac.new(self._key, name.strip().lower().encode(), hashlib.sha256).hexdigest()[:16]
