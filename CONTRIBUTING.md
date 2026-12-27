# Contributing

- Run the tests before submitting: `python3 -m unittest test_recovery test_continuity test_usage`
  (platform-specific tests may be skipped depending on the OS and PowerShell availability).
- Keep the local-first guarantees: checkpoint saving must not require a model
  call or network, raw logs must never be auto-uploaded, and existing hook
  handlers must not be replaced.
- Do not commit checkpoint files, transcripts, or local state. `.gitignore`
  covers the usual names; check `git status` before committing.
