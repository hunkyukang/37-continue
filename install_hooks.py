"""Merge continue hooks without replacing existing handlers or restarting clients."""
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
import sys
import uuid

import recovery


def powershell_command(arguments):
    return "& " + " ".join("'" + str(argument).replace("'", "''") + "'" for argument in arguments)


def install(path, events, provider, backup_root):
    path = Path(path)
    original = path.read_bytes() if path.exists() else None
    data = json.loads(original.decode("utf-8-sig")) if original is not None else {}
    hooks = data.setdefault("hooks", {})
    arguments = [sys.executable, str(Path(__file__).with_name("continuity.py")),
                 "hook", "--provider", provider]
    command = subprocess.list2cmdline(arguments)
    for event in events:
        groups = hooks.setdefault(event, [])
        matching = [handler for group in groups for handler in group.get("hooks", [])
                    if "continuity.py" in handler.get("command", "") and " hook " in handler.get("command", "")]
        if not matching:
            handler = {"type": "command", "command": command, "timeout": 60}
            groups.append({"hooks": [handler]})
            matching = [handler]
        if provider == "openai":
            for handler in matching:
                handler["commandWindows"] = powershell_command(arguments)
    updated = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if original is not None and json.loads(original.decode("utf-8-sig")) == data:
        return False
    backup_root = Path(backup_root)
    backup_root.mkdir(parents=True, exist_ok=True)
    if original is not None:
        shutil.copy2(path, backup_root / (path.parent.name + "-" + path.name))
    if path.exists() and path.read_bytes() != original:
        raise RuntimeError("Configuration changed concurrently; refusing overwrite")
    path.parent.mkdir(parents=True, exist_ok=True)
    recovery.atomic_write(path, updated)
    return True


if __name__ == "__main__":
    backup = recovery.state_path() / "config-backups" / (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8])
    install(Path.home() / ".codex/hooks.json", ("SessionStart", "Stop", "PreCompact"),
            "openai", backup)
    install(Path.home() / ".claude/settings.json", ("SessionStart", "Stop", "StopFailure", "PreCompact"),
            "unknown", backup)
    print("Hook definitions written; no clients restarted. "
          "Codex trust approval and actual hook execution are NOT verified. "
          "Review with /hooks; a past SessionStart event is not replayed by this installer.")
