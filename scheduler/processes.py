"""The scheduler and its workers as real processes, and what can happen to a process.

The tests, the demo and the drills all start them through here.
"""

from __future__ import annotations

import os
import shlex
import signal
import struct
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).parent.parent
# Starting programs from one that uses gRPC. It never forks to go on in the copy, so no help needed,
# and no messages about it.
os.environ.setdefault("GRPC_ENABLE_FORK_SUPPORT", "0")

PUT, OUT, DONE = 1, 3, 5  # kinds of change, see src/change.h

PROGRAM = shlex.split(os.environ.get("SCHEDULER", str(ROOT / "scheduler/build/plain/scheduler")))


class Process:
    def __init__(self, command: list[str]) -> None:
        self.command = command
        self.start()

    def start(self) -> None:
        env = {**os.environ, "PYTHONPATH": f"{ROOT / 'src'}:{ROOT}"}
        self.process = subprocess.Popen(self.command, stdout=subprocess.PIPE, text=True, env=env)

    def kill(self) -> None:
        """kill -9. No goodbye, no clean-up."""
        self.process.kill()
        self.process.wait()

    def freeze(self) -> None:
        self.process.send_signal(signal.SIGSTOP)

    def thaw(self) -> None:
        self.process.send_signal(signal.SIGCONT)

    def stop(self) -> None:
        if self.process.poll() is None:
            self.thaw()
            self.kill()


class Scheduler(Process):
    """Comes back on the same port and the same journal every time."""

    def __init__(self, home: Path, program: list[str] = PROGRAM, **flags: object) -> None:
        self.journal, self.port, self.program = home / "journal", 0, program
        self.flags = [f"--{name}={value}" for name, value in flags.items()]
        super().__init__([])

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

    def start(self) -> None:
        self.command = [*self.program, f"--listen={self.address}", f"--journal={self.journal}"]
        self.command += self.flags
        super().start()
        assert self.process.stdout is not None
        self.said = self.process.stdout.readline().strip()  # one line, as soon as it is ready
        if not self.said:
            raise RuntimeError(f"the scheduler did not start: exit {self.process.wait()}")
        self.port = int(self.said.split(",")[0].removeprefix("port "))


def changes(journal: Path) -> Iterator[tuple[int, int, str]]:
    """What a scheduler wrote down: when, which kind of change, and for which package.

    Read without any help from the scheduler, so that it can be held against what others saw.
    """
    data, at, names = journal.read_bytes(), len("feedlag journal 2\n"), dict[int, str]()
    while at < len(data):
        _, _, length, now = struct.unpack_from("<8sIIq", data, at)
        at, end = at + 24, at + 24 + length
        while at < end:
            kind, slot, _, _ = struct.unpack_from("<BIqQ", data, at)
            at += 21
            if kind == PUT:
                [size] = struct.unpack_from("<I", data, at + 25)
                names[slot] = data[at + 29 : at + 29 + size].decode()
                at += 29 + size
            yield now, kind, names.get(slot, "")


def worker(address: str, name: str, log: Path, seconds: float = 0.0, npm: str = "") -> Process:
    command = [sys.executable, "-m", "scheduler.worker", address, name, str(log), str(seconds)]
    return Process(command + ([npm] if npm else []))
