# 37_continue

**English** · [한국어](README.ko.md)

[![Tests](https://github.com/hunkyukang/37-continue/actions/workflows/test.yml/badge.svg)](https://github.com/hunkyukang/37-continue/actions/workflows/test.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
![MIT](https://img.shields.io/badge/license-MIT-green)


**Engines stop. The handoff stays.** Local, zero-LLM checkpoints for Codex, Claude Code, and Antigravity CLI sessions — when token usage runs out, context fills up, or a session dies, another AI (or a human) picks up from the last successful checkpoint.

If goal mode and Ralph loops are the engine that drives work to completion, 37_continue is the insurance that the handoff survives the engine stopping. It does not judge completion or run autonomously; pair it with goal mode or a Ralph loop for that.

- **No model call to save** — checkpoints succeed offline, on local disk only
- **No raw-log auto-upload** — external summaries only send an export you explicitly approved
- **Never expires by age** — dormant projects keep their recovery point for months; newest 20 checkpoints per project by default (protected ones may exceed that)

```text
Codex token limit hit / context full / crash
        -> local checkpoint (no model call, owner-only files)
        -> Claude Code, Antigravity CLI, a fresh Codex session, or a human picks it up
```

![Terminal demo: saving a checkpoint and picking it up](demo.gif)

## Quick start

Requires Python 3.10+. Install the hooks once (existing settings are backed up and merged, never replaced):

```sh
python install_hooks.py
```

All three clients save a local checkpoint on `Stop`. On `SessionStart`, the next session gets the path to the project's latest checkpoint notes.

- **Codex and Claude Code** also save on `PreCompact`. At 80% context or 90% token usage, the hook asks the agent once to write up `SESSION.md` before you run `/clear` yourself. In Codex, review and trust the hooks via `/hooks` before using them.
- **Antigravity CLI** uses the `37-continue` group in `~/.gemini/config/hooks.json`. Its [hooks](https://antigravity.google/docs/hooks/) have no `PreCompact` equivalent or `StopFailure` event. The status line supplies context and quota readings because hook payloads omit usage. At 80% context or 90% quota usage, the Stop hook asks the agent once to update `SESSION.md`.

```sh
python recovery.py --project <project path> --transcript <transcript path>
python recovery.py --list
# Read-only inventory of state and project checkpoints
python continuity.py status
python continuity.py status --project <project path> --state <state path>
python continuity.py save --project <project path> --transcript <transcript path>
python continuity.py latest --project <project path>
```

## Support and limits

| Environment | Support |
| --- | --- |
| Linux | Supported, verified end to end with the real Codex client (2026-12-15) |
| Windows | Supported: full test suite (209 tests, 16 skipped), fresh hook installation into an isolated profile (run twice, idempotent), and an Antigravity Stop-hook checkpoint save verified on a real Windows machine (2026-12-28, suite re-verified 2026-12-29). Real Codex client hook execution verified on a real Windows machine (2026-12-29): after trust approval, the Stop hook created checkpoints and recorded token usage. Scheduled-task installation is **not yet verified** |
| macOS | Supported: full test suite passes on GitHub Actions macOS runners in CI (2026-12-29). Real-client hook execution is **not yet verified** |

What it deliberately does **not** do: no auto-resume, no killing or restarting sessions, no keeping the machine awake, no raw-log auto-upload. Usage detection excludes Claude Code routed through GLM/z.ai or other non-Anthropic hosts.

## Goal mode / Ralph loop vs 37_continue

|  | Goal mode / Ralph loop | 37_continue |
| --- | --- | --- |
| Role | Engine that drives work to completion | Insurance for when the engine stops |
| Setup | A completion condition or a task list (PRD) | Install hooks once; works with interactive sessions as-is |
| When token/context limits hit | The loop stops inside that tool | Latest checkpoint is already on local disk |
| Next actor | Same tool, next iteration | Codex, Claude Code, Antigravity CLI, or a human |
| Model call to checkpoint | Varies by tool | **Zero** — offline save |
| Data leaving the machine | Varies by tool | **None automatically**; explicit export approval only |
| Dormant project | State may age out with the tool | Checkpoints never expire by date |

Use them together: let goal mode or a Ralph loop drive, and let 37_continue catch what they drop.


## Usage detection and handoff

Run `python install_hooks.py` to merge hooks and back up existing settings before changes. In all three clients, the `Stop` hook checks two thresholds after saving a checkpoint.

| Case | Trigger | Environment variable | Default |
| --- | --- | --- | --- |
| 1. Context | Context window usage reaches the threshold | `CONTINUE_CONTEXT_THRESHOLD_PERCENT` | 80% |
| 2. Token usage or quota | The highest usage across token windows (Codex and Claude Code) or enabled quota buckets reporting `remaining_fraction` (Antigravity CLI) reaches the threshold | `CONTINUE_QUOTA_THRESHOLD_PERCENT` | 90% |

Set either variable to a number greater than 0 and at most 100. An invalid value disables only that threshold. Token usage or quota takes priority if both thresholds are reached.

At each threshold crossing, the hook asks the agent once to organize the project's `SESSION.md` under fixed headings: goal, current state, done **with evidence**, failed attempts, decisions **with rationale**, rejected alternatives **with rationale**, assumptions and constraints, acceptance criteria, unresolved items and next steps. Done cites its evidence (tests run, commits) so finished work is not redone or re-verified, and failed attempts keep their error text so the same dead end is not retried, then stop. Recording why a decision was made — and why the alternatives were rejected — is what stops the next session from relitigating settled choices. If the notes change but a heading is missing, the hook reminds the agent once instead of declaring the handoff clear-ready. On the next `SessionStart`, the resumed agent is told to treat recorded decisions and rejected alternatives as settled unless the user changes direction or new evidence contradicts the recorded rationale. Once both readings are known and usage is more than 10 percentage points below each enabled threshold, a later crossing can trigger another instruction in the same session. In Codex and Claude Code, when a later `Stop` detects a change in the file's contents, it sends one `clear-ready` notice. **Review the notes and run `/clear` manually.** The tool never clears a session, restarts a client or kills a process automatically.

- **Antigravity CLI** reads `statusline.py --provider antigravity` through `statusLine` in `~/.gemini/antigravity-cli/settings.json`. The installer sets `stack_with_default` to `true`. If you already have a different custom status line, the installer preserves it. To enable detection, manually set `statusLine` to the JSON object printed in the warning. Only readings from the same session and project within the last 30 minutes count. Quota detection ignores buckets that report only `remaining_amount`. The hook returns `continue` with the handoff request once and returns `stop` when `continuationActive` is true.
- **Claude Code** usage detection requires `statusline.py`. The installer adds a missing `statusLine` in `~/.claude/settings.json` or updates the path for its own command. It preserves other status lines, including commands pointing to a previous installation path. To switch manually, set `statusLine` to the JSON object printed in the installer warning, which includes the exact command. Detection excludes Claude Code using GLM models or routed through z.ai or other non-Anthropic hosts.
- **Codex** reads `token_count` events near the end of the transcript. The format is unofficial. Readings that cannot be parsed remain unknown and cannot trigger a handoff.
- Run `python continuity.py status` to see the latest usage, active thresholds, handoff phase and reason.

## Principles

- Saving a local checkpoint must succeed without any model call or network.
- Verified file state is recorded separately from inferred intent.
- Records are stored per project. For Antigravity CLI transcripts without project metadata, 37_continue uses the hook’s `cwd` (or the first entry in `workspacePaths`) and requires the path to end in `.gemini/antigravity-cli/brain/<conversationId>/.system_generated/logs/transcript.jsonl` with the hook’s conversation ID. This check cannot independently verify the project. If project or session metadata conflicts with the hook, the transcript tail is omitted.
- If the summary model fails or returns empty output, the last good handoff is preserved.
- No auto-resume, no killing other AI processes, no keeping the machine awake. Running sessions are never restarted.
- Raw logs are never auto-uploaded. External summarization only sends an export file the user explicitly approved.

## Layout

| File | Role |
| --- | --- |
| `recovery.py` | Checkpoint save/list/select, optional GLM summary |
| `continuity.py` | Session register/save/latest handoff, hook entry point, export approval |
| `usage.py` | Parses usage, checks thresholds and tracks handoff progress |
| `statusline.py` | Displays and records Claude Code and Antigravity CLI usage locally |
| `install_hooks.py` | Merges hooks without replacing existing handlers (with backup) |
| `summary_bridge.py` | API format bridge for the summary helper |
| `test_recovery.py`, `test_continuity.py`, `test_usage.py` | Regression tests |

<details>
<summary>Checkpoint retention, privacy and security details</summary>

## Checkpoint retention

- Checkpoints never expire by age or date. Pruning runs only after a new checkpoint is saved for that project. Reads and saves in other projects leave dormant buckets untouched, so their latest checkpoints survive indefinitely.
- Each project keeps its newest **20** checkpoints by default. Set `CONTINUE_KEEP_CHECKPOINTS` to a positive integer to change the count. Zero, negative and non-integer values disable pruning.
- The new checkpoint, the bucket’s `latest.json` target and any transcript tail holders needed by retained checkpoints are always protected. Protected checkpoints can raise the total above the limit.
- Jobs in `state/pending` with a terminal result (`draft_created`, `draft_reused_same_export`, `already_attempted` or `legacy_success_unverifiable`) remain as audit records until the next checkpoint for the same binding replaces the job file. In the meantime, the worker skips these jobs and they no longer protect their checkpoints. Missing, unknown and other results such as `export_reapproval_required` keep the checkpoint protected and eligible for retry.
- A binding protects its checkpoint when the corresponding job is absent or points to the same or an older checkpoint. For different targets, pruning compares `created_ns` in both `metadata.json` files and skips the run if either value is missing or invalid. A `summary-results` marker protects the folder containing its draft. Its source checkpoint reference is for audit only.
- Registration cleans up other bindings in the same project only when the transcript is missing and the job is absent or terminal. Busy bindings are skipped. Pointer publication removes only valid superseded session pointers for that project from `.continue`, keeping malformed records, the current session file and `latest.json`.
- On startup the worker keeps the newest 20 numeric JSON files in `state/worker-starts` by filename. After a queue backup, `state/queue-corruption` keeps up to 20 backups, including the just-preserved file and the newest others by modification time. Cleanup is best-effort. No files are deleted based on age or date.
- After a successful hook install, the installer keeps the newest 20 matching backup folders by name directly under `state/config-backups`. Backups never expire by age.
- Lock files, export policies, summary result markers and draft artifacts are intentionally retained as small records. `status` shows their counts and total state usage. Add `--project` for the project's checkpoint count, bytes and latest path. Use `--state` to inspect a specific state directory.
- When the transcript tail matches the previous latest checkpoint by SHA-256, `metadata.json` records the folder holding the original in `transcript_tail_dedup_from`. The new folder omits `transcript-tail.jsonl`.
- After an incomplete transcript capture, the worker now waits for the transcript’s modification time in nanoseconds or byte size to change before saving again. Run `continuity.py save` to force an immediate retry.
- Each bucket’s `pruning.log` records checkpoint IDs and counts and starts over before exceeding 64 KiB. Pruning skips that save if protection state is unreadable or invalid, or if any summary lock is unavailable. Pruning warnings appear in both `metadata.json` and `latest.json`. `git-status.txt` is capped at 256 KiB including a truncation marker when needed.

## Privacy and security

- Checkpoints may contain absolute project paths and transcript excerpts. They stay in the local state directory and are never committed here.
- Atomic writes use owner-only permissions (`0600`) from creation where supported, and state directories are created `0700` on POSIX. Git status checks run with repository-configured helpers such as `core.fsmonitor` disabled. The one-shot `--glm-input` file also rejects symlinks and is identity-checked before sending. Checkpoint, binding and lock paths reject symlinks. A linked project `SESSION.md` is skipped with a warning. Keep state private because path checks cannot prevent every concurrent directory swap.
- External summarization is off by default. For a one-time `recovery.py --glm --glm-input` request, review the input file yourself. For queued summaries, `continuity.py approve-export` pins the SHA-256 of the validated JSON by default. Only the three string fields `goal`, `current_state`, and `next_steps` are allowed. Review and approve again after changes or when upgrading from an older approval.
- The Python function `approve_export` also pins content by default (`allow_future_edits=False`). To include subsequent edits, use `--allow-future-edits` on the CLI or pass `allow_future_edits=True` in Python. Both modes reject links and check the path, parent directory identity and OS-reported owner. Editable approval accepts same-owner regular file replacements so editors can save atomically. Anyone able to make such edits could cause new text to be sent. Keep the export in a trusted directory. The worker warns on stderr before sending changed content and records `export_changed` in the summary result.
- Corrupt state files are recovered while preserving the original bytes.
- Before attaching a checkpoint to a bug report, check it for paths and transcript excerpts.

</details>

## Verification status

- GitHub Actions CI runs the test suite on Ubuntu and Windows with Python 3.10 and 3.13, plus macOS with Python 3.13.
- `python3 -m unittest test_recovery test_continuity test_usage`: 209 tests on Linux, 204 passed, 5 skipped (Windows-only tests and tests requiring `pwsh`). The temporary directory must be outside Git worktrees.
- Verified end to end in a clean temporary home: hook install, SessionStart/Stop hooks, checkpoint save, and previous-checkpoint surfacing in a new session (2026-12-15).
- Verified on Linux with the real Codex client (codex-cli 0.177.3, 2026-12-15): the Stop hook created a checkpoint and the next session's SessionStart hook injected the previous checkpoint path into context. Codex hook trust approval is required; before approval, hooks silently did not run under non-interactive `codex exec`. Review and approve them via `/hooks` in an interactive session.
- Fresh hook installation into a real Windows profile and real Codex Stop-hook checkpoint creation were verified 2026-12-29. Installing from an elevated shell (admin SSH, Run as administrator) can leave the state folder ACL without your user account, which makes hooks fail; the installer now grants your user SID modify access, and hook failures leave one line in `AgentContinuity-hook-errors.log` beside the state folder. Scheduled-task installation on a clean Windows machine is not yet verified.

## License

MIT. See [LICENSE](LICENSE).
