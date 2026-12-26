"""Run the same job in several places. Compare how fast it starts, how fast it works, and the price.

    python -m compare.measure run local --times 5
    python -m compare.measure run google azure --times 5
    python -m compare.measure show

`run` adds one line for each run to results.jsonl. `show` makes a table of them. A cloud has to be
built first, see README.md.
"""

from __future__ import annotations

import argparse
import json
import shlex
import statistics
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

HERE = Path(__file__).parent
RESULTS = HERE / "results.jsonl"
PROCESSORS, GIB = 1, 2  # what the job gets in every cloud, see infra/google and infra/azure
PATIENCE = 600.0  # seconds until a run that has not reported counts as failed

Shell = Callable[[str], str]


def shell(command: str) -> str:
    done = subprocess.run(["bash", "-c", command], capture_output=True, text=True, cwd=HERE.parent)
    if done.returncode:
        raise RuntimeError(f"{command}\n{done.stderr.strip()}")
    return done.stdout


def reports(log: Any) -> list[dict[str, Any]]:
    """The job's own lines, however deep a cloud has wrapped them."""
    if isinstance(log, dict):
        return [log] if "feedlag" in log else [x for v in log.values() for x in reports(v)]
    if isinstance(log, list):
        return [x for v in log for x in reports(v)]
    if not isinstance(log, str) or '"feedlag' not in log.replace("\\", ""):
        return []
    try:
        return reports(json.loads(log))
    except json.JSONDecodeError:
        lines = log.splitlines()
        return [x for line in lines for x in reports(line)] if len(lines) > 1 else []


def one_run(
    place: dict[str, str], shell: Shell, seconds: float, now: Callable[[], float]
) -> dict[str, Any]:
    # A command line tool needs a second or two for itself. A question that changes nothing shows
    # how long, and that is not the cloud's fault.
    before = now()
    shell(place["ask"])
    asked = now()
    tool = asked - before
    try:
        shell(place["start"])
        while True:
            heard = [x for x in reports(shell(place["log"])) if x["at"] >= asked]
            by_name = {x["feedlag"]: x for x in heard if x["run"] == heard[0]["run"]}
            if "done" in by_name:
                break
            if now() > asked + seconds + PATIENCE:
                raise RuntimeError(
                    f"no result after {now() - asked:.0f} seconds, only {[*by_name]}"
                )
            time.sleep(1)
    finally:
        shell(place["stop"])
    up, ready, done = by_name["up"], by_name["ready"], by_name["done"]
    return {
        "started_in": round(up["at"] - asked - tool, 2),
        "loaded_in": round(ready["at"] - up["at"], 2),
        "tool": round(tool, 2),
        **{k: v for k, v in done.items() if k not in ("feedlag", "run", "at")},
    }


def dollars_per_million(place: dict[str, Any], per_second: float) -> float | None:
    """For a million updates, with the machine busy all the time. None where nobody sends a bill."""
    if "processor_second" not in place:
        return None
    a_second = PROCESSORS * place["processor_second"] + GIB * place["gib_second"]
    return float(1_000_000 / per_second * a_second)


def table(places: dict[str, Any], results: list[dict[str, Any]]) -> str:
    """One row for each place. A place that was never measured stays empty."""
    work = {(r["tape"], r["records"]) for r in results}
    if len(work) > 1:
        raise SystemExit(f"these runs did not all do the same work, so they say nothing: {work}")
    rows = [
        "| | starts in | loads in | updates a second | a million updates | runs |",
        "|---|---|---|---|---|---|",
    ]
    for name, place in places.items():
        runs = [r for r in results if r["place"] == name]
        if not runs:
            rows.append(f"| {name} | | | | | 0 |")
            continue

        def middle(what: str, runs: list[dict[str, Any]] = runs) -> float:
            return float(statistics.median(r[what] for r in runs))

        price = dollars_per_million(place, middle("per_second"))
        rows.append(
            f"| {name} | {middle('started_in'):.2f} s | {middle('loaded_in'):.2f} s"
            f" | {middle('per_second'):,.0f} | {'' if price is None else f'${price:.4f}'}"
            f" | {len(runs)} |"
        )
    return "\n".join(rows)


def fill_in(place: dict[str, Any], words: dict[str, str]) -> dict[str, str]:
    return {
        k: v.format(**{w: shlex.quote(x) for w, x in words.items()})
        for k, v in place.items()
        if isinstance(v, str)
    }


def main() -> None:
    cli = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    todo = cli.add_subparsers(dest="todo", required=True)
    run = todo.add_parser("run")
    places = tomllib.loads((HERE / "places.toml").read_text())
    run.add_argument("places", nargs="+", choices=places)
    run.add_argument("--times", type=int, default=5)
    run.add_argument(
        "--seconds", type=float, default=60.0, help="only for local, see infra/ for the clouds"
    )
    todo.add_parser("show")
    given = cli.parse_args()

    if given.todo == "run":
        for name in given.places:
            with tempfile.TemporaryDirectory() as folder:
                words = {"python": sys.executable, "folder": folder, "seconds": str(given.seconds)}
                if name != "local":
                    said = json.loads(shell(f"tofu -chdir=infra/{name} output -json"))
                    words |= {k: str(v["value"]) for k, v in said.items()}
                place = fill_in(places[name], words)
                for _ in range(given.times):
                    result = {
                        "place": name,
                        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    }
                    result |= one_run(place, shell, given.seconds, time.time)
                    with RESULTS.open("a") as file:
                        file.write(json.dumps(result) + "\n")
                    print(json.dumps(result), flush=True)
    lines = RESULTS.read_text().splitlines() if RESULTS.exists() else []
    print(table(places, [json.loads(line) for line in lines]))


if __name__ == "__main__":
    main()
