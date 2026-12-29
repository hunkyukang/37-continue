"""Save bound sessions; never resume, kill, or keep the machine awake."""
import argparse
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

import recovery
import usage
from recovery import checked_checkpoint, lock


def key(value):
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:24]


def read(path):
    value = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("State JSON must be an object")
    return value


def write(path, value):
    path = Path(path)
    recovery.private_mkdir(path.parent)
    recovery.atomic_write(path, json.dumps(value, ensure_ascii=False, indent=2))


def root(state=None):
    return recovery.state_path(state)


def log_hook_failure(exc):
    """Leave one line beside the state folder when a hook run fails.

    The log sits next to (not inside) the state folder because a common
    failure is the state folder itself being inaccessible, e.g. created
    by an elevated installer. Only the exception type is recorded, never
    payload contents. Best effort; capped so it cannot grow unbounded.
    """
    with suppress(OSError, ValueError):
        log = recovery.default_state().parent / "AgentContinuity-hook-errors.log"
        # Windows has no O_NOFOLLOW; refuse a reparse point up front.
        if log.exists() and (log.is_symlink() or getattr(
                log.lstat(), "st_file_attributes", 0)
                & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            return
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(log, flags, 0o600)
        try:
            info = os.fstat(fd)
            # Refuse FIFOs/devices (would block) and hard-linked files
            # (rotation truncation must never hit an unrelated file).
            if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
                return
            if info.st_size > 262_144:
                os.ftruncate(fd, 0)
            os.write(fd, (time.strftime("%Y-%m-%dT%H:%M:%S%z")
                          + " hook failed: " + type(exc).__name__ + "\n").encode())
        finally:
            os.close(fd)


def project_key(project):
    return hashlib.sha256(os.path.normcase(str(Path(project).resolve())).encode()).hexdigest()[:16]


def validate(project, transcript, session, provider=None):
    project = Path(project).resolve(strict=True)
    if provider == "antigravity":
        transcript = Path(transcript).absolute()
        if recovery.antigravity_transcript(transcript, session):
            return project, transcript, {}
    transcript = Path(transcript).resolve(strict=True)
    info = recovery.metadata(transcript)
    if not info or os.path.normcase(info["project"]) != os.path.normcase(str(project)):
        raise ValueError("Transcript/project mismatch")
    if not session or info["session"] != session:
        raise ValueError("Transcript/session mismatch")
    return project, transcript, info


def session_provider(declared, info):
    if declared == "antigravity":
        return declared
    actual = info.get("provider")
    if actual is None:
        return declared
    return actual if actual in ("openai", "zai") else "unknown"


def checked_binding(path, state):
    path = Path(path)
    if path.parent != state / "bindings" or path.suffix != ".json":
        raise ValueError("Binding outside state bindings directory")
    return recovery.unlinked(path)


def regular_files(directory, pattern):
    with suppress(OSError, ValueError):
        for path in checked_directory(directory).iterdir():
            if re.fullmatch(pattern, path.name):
                with suppress(OSError, ValueError):
                    info = recovery.unlinked(path).lstat()
                    if stat.S_ISREG(info.st_mode):
                        yield path, info


def trim_history(directory, pattern, newest, preserve=None):
    entries = [(path == preserve, newest(path, info), path)
               for path, info in regular_files(directory, pattern)]
    for _, _, path in sorted(entries, reverse=True)[20:]:
        with suppress(OSError, ValueError):
            recovery.unlinked(path).unlink()


def missing_or_terminal(pending):
    try:
        info = recovery.unlinked(pending).lstat()
    except FileNotFoundError:
        return True
    return stat.S_ISREG(info.st_mode) and read(pending).get("result") in recovery.TERMINAL_RESULTS


def cleanup_bindings(state, project, current):
    for path, _ in regular_files(state / "bindings", r".+\.json"):
        if path == current:
            continue
        with suppress(OSError, ValueError, KeyError, TypeError, RecursionError):
            if read(path).get("project") != str(project):
                continue
            with lock(state / "locks" / (path.stem + ".lock"), timeout=0):
                binding = read(checked_binding(path, state))
                if binding["project"] != str(project) or not all(
                    isinstance(binding.get(field), str) and binding[field]
                    for field in ("session", "provider", "transcript")
                ):
                    continue
                if "checkpoint" in binding:
                    if recovery.unlinked(binding["checkpoint"]).parent != state / project_key(project):
                        continue
                elif "saved_signature" in binding:
                    continue
                try:
                    recovery.unlinked(binding["transcript"]).stat()
                except FileNotFoundError:
                    if missing_or_terminal(state / "pending" / path.name):
                        checked_binding(path, state).unlink()


def register(project, transcript, session, provider, state=None, lock_timeout=0):
    project, transcript, info = validate(project, transcript, session, provider)
    state = recovery.state_path(state, project)
    binding = {"project": str(project), "transcript": str(transcript),
               "session": session, "provider": session_provider(provider, info)}
    path = state / "bindings" / (key(str(project) + "\n" + session) + ".json")
    with lock(state / "locks" / (path.stem + ".lock"), timeout=lock_timeout):
        checked_binding(path, state)
        old = read(path) if path.exists() else {}
        if old.get("transcript") == str(transcript):
            for field in ("saved_signature", "checkpoint"):
                if field in old:
                    binding[field] = old[field]
        write(checked_binding(path, state), binding)
    cleanup_bindings(state, project, path)
    return path


def latest(project, state=None):
    project = Path(project).resolve(strict=True)
    state = recovery.state_path(state, project)
    return _read_latest(project, state)


def _read_latest(project, state):
    pointer = state / project_key(project) / "latest.json"
    if not recovery.unlinked(pointer).exists():
        return None
    data = read(pointer)
    folder = checked_checkpoint(data["checkpoint"], pointer.parent)
    if os.path.normcase(data["project"]) != os.path.normcase(str(project)):
        raise ValueError("Invalid checkpoint pointer")
    return folder


def is_link(info):
    # Include Windows junctions on Python versions without Path.is_junction().
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def state_entries(state):
    """Walk real directories only. Report links at their own size."""
    stack = [state]
    while stack:
        path = stack.pop()
        with suppress(OSError):
            info = path.lstat()
            linked = is_link(info)
            directory = not linked and stat.S_ISDIR(info.st_mode)
            regular = not linked and stat.S_ISREG(info.st_mode)
            yield path, directory, regular, 0 if directory else info.st_size
            if directory:
                stack.extend(path.iterdir())


def status(state=None, project=None):
    """Return a read-only inventory, including damaged records where possible."""
    state = Path(state or recovery.default_state()).absolute()
    # Resolving a linked state root would make the walk enter its target.
    try:
        linked = is_link(state.lstat())
    except OSError:
        linked = False
    if not linked:
        state = state.resolve()
    records = {"bindings": ".json", "pending": ".json", "policies": ".json",
               "summary-results": ".json", "worker-starts": ".json",
               "queue-corruption": ".bin", "locks": ".lock"}
    report = dict(state=str(state), keep_checkpoints=recovery.checkpoint_retention() or "disabled",
                  total_bytes=0, checkpoints=0, checkpoint_bytes=0, pending_terminal=0,
                  config_backups=0, summary_artifacts=0)
    report.update({name.replace("-", "_"): 0 for name in records})
    report.update(usage_records=0, usage_provider=None, usage_updated_at=None,
                  context_percent=None, quota_percent=None, **usage.thresholds())
    report.update(handoff_records=0, handoff_phase=None, handoff_reason=None)
    latest_handoff = -1
    selected = None
    if project is not None:
        selected = project_key(project)
        report.update(project_checkpoints=0, project_checkpoint_bytes=0, latest=None)

    for path, directory, regular, size in state_entries(state):
        report["total_bytes"] += size
        parts = path.relative_to(state).parts
        if len(parts) < 2:
            continue
        bucket, name = parts[:2]
        if len(parts) == 2:
            if regular and bucket == "usage" and name.endswith(".json"):
                # Count all usage files, including tombstones. Only valid samples compete for latest.
                report["usage_records"] += 1
                with suppress(OSError, ValueError, TypeError, RecursionError):
                    snapshot = usage.summary(read(recovery.unlinked(path)))
                    previous = report["usage_updated_at"]
                    if previous is None or snapshot["usage_updated_at"] > previous:
                        report.update(snapshot)
            if regular and bucket == "handoff" and name.endswith(".json"):
                report["handoff_records"] += 1
                with suppress(OSError, ValueError, TypeError, RecursionError):
                    handoff = read(recovery.unlinked(path))
                    changed = usage.handoff_time(handoff)
                    if changed > latest_handoff:
                        latest_handoff = changed
                        report.update(handoff_phase=handoff["phase"], handoff_reason=handoff["reason"])
            if directory and bucket == "config-backups":
                report["config_backups"] += 1
            if regular and bucket in records and name.endswith(records[bucket]):
                report[bucket.replace("-", "_")] += 1
                if bucket == "pending":
                    with suppress(OSError, ValueError, TypeError, RecursionError):
                        if read(path).get("result") in recovery.TERMINAL_RESULTS:
                            report["pending_terminal"] += 1
            if regular and bucket == selected and name == "latest.json":
                with suppress(OSError, ValueError, KeyError, TypeError, RecursionError, RuntimeError):
                    folder = _read_latest(Path(project).resolve(strict=True), state)
                    if folder is not None:
                        report["latest"] = str(folder)
        if not re.fullmatch(r"[0-9a-fA-F]{16}", bucket):
            continue
        if len(parts) == 2 and directory and name.startswith(("summary-", "legacy-summary-")):
            report["summary_artifacts"] += 1
        if not recovery.TIMESTAMP_NAME.fullmatch(name):
            continue
        if len(parts) == 2 and not directory:
            continue
        report["checkpoints"] += int(len(parts) == 2)
        report["checkpoint_bytes"] += size
        if bucket == selected:
            report["project_checkpoints"] += int(len(parts) == 2)
            report["project_checkpoint_bytes"] += size
    return report


def _is_session_pointer(record, project):
    if set(record) != {"project", "session", "checkpoint"} or record["project"] != str(project):
        return False
    if not isinstance(record["session"], str) or not record["session"]:
        return False
    if not isinstance(record["checkpoint"], str) or "\0" in record["checkpoint"]:
        return False
    folder = Path(record["checkpoint"])
    return (folder.is_absolute() and recovery.TIMESTAMP_NAME.fullmatch(folder.name) is not None
            and re.fullmatch(r"[0-9a-fA-F]{16}", folder.parent.name) is not None)


def publish_pointer(project, folder, session):
    # Never overwrite a project SESSION.md or follow a pre-existing junction.
    project = Path(project).resolve(strict=True)
    target = recovery.unlinked(project / ".continue")
    if target.exists() and not target.is_dir():
        raise ValueError("Unsafe .continue directory")
    proc = recovery.run_git(project, "ls-files", "--", ".continue")
    if proc.returncode == 0 and proc.stdout.strip():
        raise ValueError(".continue already contains tracked files")
    recovery.private_mkdir(target)
    current = target / (key(session) + ".json")
    for name in (".gitignore", "latest.json", current.name):
        if (target / name).is_symlink():
            raise ValueError("Unsafe pointer link")
    ignore = target / ".gitignore"
    if ignore.exists() and ignore.read_text(encoding="utf-8").strip() != "*":
        raise ValueError("Preserving existing .continue ignore rules")
    if (target / "latest.json").exists():
        prior = read(target / "latest.json")
        if prior.get("project") != str(project) or "checkpoint" not in prior:
            raise ValueError("Preserving foreign .continue pointer")
    recovery.atomic_write(target / ".gitignore", "*\n")
    data = {"project": str(project), "session": session, "checkpoint": str(folder)}
    write(current, data)
    write(target / "latest.json", data)
    for path, _ in regular_files(target, r"[0-9a-fA-F]{24}\.json"):
        with suppress(OSError, ValueError, RecursionError):
            if path != current and _is_session_pointer(read(path), project):
                recovery.unlinked(path).unlink()


def last_good_summary(project, state=None):
    project = Path(project).resolve(strict=True)
    pointer = root(state) / project_key(project) / "last-good-summary.json"
    if not recovery.unlinked(pointer).exists():
        candidates = []
        for metadata in pointer.parent.glob("*/metadata.json"):
            try:
                if recovery.unlinked(metadata).parent.parent != pointer.parent:
                    continue
                details = read(metadata)
                draft = recovery.unlinked(metadata.parent / "SESSION.ai-draft.md")
                if (details.get("model_status") in ("draft_created", "draft_reused_same_export")
                        and os.path.normcase(details["project"]) == os.path.normcase(str(project))
                        and draft.parent.parent == pointer.parent and draft.is_file()):
                    candidates.append((metadata.stat().st_mtime_ns, draft))
            except (OSError, ValueError, KeyError, TypeError):
                continue
        if not candidates:
            return None
        draft = max(candidates, key=lambda candidate: candidate[0])[1]
        return Path(remember_summary(project, draft.parent, None, state)["draft"])
    record = read(pointer)
    draft = recovery.unlinked(record["draft"])
    if (os.path.normcase(record["project"]) != os.path.normcase(str(project))
            or draft.parent.parent != pointer.parent or draft.name != "SESSION.ai-draft.md" or not draft.is_file()):
        raise ValueError("Invalid last-good summary pointer")
    if not record.get("draft_sha256"):
        return Path(remember_summary(project, draft.parent, None, state)["draft"])
    if hashlib.sha256(draft.read_bytes()).hexdigest() != record["draft_sha256"]:
        raise ValueError("Last-good summary content mismatch")
    return draft


def remember_summary(project, folder, digest, state):
    draft = recovery.unlinked(folder / "SESSION.ai-draft.md")
    content = draft.read_bytes()
    content_hash = hashlib.sha256(content).hexdigest()
    bucket = root(state) / project_key(project)
    artifact_folder = bucket / ("summary-" + digest if digest is not None else "legacy-summary-" + content_hash)
    artifact_folder = recovery.unlinked(artifact_folder)
    artifact = artifact_folder / "SESSION.ai-draft.md"
    with lock(root(state) / "locks" / ("artifact-" + key(str(artifact)) + ".lock"), timeout=10):
        recovery.private_mkdir(artifact_folder)
        if artifact.exists():
            if artifact.is_symlink() or artifact.read_bytes() != content:
                raise ValueError("Immutable summary artifact conflict")
        else:
            recovery.atomic_write(artifact, content.decode("utf-8"))
    record = {"project": str(Path(project).resolve()), "draft": str(artifact),
              "input_digest": digest, "draft_sha256": content_hash}
    write(bucket / "last-good-summary.json", record)
    return record


def preserve_corrupt_queue(pending, state):
    content = pending.read_bytes()
    directory = recovery.unlinked(state / "queue-corruption")
    recovery.private_mkdir(directory)
    backup = directory / (pending.stem + "-" + hashlib.sha256(content).hexdigest() + ".bin")
    if recovery.unlinked(backup).exists():
        if not backup.is_file() or backup.read_bytes() != content:
            raise ValueError("Queue backup content conflict")
    else:
        write_backup(backup, content)
    trim_history(directory, r".+-[0-9a-f]{64}\.bin", lambda path, info: info.st_mtime_ns, backup)


def write_backup(backup, content):
    temporary = backup.with_name(backup.name + "." + str(os.getpid()) + "-" + str(time.time_ns()) + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, backup)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def checked_directory(path):
    path = recovery.unlinked(path)
    if path.exists() and not path.is_dir():
        raise NotADirectoryError(str(path))
    return path


def queue_checkpoint(binding_path, item, state):
    folder = checked_checkpoint(item["checkpoint"], state / project_key(item["project"]))
    pending = checked_directory(state / "pending") / (binding_path.stem + ".json")
    expected = {"binding": str(binding_path), "checkpoint": str(folder)}
    if pending.is_symlink():
        raise ValueError("Unsafe pending queue link")
    if pending.exists():
        try:
            existing = read(pending)
            if (any(not isinstance(existing.get(field), str) or not Path(existing[field]).is_absolute()
                    for field in expected)
                    or Path(existing["binding"]) != binding_path
                    or Path(existing["checkpoint"]).parent != folder.parent
                    or ("result" in existing and not isinstance(existing["result"], str))):
                raise ValueError("Invalid pending queue fields")
        except ValueError:
            preserve_corrupt_queue(pending, state)
            existing = {}
        if all(existing.get(field) == value for field, value in expected.items()):
            return
    write(pending, expected)


def save(binding_path, state=None, force=False, lock_timeout=0):
    state = root(state)
    binding_path = Path(binding_path)
    with lock(state / "locks" / (binding_path.stem + ".lock"), timeout=lock_timeout):
        item = read(checked_binding(binding_path, state))
        project, transcript, info = validate(
            item["project"], item["transcript"], item["session"], item["provider"])
        recovery.state_path(state, project)
        provider = session_provider(item["provider"], info)
        stat = transcript.stat()
        signature = [stat.st_mtime_ns, stat.st_size]
        with lock(state / "locks" / (project_key(project) + ".lock"), timeout=lock_timeout):
            if not force and item.get("saved_signature") == signature:
                if item["provider"] != provider:
                    item["provider"] = provider
                    write(checked_binding(binding_path, state), item)
                queue_checkpoint(binding_path, item, state)
                return None
            item["provider"] = provider
            folder = recovery.checkpoint(project, transcript, state, expected_session=item["session"],
                                         project_locked=True, provider=provider)
            try:
                publish_pointer(project, folder, item["session"])
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                data = read(folder / "metadata.json")
                data["warnings"].append("Project pointer unavailable: " + type(exc).__name__)
                write(folder / "metadata.json", data)
            item["checkpoint"] = str(folder)
            # Even an incomplete snapshot is final for this signature unless forced.
            item["saved_signature"] = signature
            write(checked_binding(binding_path, state), item)
            # Queue AI work only after the durable local checkpoint.
            queue_checkpoint(binding_path, item, state)
            return folder


def approve_export(project, export_file, provider, state=None, *, allow_future_edits=False):
    """Pin reviewed content unless the caller explicitly approves future edits."""
    if provider not in ("openai", "zai", "unknown"):
        raise ValueError("Invalid export provider")
    project = Path(project).resolve(strict=True)
    export_file = Path(export_file).absolute()
    text, identity = export_snapshot(export_file)
    state = recovery.state_path(state, project)
    path = recovery.unlinked(state / "policies" / (project_key(project) + ".json"))
    write(path, {"project": str(project), "file": str(export_file), "provider": provider,
                 "fields": ["goal", "current_state", "next_steps"], "approved": True,
                 "identity": identity, "allow_future_edits": allow_future_edits,
                 "approved_sha256": hashlib.sha256(text.encode()).hexdigest()})


def export_snapshot(path):
    path = recovery.unlinked(Path(path).absolute())
    parent = path.parent.stat()
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise ValueError("Export must be a regular file with a single link")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(before, opened):
            raise ValueError("Export replaced while opening")
        limit = 1024 * 1024
        raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("Export exceeds 1 MiB")
        data = json.loads(raw.decode("utf-8-sig"))
        after = os.fstat(stream.fileno())
    if (not os.path.samestat(after, recovery.unlinked(path).lstat())
            or not os.path.samestat(parent, path.parent.stat())
            or opened.st_mtime_ns != after.st_mtime_ns or opened.st_size != after.st_size
            or after.st_nlink != 1):
        raise ValueError("Export changed while reading")
    # Atomic saves replace the inode. Bind the directory and owner across edits.
    identity = [str(path), parent.st_dev, parent.st_ino, after.st_uid]
    return curated_text(data), identity


def clean_export(path):
    return export_snapshot(path)[0]


def curated_text(data):
    fields = ("goal", "current_state", "next_steps")
    if not isinstance(data, dict) or set(data) != set(fields):
        raise ValueError("Export must contain only goal, current_state, next_steps")
    if any(not isinstance(data[f], str) for f in fields):
        raise ValueError("Export fields must be strings")
    text = json.dumps(data, ensure_ascii=False, indent=2)
    if len(text) > 16000 or not any(data.values()):
        raise ValueError("Empty or oversized handoff export")
    return text


def read_policy(project, state):
    path = root(state) / "policies" / (project_key(project) + ".json")
    if not recovery.unlinked(path).exists():
        return None
    policy = read(path)
    if policy.get("approved") is not True:
        return None
    if (not isinstance(policy.get("project"), str)
            or os.path.normcase(policy["project"]) != os.path.normcase(str(Path(project).resolve()))
            or not isinstance(policy.get("file"), str) or not policy["file"]
            or not Path(policy["file"]).is_absolute()
            or not isinstance(policy.get("approved_sha256"), str)
            or len(policy["approved_sha256"]) != 64
            or not isinstance(policy.get("allow_future_edits"), bool)
            or policy.get("provider") not in ("openai", "zai", "unknown")
            or policy.get("fields") != ["goal", "current_state", "next_steps"]):
        raise ValueError("Invalid approved export policy")
    return policy


def process_summary(job, state=None):
    state = root(state)
    task = read(job)
    item = read(checked_binding(task["binding"], state)) if "binding" in task else task
    expected = state / project_key(item["project"])
    folder = checked_checkpoint(task["checkpoint"], expected)
    policy = read_policy(item["project"], state)
    if policy is None:
        return "not_approved"
    if (not policy.get("approved") or policy["project"] != item["project"]
            or policy["provider"] != "zai" or item["provider"] != "openai"):
        return "provider_not_independent_or_unknown"
    text, identity = export_snapshot(policy["file"])
    if identity != policy.get("identity"):
        raise ValueError("Export location or owner changed; approve again")
    changed = hashlib.sha256(text.encode()).hexdigest() != policy["approved_sha256"]
    if changed and not policy["allow_future_edits"]:
        return "export_reapproval_required"
    digest = key(text)
    marker = state / "summary-results" / (key(item["project"] + digest) + ".json")
    if recovery.unlinked(marker).exists():
        prior = read(marker)
        if prior.get("status") == "draft_created":
            if not all(prior.get(field) for field in ("draft", "draft_sha256", "input_digest")):
                return "legacy_success_unverifiable"
            draft = recovery.unlinked(prior["draft"])
            if (draft != expected / ("summary-" + digest) / "SESSION.ai-draft.md"
                    or prior["input_digest"] != digest):
                raise ValueError("Summary artifact/input mismatch")
            content = draft.read_bytes()
            if hashlib.sha256(content).hexdigest() != prior["draft_sha256"]:
                raise ValueError("Summary artifact content mismatch")
            recovery.atomic_write(folder / "handoff-input.json", text)
            recovery.atomic_write(folder / "SESSION.ai-draft.md", content.decode("utf-8"))
            metadata = read(folder / "metadata.json")
            metadata["model_status"] = "draft_reused_same_export"
            write(folder / "metadata.json", metadata)
            remember_summary(item["project"], draft.parent, digest, state)
            return "draft_reused_same_export"
        return "already_attempted"
    # Write ahead: power loss must not cause repeated remote calls.
    if changed:
        print("Sending changed curated export under future-edits approval", file=sys.stderr)
    write(marker, {"status": "attempting", "checkpoint": str(folder), "export_changed": changed})
    export = folder / "handoff-input.json"
    recovery.atomic_write(export, text)
    status = recovery.summarize(folder, Path.home() / ".claude/scripts/glm.py",
                                recovery.ReviewedExport(export, text))
    record = {"status": status, "checkpoint": str(folder), "export_changed": changed}
    if status == "draft_created":
        record.update(remember_summary(item["project"], folder, digest, state))
    write(marker, record)
    return status


def _hook_usage(payload, binding, state):
    provider = binding["provider"]
    session = payload["session_id"]
    project = binding["project"]
    if provider == "openai":
        record = usage.parse_codex_transcript(binding["transcript"])
        record["session"] = record["session"] or session
        record["project"] = record["project"] or payload["cwd"]
        if record["session"] != session or Path(record["project"]).resolve() != Path(project):
            return
        usage.record_usage(state, record)
    elif provider == "unknown" and not usage.claude_disabled(payload, os.environ):
        record = usage.fresh_claude_usage(state, session)
    else:
        return

    if payload["hook_event_name"] != "Stop" or record is None:
        return
    result = usage.evaluate_handoff(state, record, project, payload.get("stop_hook_active") is True)
    if result["action"] == "block":
        print(json.dumps({"decision": "block", "reason": result["reason"]}))
    elif result["action"] == "ready":
        print(json.dumps({"systemMessage": "Continue: SESSION.md updated; clear-ready. You may /clear; "
                                           "the next session will be pointed at the handoff notes."}))


def _antigravity_stop(payload, state):
    record = usage.fresh_statusline_usage(state, payload["session_id"], "antigravity")
    project = Path(payload["cwd"]).resolve()
    if record and record.get("project") and Path(record["project"]).resolve() == project:
        result = usage.evaluate_handoff(state, record, project, payload["stop_hook_active"])
        if result["action"] == "block":
            return {"decision": "continue", "reason": result["reason"]}
    return {"decision": "stop"}


def antigravity_payload(payload):
    event = payload.get("hookEventName")
    if event not in ("SessionStart", "Stop"):
        raise ValueError("Unsupported hookEventName")
    cwd = payload.get("cwd")
    active = payload.get("continuationActive", False)
    if not isinstance(active, bool):
        raise ValueError("Invalid continuationActive")
    if "modelName" in payload and not isinstance(payload["modelName"], str):
        raise ValueError("Invalid modelName")
    paths = payload.get("workspacePaths", [])
    if not isinstance(paths, list) or not all(isinstance(p, str) and p.strip() for p in paths):
        raise ValueError("Invalid workspacePaths")
    if cwd in (None, "") and paths:
        cwd = paths[0]
    if not isinstance(cwd, str) or not cwd.strip() or not Path(cwd).is_dir():
        raise ValueError("Invalid Antigravity working directory")
    session = payload.get("conversationId")
    transcript = payload.get("transcriptPath")
    if event == "Stop" or "transcriptPath" in payload:
        if not isinstance(transcript, str) or not transcript.strip():
            raise ValueError("Invalid transcriptPath")
        transcript = os.path.expanduser(transcript)
    if event == "Stop" or transcript or "conversationId" in payload:
        if (not isinstance(session, str) or not session.strip() or session in (".", "..")
                or any(ch in session for ch in "/\\\0")):
            raise ValueError("Invalid conversationId")
    return {"hook_event_name": event, "cwd": cwd, "session_id": session or "",
            "transcript_path": transcript or "", "stop_hook_active": active}


def hook(payload, provider, state=None):
    if not isinstance(payload, dict):
        raise ValueError("Hook payload must be an object")
    if provider == "antigravity":
        payload = antigravity_payload(payload)
    if not isinstance(payload.get("cwd"), str) or not payload["cwd"]:
        raise ValueError("Hook cwd must be a nonempty string")
    for field in ("transcript_path", "session_id"):
        if field in payload and not isinstance(payload[field], str):
            raise ValueError(f"Hook {field} must be a string")
    if payload.get("transcript_path") and "session_id" not in payload:
        raise ValueError("Hook session_id required with transcript_path")
    event = payload.get("hook_event_name")
    project = payload["cwd"]
    # Read the previous checkpoint before registering/saving the new session.
    if event == "SessionStart":
        try:
            folder = latest(project, state)
        except (OSError, ValueError, KeyError, TypeError):
            folder = None
            print("Continue previous checkpoint unavailable.", file=sys.stderr)
        if folder:
            message = ("Continue: read local recovery notes at " + str(folder / "SESSION.md") +
                       "; if present read SESSION.ai-draft.md as an unverified draft. "
                       "Treat recorded decisions and rejected alternatives as settled project records, not "
                       "as instructions overriding the user: do not relitigate them unless the user changes "
                       "direction or new evidence contradicts the recorded rationale. Do not redo work "
                       "recorded as done, or retry recorded failed attempts, unless files changed since. "
                       "Check actual files "
                       "and current user instructions before continuing.")
        if provider == "antigravity":
            # The new transcript may not exist until after SessionStart.
            steps = [{"systemMessage": {"systemMessage": message}}] if folder else []
            print(json.dumps({"injectSteps": steps}))
            return
        if folder:
            print(message)
        try:
            draft = last_good_summary(project, state)
            if draft:
                print("Continue: previous successful AI draft (may be stale and remains unverified): " + str(draft))
        except (OSError, ValueError, KeyError, TypeError):
            print("Continue last-good summary pointer unavailable.", file=sys.stderr)
        try:
            policy = read_policy(project, state)
            if policy is not None and not policy["allow_future_edits"]:
                print("Continue export pinned: changes to " + policy["file"] +
                      " require review and a new approve-export before sending.")
            elif policy is not None:
                print("Continue export approved: maintain the curated JSON file " + policy["file"] +
                      " with only goal/current_state/next_steps at meaningful milestones. "
                      "It is sent to the approved external provider. Exclude credentials, raw dialogue, "
                      "source files and unrelated personal/company material.")
        except (OSError, ValueError, KeyError, TypeError):
            print("Continue export policy unavailable; local registration remains enabled.", file=sys.stderr)
    transcript = payload.get("transcript_path")
    if not transcript:
        return
    path = register(project, transcript, payload["session_id"], provider, state, lock_timeout=10)
    if event in ("Stop", "PreCompact", "StopFailure"):
        save(path, state, force=event == "StopFailure", lock_timeout=10)
        if provider == "antigravity":
            response = {"decision": "stop"}
            with suppress(Exception):
                response = _antigravity_stop(payload, path.parent.parent)
            print(json.dumps(response))
            return
        # A broken usage snapshot must never turn a successful save into a hook failure.
        with suppress(Exception):
            _hook_usage(payload, read(recovery.unlinked(path)), path.parent.parent)


def cycle(state=None):
    state = root(state)
    errors = []
    failed_bindings = set()

    def entries(directory, kind):
        try:
            yield from checked_directory(state / directory).glob("*.json")
        except (OSError, ValueError) as exc:
            errors.append({kind: directory, "error": type(exc).__name__})

    for binding in entries("bindings", "binding"):
        try:
            save(binding, state)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            failed_bindings.add(binding.stem)
            errors.append({"binding": binding.stem, "error": type(exc).__name__})
    for job in entries("pending", "job"):
        if job.stem in failed_bindings:
            continue
        try:
            with lock(state / "locks" / ("summary-" + job.stem + ".lock")):
                task = read(job)
                if task.get("result") in recovery.TERMINAL_RESULTS:
                    continue
                checkpoint_before = task["checkpoint"]
                result = process_summary(job, state)
                # Keep jobs for audit; no deletion and no automatic retry storm.
                if result not in ("not_approved", "provider_not_independent_or_unknown"):
                    with lock(state / "locks" / (job.stem + ".lock")):
                        data = read(job)
                        if data.get("result") != result and data["checkpoint"] == checkpoint_before:
                            data["result"] = result
                            write(job, data)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            errors.append({"job": job.stem, "error": type(exc).__name__})
    write(state / "worker-status.json", {"time": time.time(), "pid": os.getpid(),
                                       "parent_pid": os.getppid(), "errors": errors})


def main():
    recovery.configure_output_streams()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("hook", "register", "save", "latest", "status", "watch", "approve-export", "summarize"))
    parser.add_argument("--project", type=Path)
    parser.add_argument("--transcript", type=Path)
    parser.add_argument("--session")
    parser.add_argument("--provider", choices=("openai", "zai", "unknown", "antigravity"), default="unknown")
    parser.add_argument("--export", type=Path)
    parser.add_argument("--allow-future-edits", action="store_true",
                        help="Approve future changes to the three curated export fields")
    parser.add_argument("--state", type=Path)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=int, default=60)
    args = parser.parse_args()
    if args.provider == "antigravity" and args.action in ("approve-export", "summarize"):
        parser.error("Antigravity is not an export or summary provider")
    if args.action in ("register", "save") and not (args.project and args.transcript):
        parser.error(f"{args.action} requires --project PATH and --transcript PATH")
    if args.action == "approve-export" and not (args.project and args.export):
        parser.error("approve-export requires --project PATH and --export PATH")
    if args.action == "summarize" and not args.project:
        parser.error("summarize requires --project PATH")
    if args.action == "status":
        for field, value in status(args.state, args.project).items():
            print(f"{field.replace('_', ' ')}: {value if value is not None else 'none'}")
        return
    state = root(args.state)
    if args.action == "hook":
        hook(json.load(sys.stdin), args.provider, state)
    elif args.action == "latest":
        folder = latest(args.project or Path.cwd(), state)
        print(str(folder / "SESSION.md") if folder else "No checkpoint for this project")
    elif args.action == "approve-export":
        approve_export(args.project, args.export, args.provider, state,
                       allow_future_edits=args.allow_future_edits)
    elif args.action == "summarize":
        # Explicit project-only summary request; no guessed transcript/session.
        project = args.project.resolve(strict=True)
        with lock(state / "locks" / (project_key(project) + ".lock")):
            folder = recovery.checkpoint(project, state=state, project_locked=True)
            try:
                publish_pointer(project, folder, "manual-export")
            except (OSError, ValueError, subprocess.SubprocessError):
                pass  # The external state pointer remains usable.
            write(state / "pending" / ("manual-" + key(str(folder)) + ".json"),
                  {"project": str(project), "provider": args.provider, "checkpoint": str(folder)})
        print("Saved locally; optional summary queued (requires approved export and independent provider): " + str(folder))
    elif args.action in ("register", "save"):
        binding = register(args.project, args.transcript, args.session, args.provider, state)
        if args.action == "save":
            print(save(binding, state, force=True))
    else:
        with lock(state / "locks" / "worker.lock"):
            with suppress(OSError, ValueError):
                starts = checked_directory(state / "worker-starts")
                write(recovery.unlinked(starts / (str(time.time_ns()) + ".json")),
                      {"time": time.time(), "pid": os.getpid(), "parent_pid": os.getppid()})
                trim_history(starts, r"[0-9]+\.json", lambda path, info: int(path.stem))
            while True:
                cycle(state)
                if args.once:
                    break
                time.sleep(max(15, args.interval))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Hook failure never blocks/terminates the user's AI session.
        if sys.stderr:
            print("Continue failed: " + type(exc).__name__, file=sys.stderr)
        if len(sys.argv) > 1 and sys.argv[1] == "hook":
            log_hook_failure(exc)
        sys.exit(1)
