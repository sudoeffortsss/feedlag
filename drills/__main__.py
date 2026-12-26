"""Break the pipeline on purpose, wait until it has recovered, and count what was lost.

python -m drills kill-worker --times 20
python -m drills stop-database --seconds 120
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import sys
import tempfile
from pathlib import Path

from feedlag.config import Services, Settings

from .breaks import DRILLS
from .drill import run
from .stage import Setup


def main() -> int:
    cli = argparse.ArgumentParser(
        prog="python -m drills",
        description=__doc__,
        formatter_class=argparse.RawTextHelpFormatter,
        epilog="\n".join(
            f"{n:16}{(d.strike.__doc__ or '').split('.')[0]}." for n, d in DRILLS.items()
        ),
    )
    cli.add_argument("drill", choices=DRILLS)
    cli.add_argument("--times", type=int, default=1, help="break it this often in one run")
    cli.add_argument("--seconds", type=float, help="how long it stays broken")
    cli.add_argument("--speed", type=float, default=1.0, help="run every wait this much faster")
    cli.add_argument("--workers", type=int, default=3)
    cli.add_argument("--seed", type=int, default=1, help="for the traffic and the moments")
    cli.add_argument("--careless", action="store_true", help="use the worker that must fail this")
    cli.add_argument("--hasty", action="store_true", help="use one that keeps records too late")
    cli.add_argument("--aws", action="store_true", help="queue and ledger on a stand-in for AWS")
    cli.add_argument("--scheduler", type=Path, help="use this binary in place of the queue")
    cli.add_argument("--tape", type=Path, help="recorded traffic, see tools/tape.py")
    cli.add_argument("--keep", action="store_true", help="leave the logs and the data in place")
    cli.add_argument("--save", type=Path, help="add the result to this file, one JSON per line")
    given = cli.parse_args()

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))  # so that everything we started stops
    home = Path(tempfile.mkdtemp(prefix="feedlag-drill-"))
    setup = Setup(
        workers=given.workers,
        speed=given.speed,
        bad="careless" if given.careless else "hasty" if given.hasty else "",
        aws=given.aws,
        scheduler=given.scheduler,
        tape=given.tape,
    )
    result = run(
        DRILLS[given.drill],
        home,
        setup,
        times=given.times,
        seconds=given.seconds,
        seed=given.seed,
    )
    print(result, flush=True)
    if os.environ.get("FEEDLAG_TABLE"):  # the settings of a running pipeline: tell its status page
        Services(Settings.from_env()).ledger.keep_report("drill", result.at, result.body())
    if given.save:
        line = {"at": result.at, "drill": given.drill, "times": given.times, "seed": given.seed}
        line |= result.body()
        with given.save.open("a") as file:
            file.write(json.dumps(line) + "\n")
    clean = result.recovered_in is not None
    clean &= not (result.lost or result.wrong or result.unkept)
    if clean and not given.keep:
        shutil.rmtree(home)
    else:
        print(f"what the programs said is in {home}", file=sys.stderr)
    return 0 if clean else 1


if __name__ == "__main__":
    sys.exit(main())
