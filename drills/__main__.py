"""Break the pipeline on purpose, wait until it has recovered, and count what was lost.

python -m drills kill-worker --times 20
python -m drills stop-database --seconds 120
"""

from __future__ import annotations

import argparse
import json
import shutil
import signal
import sys
import tempfile
from pathlib import Path

from .breaks import DRILLS
from .drill import run


def main() -> int:
    cli = argparse.ArgumentParser(
        prog="python -m drills",
        description=__doc__,
        formatter_class=argparse.RawTextHelpFormatter,
        epilog="\n".join(f"{name:14} {d.strike.__doc__}" for name, d in DRILLS.items()),
    )
    cli.add_argument("drill", choices=DRILLS)
    cli.add_argument("--times", type=int, default=1, help="break it this often in one run")
    cli.add_argument("--seconds", type=float, help="how long it stays broken")
    cli.add_argument("--speed", type=float, default=1.0, help="run every wait this much faster")
    cli.add_argument("--workers", type=int, default=3)
    cli.add_argument("--seed", type=int, default=1, help="for the traffic and the moments")
    cli.add_argument("--careless", action="store_true", help="use the worker that must fail this")
    cli.add_argument("--aws", action="store_true", help="queue and ledger on a stand-in for AWS")
    cli.add_argument("--save", type=Path, help="add the result to this file, one JSON per line")
    given = cli.parse_args()

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))  # so that everything we started stops
    home = Path(tempfile.mkdtemp(prefix="feedlag-drill-"))
    result = run(
        DRILLS[given.drill],
        home,
        times=given.times,
        seconds=given.seconds,
        speed=given.speed,
        workers=given.workers,
        seed=given.seed,
        careless=given.careless,
        aws=given.aws,
    )
    print(result, flush=True)
    if given.save:
        line = {"at": result.at, "drill": given.drill, "seed": given.seed, "aws": given.aws}
        line |= result.body()
        with given.save.open("a") as file:
            file.write(json.dumps(line) + "\n")
    clean = result.recovered_in is not None and not result.lost and not result.wrong
    if clean:
        shutil.rmtree(home)
    else:
        print(f"what the programs said is in {home}", file=sys.stderr)
    return 0 if clean else 1


if __name__ == "__main__":
    sys.exit(main())
