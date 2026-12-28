"""Local usage snapshots. All clients use used_percent in stored quota windows."""
from collections.abc import Mapping
from contextlib import suppress
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import time
from urllib.parse import urlsplit

import recovery


TAIL_BYTES = 2 * 1024 * 1024


def _object(value):
    return value if isinstance(value, Mapping) else {}


def _text(value):
    if isinstance(value, str) and value.strip() and "\0" not in value:
        return value


def _number(value):
    if type(value) in (int, float) and 0 <= value < float("inf"):
        return value


def _percent(value):
    if _number(value) is not None and value <= 100:
        return value


def _ratio(tokens, size):
    if _number(tokens) is not None and _number(size) and tokens <= size:
        with suppress(OverflowError):
            return (tokens / size) * 100


def _windows(limits, names, field):
    result = {}
    for name in names:
        raw = _object(_object(limits).get(name))
        window = dict(used_percent=_percent(raw.get(field)), resets_at=_number(raw.get("resets_at")))
        if field == "used_percent":
            window["window_minutes"] = _number(raw.get("window_minutes")) or None
        result[name] = window
    return result


def _anthropic_host(url):
    if not url:
        return True
    if isinstance(url, str):
        with suppress(ValueError):
            host = (urlsplit(url).hostname or "").rstrip(".")
            return host == "anthropic.com" or host.endswith(".anthropic.com")
    return False


def claude_disabled(payload, env):
    model = _object(payload).get("model")
    names = (model, _object(model).get("id"), _object(model).get("display_name"))
    return (not _anthropic_host(_object(env).get("ANTHROPIC_BASE_URL"))
            or any(isinstance(name, str) and "glm" in name.lower() for name in names))


def _statusline_context(data):
    context = _object(data.get("context_window"))
    percent = _percent(context.get("used_percentage"))
    if percent is None:
        percent = _ratio(context.get("total_input_tokens"), context.get("context_window_size"))
    return percent


def parse_claude_statusline(payload, env):
    data = _object(payload)
    if claude_disabled(data, env):
        return dict(disabled=True, session=_text(data.get("session_id")))

    workspace = _object(data.get("workspace"))
    return dict(provider="anthropic", source="claude_statusline", session=_text(data.get("session_id")),
                project=_text(data.get("cwd")) or _text(workspace.get("current_dir")),
                context_percent=_statusline_context(data),
                quota_windows=_windows(data.get("rate_limits"), ("five_hour", "seven_day"), "used_percentage"))


def _reset_epoch(value):
    if _text(value):
        with suppress(ValueError, OverflowError, OSError):
            reset = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if reset.tzinfo is None:
                reset = reset.replace(tzinfo=timezone.utc)
            return reset.timestamp()


def parse_antigravity_statusline(payload):
    data = _object(payload)
    windows = {}
    for name, bucket in _object(data.get("quota")).items():
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
            continue
        bucket = _object(bucket)
        remaining = _number(bucket.get("remaining_fraction"))
        if bucket.get("disabled", False) is not False or remaining is None or remaining > 1:
            continue
        windows[name] = dict(used_percent=round(100 - remaining * 100, 6),
                             resets_at=_reset_epoch(bucket.get("reset_time")))
    return dict(provider="antigravity", source="antigravity_statusline",
                session=_text(data.get("session_id")) or _text(data.get("conversation_id")),
                project=_text(data.get("cwd")), context_percent=_statusline_context(data),
                quota_windows=windows)


def _tail_events(path):
    with suppress(OSError, ValueError, TypeError, OverflowError):
        path = Path(path)
        if not path.is_file():
            return
        with path.open("rb") as stream:
            offset = max(0, stream.seek(0, os.SEEK_END) - TAIL_BYTES)
            # One boundary byte distinguishes a full first line from a fragment.
            stream.seek(max(0, offset - 1))
            partial = offset and stream.read(1) != b"\n"
            tail = stream.read(TAIL_BYTES)
        if partial:
            tail = tail.partition(b"\n")[2]
        for line in io.BytesIO(tail):
            if not line.strip():
                continue
            with suppress(ValueError, RecursionError):
                event = json.loads(line)
                if isinstance(event, dict):
                    yield event


