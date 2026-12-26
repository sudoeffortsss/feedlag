"""The feedlag command.

  feedlag local               run all of it on this machine, and keep it running

  feedlag poll                read the feed
  feedlag work                finish updates
  feedlag status              serve the page that shows how it is going
  feedlag check               compare everything with npm, and exit with 1 if something is lost

  feedlag parked              what was set aside or forgotten, and why
  feedlag retry PACKAGE REV   put one of those back
  feedlag story PACKAGE       every step of every update of one package
  feedlag kept PACKAGE        what it looked like each time we asked, one line of JSON for each

`local` needs nothing but MongoDB on this machine. The others read their settings from the
environment, see config.py.
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import time
from pathlib import Path

import orjson
from prometheus_client import start_http_server

from . import local, programs
from .config import Services, Settings
from .ports import Entry


def main(argv: list[str] | None = None) -> int:
    cli = _arguments()
    given = cli.parse_args(argv)
    if given.command == "local" and given.per_second <= local.FEED_REQUESTS:
        cli.error(
            f"--per-second must be more than {local.FEED_REQUESTS}: that much is for the feed"
        )
    logging.basicConfig(
        format="%(asctime)s %(name)s %(message)s", level=logging.INFO, stream=sys.stderr
    )
    stop: list[bool] = []
    if given.command in ("local", "poll", "work", "status"):  # the others just end
        for sent in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):  # HUP: the window was closed
            if signal.getsignal(sent) is not signal.SIG_IGN:  # under nohup that is wanted
                signal.signal(sent, lambda *_: stop.append(True))

    if given.command == "local":
        return local.run(
            given.home.expanduser(),
            stop,
            workers=given.workers,
            per_second=given.per_second,
            port=given.port,
        )

    services = Services(Settings.from_env(), stop)
    match given.command:
        case "poll" | "work" | "status":
            local.stop_with_the_starter(stop)
            if services.settings.metrics_port and given.command != "status":  # that one has its own
                start_http_server(services.settings.metrics_port)
            run = {
                "poll": programs.poll,
                "work": programs.run_worker,
                "status": programs.serve_status,
            }[given.command]
            run(services, stop)
        case "check":
            report = programs.check(services, hours=given.hours)
            if report.until <= report.since:
                print("nothing to compare yet: the last ten minutes are always left out")
            for name, value in report.summary().items():
                print(f"{name:17} {_time(value) if name in ('since', 'until') else value}")
            return 1 if report.lost else 0
        case "parked":
            for entry, why in programs.needs_a_person(services):
                print(entry.update.package, entry.update.rev, why, sep="\t")
        case "retry":
            if not programs.retry(services, given.package, given.rev):
                print(f"{given.package} {given.rev} needs no help", file=sys.stderr)
                return 1
        case "story":
            for entry in services.ledger.history(given.package):
                print(_story(entry))
        case "kept":
            for record in sorted(services.raw.kept(given.package), key=lambda r: r["rev"]):
                print(orjson.dumps(record).decode())
    return 0


def _story(entry: Entry) -> str:
    u = entry.update
    lines = [f"{u.package} revision {u.rev}: {entry.state}"]
    lines += [f"  {_time(t)}  {t - u.seen_at:+7.1f} s  {event}" for t, event in entry.log]
    return "\n".join(lines)


def _time(t: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(t))


def _arguments() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(
        prog="feedlag", description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    commands = cli.add_subparsers(dest="command", required=True, metavar="COMMAND")
    local = commands.add_parser("local")
    local.add_argument("--home", type=Path, default=Path("~/.feedlag"), help="everything is here")
    local.add_argument("--workers", type=int, default=2)
    local.add_argument("--per-second", type=float, default=2.0, help="requests to npm, in total")
    local.add_argument("--port", type=int, default=8080, help="where the status page is")
    commands.add_parser("poll")
    commands.add_parser("work")
    commands.add_parser("status")
    check = commands.add_parser("check")
    check.add_argument("--hours", type=float, default=26.0, help="how far back to look")
    commands.add_parser("parked")
    retry = commands.add_parser("retry")
    retry.add_argument("package")
    retry.add_argument("rev", type=int)
    commands.add_parser("story").add_argument("package")
    commands.add_parser("kept").add_argument("package")
    return cli


if __name__ == "__main__":
    sys.exit(main())
