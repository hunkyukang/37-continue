"""Merge continue hooks without replacing existing handlers or restarting clients."""
from datetime import datetime, timezone
import json
from pathlib import Path
import os
import shlex
import shutil
import subprocess
import sys
import uuid

import recovery


def powershell_command(arguments):
    # PowerShell also treats typographic single quotes as delimiters.
    if any(any(ch in str(arg) for ch in "‘’‚‛") for arg in arguments):
        raise ValueError("Unsupported PowerShell quote in hook argument")
    return "& " + " ".join("'" + str(argument).replace("'", "''") + "'" for argument in arguments)


def shell_command(arguments):
    if os.name == "nt":
        # The fallback may run under cmd.exe or Bash. Refuse ambiguous
        # expansion/quoting characters even inside double quotes.
        if any(not (ch.isalnum() or ch in " ._-:/\\()'") for arg in arguments for ch in arg):
            raise ValueError("Unsupported shell characters in Windows hook path or provider")
        return " ".join('"' + arg + '"' for arg in arguments)
    return shlex.join(arguments)


def install(path, events, provider, backup_root, warnings=None):
    path = Path(path)
    if path.is_symlink():
        # atomic replace would silently swap the link for a regular file and
        # leave the real config untouched; make the user resolve it first.
        raise ValueError("Hook config is a symbolic link; refusing to replace it: " + str(path))
    original = path.read_bytes() if path.exists() else None
    try:
        data = json.loads(original.decode("utf-8-sig")) if original is not None else {}
    except ValueError as exc:
        raise ValueError(f"Invalid JSON in {path}: {exc}") from exc
    arguments = [os.path.abspath(sys.executable), str(Path(__file__).resolve().with_name("continuity.py")),
                 "hook", "--provider", provider]
    command = shell_command(arguments)
    if path.name == "settings.json" and provider in ("unknown", "antigravity"):
        merge_statusline(data, path, provider, warnings)
    if provider != "antigravity":
        merge_client_hooks(data, path, events, provider, arguments, command)
    elif path.name != "settings.json":
        merge_antigravity(data, path, events, command)
    updated = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if original is not None and json.loads(original.decode("utf-8-sig")) == data:
        return False
    backup_root = Path(backup_root)
    recovery.private_mkdir(backup_root)
    if original is not None:
        backup = backup_root / (path.parent.name + "-" + path.name)
        # Preserve the exact bytes (BOM, line endings, encoding) without
        # inheriting source permissions.
        recovery.atomic_write_bytes(backup, original)
    if path.exists() and path.read_bytes() != original:
        raise RuntimeError("Configuration changed concurrently; refusing overwrite")
    path.parent.mkdir(parents=True, exist_ok=True)
    recovery.atomic_write(path, updated)
    return True


def merge_antigravity(data, path, events, command):
    if not isinstance(data, dict) or not all(isinstance(group, dict) for group in data.values()):
        raise ValueError(f"Hook groups must be objects in {path}")
    group = data.setdefault("37-continue", {})
    for event in events:
        handlers = group.setdefault(event, [])
        if not isinstance(handlers, list) or not all(isinstance(h, dict) for h in handlers):
            raise ValueError(f"{event} must be a list of handlers in {path}")
        if not any(h.get("command") == command for h in handlers):
            handlers.append({"type": "command", "command": command, "timeout": 60})


def merge_statusline(data, path, provider, warnings):
    if not isinstance(data, dict):
        raise ValueError(f"Settings must be an object in {path}")
    script = Path(__file__).resolve().with_name("statusline.py")
    status_args = [os.path.abspath(sys.executable), str(script)]
    client = "Claude Code"
    if provider == "antigravity":
        client = "Antigravity CLI"
        status_args.extend(["--provider", provider])
    status = {"type": "command", "command": shell_command(status_args)}
    if provider == "antigravity":
        status["stack_with_default"] = True
    recognized = (status["command"], subprocess.list2cmdline(status_args))
    existing = data.get("statusLine")
    if "statusLine" not in data:
        data["statusLine"] = status
    elif (isinstance(existing, dict) and existing.get("type") == "command"
          and existing.get("command") in recognized):
        existing.update(status)
    elif warnings is not None:
        warnings.append(f"Warning: preserved existing statusLine in {path}. "
                        f"{client} usage detection requires the 37_continue status line. "
                        f"To enable it manually, set statusLine to {json.dumps(status)}")


