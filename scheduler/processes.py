"""The scheduler and its workers as real processes, and what can happen to a process.

The tests, the demo and the drills all start them through here.
"""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent
# Starting programs from one that uses gRPC. It never forks to go on in the copy, so no help needed,
# and no messages about it.
os.environ.setdefault("GRPC_ENABLE_FORK_SUPPORT", "0")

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


def worker(address: str, name: str, log: Path, seconds: float = 0.0, npm: str = "") -> Process:
    command = [sys.executable, "-m", "scheduler.worker", address, name, str(log), str(seconds)]
    return Process(command + ([npm] if npm else []))