def _codex_context(info):
    last = _object(info.get("last_token_usage"))
    incoming, outgoing = _number(last.get("input_tokens")), _number(last.get("output_tokens"))
    if incoming is not None and outgoing is not None:
        try:
            tokens = incoming + outgoing
        except OverflowError:
            return None
    else:
        tokens = last.get("total_tokens", info.get("total_tokens"))
    return _ratio(tokens, info.get("model_context_window"))


def parse_codex_transcript(path):
    """Session metadata may be outside the tail. Callers can supply it from a binding."""
    session = project = None
    info = {}
    limits = None
    for event in _tail_events(path):
        payload = _object(event.get("payload"))
        if event.get("type") == "session_meta":
            session, project = _text(payload.get("id")), _text(payload.get("cwd"))
        elif event.get("type") == "token_count" or payload.get("type") == "token_count":
            body = {**event, **payload}
            info = {**body, **_object(body.get("info"))}
            limits = body.get("rate_limits", info.get("rate_limits"))
    return dict(provider="openai", source="codex_transcript", session=session, project=project,
                context_percent=_codex_context(info),
                quota_windows=_windows(limits, ("primary", "secondary"), "used_percent"))


def quota_percent(record):
    """Report the most consumed known window in the snapshot."""
    windows = _object(record.get("quota_windows"))
    values = (_percent(_object(window).get("used_percent")) for window in windows.values())
    return max((value for value in values if value is not None), default=None)


def thresholds():
    """Unset thresholds default to 80/90. Invalid values disable only that threshold."""
    def threshold(name, default):
        with suppress(ValueError):
            value = float(os.environ.get(name, default))
            if 0 < value <= 100:
                return value

    return dict(context_threshold_percent=threshold("CONTINUE_CONTEXT_THRESHOLD_PERCENT", 80),
                quota_threshold_percent=threshold("CONTINUE_QUOTA_THRESHOLD_PERCENT", 90))


def _prune(directory, current):
    entries = []
    for path in recovery.unlinked(directory).iterdir():
        if path.suffix == ".json":
            with suppress(OSError, ValueError):
                info = recovery.unlinked(path).lstat()
                if stat.S_ISREG(info.st_mode):
                    entries.append((info.st_mtime_ns, path == current, path))
    for _, _, path in sorted(entries, reverse=True)[50:]:
        with suppress(OSError, ValueError):
            recovery.unlinked(path).unlink()


def record_usage(state, record):
    """Replace excluded sessions with tombstones. Never share an anonymous session."""
    session = _text(record.get("session"))
    if not session:
        return None
    path = _session_path(state, "usage", session)
    if record.get("disabled"):
        return _store(path, dict(disabled=True, session=session, provider="excluded", updated_at=time.time()))
    snapshot = {key: record.get(key) for key in
                ("provider", "project", "session", "context_percent", "quota_windows", "source")}
    snapshot["updated_at"] = time.time()
    return _store(path, snapshot)


def _session_path(state, bucket, session):
    state = recovery.state_path(recovery.unlinked(Path(state).absolute()))
    name = hashlib.sha256(session.encode()).hexdigest()[:24] + ".json"
    return recovery.unlinked(state / bucket / name)


def _store(path, snapshot):
    recovery.private_mkdir(recovery.unlinked(path.parent))
    recovery.atomic_write(recovery.unlinked(path), json.dumps(snapshot, allow_nan=False))
    with suppress(OSError, ValueError, RuntimeError):
        _prune(path.parent, path)
    return path


def _read_record(path):
    if not stat.S_ISREG(recovery.unlinked(path).lstat().st_mode):
        raise ValueError("Expected regular record")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Expected record object")
    return value


def fresh_claude_usage(state, session):
    return fresh_statusline_usage(state, session, "anthropic")


def fresh_statusline_usage(state, session, provider):
    source = {"anthropic": "claude_statusline", "antigravity": "antigravity_statusline"}[provider]
    try:
        record = _read_record(_session_path(state, "usage", session))
    except FileNotFoundError:
        return None
    if (not record.get("disabled") and record.get("session") == session and record.get("provider") == provider
            and record.get("source") == source
            and 0 <= time.time() - summary(record)["usage_updated_at"] <= 1800):
        return record