def merge_client_hooks(data, path, events, provider, arguments, command):
    if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
        raise ValueError(f"Config and hooks must be objects in {path}")
    for event, groups in data.get("hooks", {}).items():
        if not isinstance(groups, list):
            raise ValueError(f"{event} must be a list in {path}")
        for group in groups:
            if not isinstance(group, dict):
                raise ValueError(f"{event} group must be an object in {path}")
            handlers = group.get("hooks", [])
            if not isinstance(handlers, list) or not all(isinstance(h, dict) for h in handlers):
                raise ValueError(f"{event} hooks must be a list of objects in {path}")
    hooks = data.setdefault("hooks", {})
    legacy = subprocess.list2cmdline(arguments)
    portable = f'"python.exe" "continuity.py" hook --provider {provider}'
    for event in events:
        groups = hooks.setdefault(event, [])
        matching = [handler for group in groups for handler in group.get("hooks", [])
                    if handler.get("type") == "command"
                    and handler.get("command") in (command, legacy, portable)]
        for handler in matching:
            handler["command"] = command
        if not matching:
            handler = {"type": "command", "command": command, "timeout": 60}
            groups.append({"hooks": [handler]})
            matching = [handler]
        if provider == "openai":
            for handler in matching:
                handler["commandWindows"] = powershell_command(arguments)


def trim_config_backups(directory):
    """Keep the newest 20 installer backup directories by name."""
    try:
        directory = recovery.unlinked(Path(directory).absolute())
        backups = []
        for path in directory.iterdir():
            if not recovery.TIMESTAMP_NAME.fullmatch(path.name):
                continue
            try:
                path = recovery.unlinked(path)
                if path.is_dir():
                    backups.append(path)
            except (OSError, ValueError):
                continue
        backups.sort(key=lambda path: path.name)
    except (OSError, ValueError, RuntimeError):
        return
    for path in backups[:-20]:
        try:
            shutil.rmtree(recovery.unlinked(path))
        except (OSError, ValueError):
            continue


def main():
    state = recovery.state_path()
    recovery.private_mkdir(state)
    # An elevated installer creates state the filtered user token cannot
    # read; hooks would then fail silently. Grant the user SID access.
    # Grant on the unresolved default path so a junction/symlink state
    # root is refused by unlinked() instead of followed.
    acl_warning = recovery.ensure_windows_user_access(recovery.default_state())
    if acl_warning:
        print(f"Warning: {acl_warning} for {state}. If checkpoints do not "
              "accumulate, grant your user account modify access to that folder.",
              file=sys.stderr)
    backup = state / "config-backups" / (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8])
    install(Path.home() / ".codex/hooks.json", ("SessionStart", "Stop", "PreCompact"),
            "openai", backup)
    warnings = []
    install(Path.home() / ".claude/settings.json", ("SessionStart", "Stop", "StopFailure", "PreCompact"),
            "unknown", backup, warnings=warnings)
    install(Path.home() / ".gemini/config/hooks.json", ("SessionStart", "Stop"),
            "antigravity", backup)
    install(Path.home() / ".gemini/antigravity-cli/settings.json", (), "antigravity", backup, warnings)
    for warning in warnings:
        print(warning, file=sys.stderr)
    trim_config_backups(backup.parent)
    print("Hook definitions written; no clients restarted. "
          "Codex trust approval and actual hook execution are NOT verified. "
          "Review with /hooks; a past SessionStart event is not replayed by this installer.")


if __name__ == "__main__":
    main()
