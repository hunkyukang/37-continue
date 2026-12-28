"""Claude Code and Antigravity CLI status line. Excluded clients invalidate prior session usage."""
import argparse
from contextlib import suppress
import json
import os
import sys

import recovery
import usage


def display(value):
    return "unknown" if value is None else f"{value:g}%"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", choices=("claude", "antigravity"), default="claude")
    args = parser.parse_args()
    payload = None
    with suppress(Exception):
        payload = json.loads(sys.stdin.buffer.read(1024 * 1024))
    if args.provider == "antigravity":
        record = usage.parse_antigravity_statusline(payload)
    else:
        record = usage.parse_claude_statusline(payload, os.environ)
    if record.get("disabled"):
        line = "disabled"
    else:
        line = f"context {display(record['context_percent'])} | quota {display(usage.quota_percent(record))}"
    with suppress(Exception):
        state = recovery.default_state()
        usage.record_usage(state, record)
        # Stop identifies the conversation even when the CLI session ID differs.
        if args.provider == "antigravity" and isinstance(payload, dict):
            conversation = payload.get("conversation_id")
            if conversation and conversation != record["session"]:
                usage.record_usage(state, dict(record, session=conversation))
    try:
        print(line, flush=True)
    except OSError:
        # Python retries buffered output at shutdown and exits 120 if it fails again.
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), 1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
