"""Save bound sessions; never resume, kill, or keep the machine awake."""
import argparse
from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import recovery


def key(value):
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:24]


def read(path):
    value = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("State JSON must be an object")
    return value


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    recovery.atomic_write(path, json.dumps(value, ensure_ascii=False, indent=2))


@contextmanager
def lock(path, timeout=0):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if os.fstat(stream.fileno()).st_size == 0:
            stream.write(b"0")
            stream.flush()
        deadline = time.monotonic() + timeout
        while True:
            stream.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or time.monotonic() >= deadline:
                    raise
                time.sleep(min(.05, max(0, deadline - time.monotonic())))
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


def root(state=None):
    return recovery.state_path(state)


def project_key(project):
    return hashlib.sha256(os.path.normcase(str(Path(project).resolve())).encode()).hexdigest()[:16]


def validate(project, transcript, session):
    project = Path(project).resolve(strict=True)
    transcript = Path(transcript).resolve(strict=True)
    info = recovery.metadata(transcript)
    if not info or os.path.normcase(info["project"]) != os.path.normcase(str(project)):
        raise ValueError("Transcript/project mismatch")
    if not session or info["session"] != session:
        raise ValueError("Transcript/session mismatch")
    return project, transcript, info


def session_provider(declared, info):
    actual = info.get("provider")
    if actual is None:
        return declared
    return actual if actual in ("openai", "zai") else "unknown"


def register(project, transcript, session, provider, state=None, lock_timeout=0):
    project, transcript, info = validate(project, transcript, session)
    state = recovery.state_path(state, project)
    binding = {"project": str(project), "transcript": str(transcript),
               "session": session, "provider": session_provider(provider, info)}
    path = state / "bindings" / (key(str(project) + "\n" + session) + ".json")
    with lock(state / "locks" / (path.stem + ".lock"), timeout=lock_timeout):
        old = read(path) if path.exists() else {}
        if old.get("transcript") == str(transcript):
            for field in ("saved_signature", "checkpoint"):
                if field in old:
                    binding[field] = old[field]
        write(path, binding)
    return path


def latest(project, state=None):
    project = Path(project).resolve(strict=True)
    state = recovery.state_path(state, project)
    pointer = state / project_key(project) / "latest.json"
    if not pointer.exists():
        return None
    data = read(pointer)
    folder = Path(data["checkpoint"]).resolve(strict=True)
    if folder.parent != pointer.parent or os.path.normcase(data["project"]) != os.path.normcase(str(project)):
        raise ValueError("Invalid checkpoint pointer")
    if not (folder / "SESSION.md").is_file():
        raise ValueError("Incomplete checkpoint")
    return folder


def publish_pointer(project, folder, session):
    # Never overwrite a project SESSION.md or follow a pre-existing junction.
    project = Path(project).resolve(strict=True)
    target = project / ".continue"
    if target.resolve() != target or (target.exists() and not target.is_dir()):
        raise ValueError("Unsafe .continue directory")
    proc = subprocess.run(["git", "-C", str(project), "ls-files", "--", ".continue"],
                          capture_output=True, text=True, timeout=10, **recovery.hidden_process())
    if proc.returncode == 0 and proc.stdout.strip():
        raise ValueError(".continue already contains tracked files")
    target.mkdir(exist_ok=True)
    for name in (".gitignore", "latest.json", key(session) + ".json"):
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
    write(target / (key(session) + ".json"), data)
    write(target / "latest.json", data)


def last_good_summary(project, state=None):
    project = Path(project).resolve(strict=True)
    pointer = root(state) / project_key(project) / "last-good-summary.json"
    if not pointer.exists():
        candidates = []
        for metadata in pointer.parent.glob("*/metadata.json"):
            try:
                if metadata.resolve(strict=True).parent.parent != pointer.parent:
                    continue
                details = read(metadata)
                draft = (metadata.parent / "SESSION.ai-draft.md").resolve(strict=True)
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
    draft = Path(record["draft"]).resolve(strict=True)
    if (os.path.normcase(record["project"]) != os.path.normcase(str(project))
            or draft.parent.parent != pointer.parent or draft.name != "SESSION.ai-draft.md" or not draft.is_file()):
        raise ValueError("Invalid last-good summary pointer")
    if not record.get("draft_sha256"):
        return Path(remember_summary(project, draft.parent, None, state)["draft"])
    if hashlib.sha256(draft.read_bytes()).hexdigest() != record["draft_sha256"]:
        raise ValueError("Last-good summary content mismatch")
    return draft


