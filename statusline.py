"""Claude Code status line. Excluded clients invalidate prior session usage."""
from contextlib import suppress
import json
import os
import sys

import recovery
import usage


def display(value):
    return "unknown" if value is None else f"{value:g}%"


def main():
    payload = None
    with suppress(Exception):
        payload = json.loads(sys.stdin.buffer.read(1024 * 1024))
    record = usage.parse_claude_statusline(payload, os.environ)
    if record.get("disabled"):
        line = "disabled"
    else:
        line = f"context {display(record['context_percent'])} | quota {display(usage.quota_percent(record))}"
    with suppress(Exception):
        usage.record_usage(recovery.default_state(), record)
    try:
        print(line, flush=True)
    except OSError:
        # Python retries buffered output at shutdown and exits 120 if it fails again.
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), 1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
