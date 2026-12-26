"""How much slower than usual everything is, because a checker watches or the machine is small.

check.sh sets it for each build, and every wait and every deadline in these tests is multiplied by
it. What the tests claim stays the same.
"""

import os

SLOWER = float(os.environ.get("SLOWER", "1"))


def ms(seconds: float) -> int:
    """The same time as a setting for the scheduler."""
    return int(seconds * SLOWER * 1000)