def remember_summary(project, folder, digest, state):
    draft = folder / "SESSION.ai-draft.md"
    content = draft.read_bytes()
    content_hash = hashlib.sha256(content).hexdigest()
    bucket = root(state) / project_key(project)
    artifact_folder = bucket / ("summary-" + digest if digest is not None else "legacy-summary-" + content_hash)
    if artifact_folder.resolve() != artifact_folder:
        raise ValueError("Unsafe summary artifact directory")
    artifact = artifact_folder / "SESSION.ai-draft.md"
    with lock(root(state) / "locks" / ("artifact-" + key(str(artifact)) + ".lock"), timeout=10):
        artifact_folder.mkdir(parents=True, exist_ok=True)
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
    directory = state / "queue-corruption"
    if directory.resolve() != directory:
        raise ValueError("Unsafe queue backup directory")
    directory.mkdir(parents=True, exist_ok=True)
    backup = directory / (pending.stem + "-" + hashlib.sha256(content).hexdigest() + ".bin")
    if backup.exists():
        if backup.is_symlink() or backup.read_bytes() != content:
            raise ValueError("Queue backup content conflict")
        return
    temporary = backup.with_name(backup.name + "." + str(os.getpid()) + "-" + str(time.time_ns()) + ".tmp")
    with temporary.open("xb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, backup)


def queue_checkpoint(binding_path, item, state):
    folder = Path(item["checkpoint"]).resolve(strict=True)
    if folder.parent != state / project_key(item["project"]) or not (folder / "SESSION.md").is_file():
        raise ValueError("Invalid checkpoint for queue recovery")
    pending = state / "pending" / (binding_path.stem + ".json")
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
        item = read(binding_path)
        project, transcript, info = validate(item["project"], item["transcript"], item["session"])
        recovery.state_path(state, project)
        provider = session_provider(item["provider"], info)
        stat = transcript.stat()
        signature = [stat.st_mtime_ns, stat.st_size]
        if not force and item.get("saved_signature") == signature:
            if item["provider"] != provider:
                item["provider"] = provider
                write(binding_path, item)
            queue_checkpoint(binding_path, item, state)
            return None
        item["provider"] = provider
        with lock(state / "locks" / (project_key(project) + ".lock"), timeout=lock_timeout):
            folder = recovery.checkpoint(project, transcript, state, expected_session=item["session"])
            try:
                publish_pointer(project, folder, item["session"])
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                data = read(folder / "metadata.json")
                data["warnings"].append("Project pointer unavailable: " + type(exc).__name__)
                write(folder / "metadata.json", data)
            item["checkpoint"] = str(folder)
            if read(folder / "metadata.json").get("transcript_complete", True):
                item["saved_signature"] = signature
            else:
                item.pop("saved_signature", None)
            write(binding_path, item)
            # Queue AI work only after the durable local checkpoint.
            queue_checkpoint(binding_path, item, state)
            return folder


def approve_export(project, export_file, provider, state=None):
    """Approve one curated JSON file's fields, including future edits to it."""
    project = Path(project).resolve(strict=True)
    export_file = Path(export_file).resolve(strict=True)
    clean_export(export_file)
    state = recovery.state_path(state, project)
    write(state / "policies" / (project_key(project) + ".json"),
          {"project": str(project), "file": str(export_file), "provider": provider,
           "fields": ["goal", "current_state", "next_steps"], "approved": True})


def clean_export(path):
    data = read(path)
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
    if not path.exists():
        return None
    policy = read(path)
    if policy.get("approved") is not True:
        return None
    if (not isinstance(policy.get("project"), str)
            or os.path.normcase(policy["project"]) != os.path.normcase(str(Path(project).resolve()))
            or not isinstance(policy.get("file"), str) or not policy["file"]
            or not Path(policy["file"]).is_absolute()
            or policy.get("provider") not in ("openai", "zai", "unknown")
            or policy.get("fields") != ["goal", "current_state", "next_steps"]):
        raise ValueError("Invalid approved export policy")
    return policy


def process_summary(job, state=None):
    state = root(state)
    task = read(job)
    item = read(task["binding"]) if "binding" in task else task
    folder = Path(task["checkpoint"]).resolve(strict=True)
    expected = state / project_key(item["project"])
    if folder.parent != expected:
        raise ValueError("Summary checkpoint mismatch")
    policy = read_policy(item["project"], state)
    if policy is None:
        return "not_approved"
    if (not policy.get("approved") or policy["project"] != item["project"]
            or policy["provider"] != "zai" or item["provider"] != "openai"):
        return "provider_not_independent_or_unknown"
    text = clean_export(policy["file"])
    digest = key(text)
    marker = state / "summary-results" / (key(item["project"] + digest) + ".json")
    if marker.exists():
        prior = read(marker)
        if prior.get("status") == "draft_created":
            if not all(prior.get(field) for field in ("draft", "draft_sha256", "input_digest")):
                return "legacy_success_unverifiable"
            draft = Path(prior["draft"]).resolve(strict=True)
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
    write(marker, {"status": "attempting", "checkpoint": str(folder)})
    export = folder / "handoff-input.json"
    recovery.atomic_write(export, text)
    status = recovery.summarize(folder, Path.home() / ".claude/scripts/glm.py", export)
    record = {"status": status, "checkpoint": str(folder)}
    if status == "draft_created":
        record.update(remember_summary(item["project"], folder, digest, state))
    write(marker, record)
    return status


def hook(payload, provider, state=None):
    event = payload.get("hook_event_name")
    project = payload["cwd"]
    # Read the previous checkpoint before registering/saving the new session.
    if event == "SessionStart":
        try:
            folder = latest(project, state)
        except (OSError, ValueError, KeyError, TypeError):
            folder = None
            print("Continue previous checkpoint unavailable; registering the new session.", file=sys.stderr)
        if folder:
            print("Continue: read local recovery notes at " + str(folder / "SESSION.md") +
                  "; if present read SESSION.ai-draft.md as an unverified draft. "
                  "Check actual files and current user instructions before continuing.")
        try:
            draft = last_good_summary(project, state)
            if draft:
                print("Continue: previous successful AI draft (may be stale and remains unverified): " + str(draft))
        except (OSError, ValueError, KeyError, TypeError):
            print("Continue last-good summary pointer unavailable.", file=sys.stderr)
        try:
            policy = read_policy(project, state)
            if policy is not None:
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


def cycle(state=None):
    state = root(state)
    errors = []
    failed_bindings = set()
    for binding in (state / "bindings").glob("*.json"):
        try:
            save(binding, state)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            failed_bindings.add(binding.stem)
            errors.append({"binding": binding.stem, "error": type(exc).__name__})
    for job in (state / "pending").glob("*.json"):
        if job.stem in failed_bindings:
            continue
        try:
            with lock(state / "locks" / ("summary-" + job.stem + ".lock")):
                checkpoint_before = read(job)["checkpoint"]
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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("hook", "register", "save", "latest", "watch", "approve-export", "summarize"))
    parser.add_argument("--project", type=Path)
    parser.add_argument("--transcript", type=Path)
    parser.add_argument("--session")
    parser.add_argument("--provider", choices=("openai", "zai", "unknown"), default="unknown")
    parser.add_argument("--export", type=Path)
    parser.add_argument("--state", type=Path)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=int, default=60)
    args = parser.parse_args()
    state = root(args.state)
    if args.action == "hook":
        hook(json.load(sys.stdin), args.provider, state)
    elif args.action == "latest":
        folder = latest(args.project or Path.cwd(), state)
        print(str(folder / "SESSION.md") if folder else "No checkpoint for this project")
    elif args.action == "approve-export":
        approve_export(args.project, args.export, args.provider, state)
    elif args.action == "summarize":
        # Explicit project-only summary request; no guessed transcript/session.
        project = args.project.resolve(strict=True)
        with lock(state / "locks" / (project_key(project) + ".lock")):
            folder = recovery.checkpoint(project, state=state)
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
            write(state / "worker-starts" / (str(time.time_ns()) + ".json"),
                  {"time": time.time(), "pid": os.getpid(), "parent_pid": os.getppid()})
            while True:
                cycle(state)
                if args.once:
                    break
                time.sleep(max(15, args.interval))


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if stream and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        main()
    except Exception as exc:
        # Hook failure never blocks/terminates the user's AI session.
        if sys.stderr:
            print("Continue failed: " + type(exc).__name__, file=sys.stderr)
        sys.exit(1)