def _validate_sample(record):
    context = record.get("context_percent")
    windows = record.get("quota_windows", {})
    if (record.get("provider") not in ("anthropic", "openai", "antigravity")
            or not _text(record.get("session"))
            or (context is not None and _percent(context) is None)
            or not isinstance(windows, dict)):
        raise ValueError("Invalid usage record")
    for window in windows.values():
        if not isinstance(window, dict):
            raise ValueError("Invalid quota window")
        value = window.get("used_percent")
        if value is not None and _percent(value) is None:
            raise ValueError("Invalid quota percentage")


def summary(record):
    updated = _number(record.get("updated_at"))
    if record.get("disabled") or updated is None or "quota_windows" not in record:
        raise ValueError("Invalid usage snapshot")
    _validate_sample(record)
    return dict(usage_updated_at=updated, usage_provider=record["provider"],
                context_percent=record.get("context_percent"), quota_percent=quota_percent(record))


def _session_hash(project):
    with suppress(OSError, ValueError):
        path = recovery.unlinked(project / "SESSION.md")
        if stat.S_ISREG(path.lstat().st_mode):
            with path.open("rb") as stream:
                return hashlib.sha256(stream.read(1024 * 1024)).hexdigest()


def handoff_time(data):
    """Validate a handoff before using its latest transition for status."""
    phase = data.get("phase")
    digest = data.get("session_md_sha256")
    ready = phase == "ready"
    if (phase not in ("instructed", "ready") or data.get("reason") not in ("context", "quota")
            or not _text(data.get("session")) or not _text(data.get("project"))
            or data.get("provider") not in ("anthropic", "openai", "antigravity")
            or _number(data.get("instructed_at")) is None
            or data.get("notified") is not ready
            or "ready_at" not in data or "session_md_sha256" not in data
            or (ready and _number(data["ready_at"]) is None)
            or (not ready and data["ready_at"] is not None)
            or (digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)))):
        raise ValueError("Invalid handoff")
    return data["ready_at"] if ready else data["instructed_at"]


def evaluate_handoff(state, record, project, stop_hook_active=False):
    """Serialize Stop transitions and fail open on damaged local data."""
    none = {"action": "none"}
    try:
        if not isinstance(record, dict) or record.get("disabled") or not project or not state:
            return none
        _validate_sample(record)
        if "updated_at" in record and _number(record["updated_at"]) is None:
            return none
        project = Path(project).absolute()
        identity = dict(session=record["session"], provider=record["provider"], project=str(project))
        path = _session_path(state, "handoff", record["session"])
        limits = thresholds()
        readings = (("quota", quota_percent(record), limits["quota_threshold_percent"]),
                    ("context", record.get("context_percent"), limits["context_threshold_percent"]))
        breach = next(((name, value, limit) for name, value, limit in readings
                       if limit is not None and value is not None and value >= limit), None)
        if (not breach or stop_hook_active) and not path.exists():
            return none

        with recovery.lock(path.parent.parent / "locks" / "handoff.lock", timeout=1):
            try:
                data = _read_record(path)
            except FileNotFoundError:
                if not breach or stop_hook_active:
                    return none
                name, value, limit = breach
                _store(path, dict(**identity, reason=name, phase="instructed",
                                  session_md_sha256=_session_hash(project), instructed_at=time.time(),
                                  ready_at=None, notified=False))
                reason = (f"Continue: {name} {value:g}% (limit / 기준 {limit:g}%). "
                          "지금 SESSION.md에 현재 상태, 결정, 수용 기준, 미해결 사항, 다음 단계를 기록하고 "
                          "새 작업 없이 중단하세요. Update SESSION.md now with current state, decisions, "
                          "acceptance criteria, unresolved issues and next steps. Do not start new work. Then stop.")
                return {"action": "block", "reason": reason}

            handoff_time(data)
            if any(data[key] != value for key, value in identity.items()):
                return none
            if data["phase"] == "instructed" and _session_hash(project) != data["session_md_sha256"]:
                data.update(phase="ready", ready_at=time.time(), notified=True)
                _store(path, data)
                return {"action": "ready"}
            if not breach and all(value is not None and (limit is None or value < limit - 10)
                                  for _, value, limit in readings):
                recovery.unlinked(path).unlink()
    except (OSError, ValueError, TypeError, RuntimeError, OverflowError):
        pass
    return none
