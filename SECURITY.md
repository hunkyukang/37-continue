# Security

Checkpoints and handoff files may contain absolute project paths and transcript
excerpts. They are stored only in the local state directory with owner-only
permissions where the OS supports it, and are never committed to this
repository. Review a checkpoint before attaching it to a bug report.

External summarization is off by default. Only a user-reviewed export file with
the three curated fields (`goal`, `current_state`, `next_steps`) is sent, and
approvals are pinned to the reviewed content by default.

To report a vulnerability, open a GitHub issue without attaching checkpoint
files or credentials.
