#!/usr/bin/env python3
"""Note a failed scheduled Larder job somewhere it can be checked later.

Each scheduled job's unit has OnFailure=larder-failure@%n.service, so when
one fails systemd runs this with the failed unit's name. It appends one line
to failures.log in the data directory -- when, which unit, and how it ended
-- and repeats it on stderr for the journal. Nothing goes over the network.

    tail data/failures.log
"""
import os
from datetime import datetime, timezone
from pathlib import Path
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import db as database

LOG_NAME = "failures.log"


def describe(unit, environ):
    # systemd says how the failed unit ended in these when it starts us.
    result = environ.get("MONITOR_SERVICE_RESULT", "")
    code, status = environ.get("MONITOR_EXIT_CODE", ""), environ.get("MONITOR_EXIT_STATUS", "")
    detail = ", ".join(part for part in (result, " ".join(p for p in (code, status) if p)) if part)
    when = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    return f"{when} {unit} failed" + (f" ({detail})" if detail else "")


def main(argv=None, environ=None):
    argv = sys.argv[1:] if argv is None else argv
    environ = os.environ if environ is None else environ
    if len(argv) != 1:
        print("usage: failure_alert.py UNIT", file=sys.stderr)
        return 2
    line = describe(argv[0], environ)
    database.DATA_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(database.DATA_DIR / LOG_NAME, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a") as log:
        log.write(line + "\n")
    print(line, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
