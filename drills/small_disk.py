"""A disk of its own for one drill, so that filling it up hurts nobody else. Only on a Mac.

The disk is a file, and macOS treats it as a disk. It needs no special rights. The same on Linux
would need root.
"""

from __future__ import annotations

import errno
import gc
import os
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

MEGABYTES = 300


@contextmanager
def small_disk(home: Path) -> Iterator[Path]:
    image, disk = home / "disk.dmg", home / "disk"
    disk.mkdir()
    make = ["hdiutil", "create", "-quiet", "-size", f"{MEGABYTES}m", "-fs", "APFS"]
    subprocess.run([*make, "-volname", "feedlag-drill", str(image)], check=True)
    attach = ["hdiutil", "attach", "-quiet", "-nobrowse", "-mountpoint", str(disk), str(image)]
    subprocess.run(attach, check=True)
    try:
        yield disk
    finally:
        gc.collect()  # our own open files would keep the disk busy
        for _ in range(20):
            if subprocess.run(["hdiutil", "detach", "-quiet", str(disk)]).returncode == 0:
                break
            time.sleep(1)


def fill_up(filler: Path) -> None:
    """Until not one byte fits on this disk."""
    with filler.open("ab", buffering=0) as file:
        for size in (1 << 20, 4096, 1):
            while True:
                try:
                    file.write(b"x" * size)
                    os.fsync(file.fileno())
                except OSError as error:
                    if error.errno != errno.ENOSPC:
                        raise
                    break
