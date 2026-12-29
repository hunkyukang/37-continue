import io
import os
import shlex
import shutil
import json
from pathlib import Path
import subprocess
import tempfile
import sys
import time
import threading
import unittest
from unittest.mock import patch

import continuity as c
import install_hooks
import usage


class ContinuityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.project = self.base / "project 한글 space"
        self.project.mkdir()
        self.state = self.base / "state"
        self.transcript = self.base / "test.jsonl"
        self.transcript.write_text(json.dumps({"type": "session_meta", "payload": {
            "cwd": str(self.project), "id": "session-A"}}) + "\n", encoding="utf-8")

    def test_status_inventory_and_project(self):
        bucket = self.state / c.project_key(self.project)
        stamp = "20261201T121314-0123abcd"
        folder = bucket / stamp
        other = self.state / ("A" * 16) / stamp
        for path in (folder, other, self.state / "unrelated" / stamp,
                     bucket / "summary-abc", self.state / "config-backups" / stamp):
            path.mkdir(parents=True)
            (path / "SESSION.md").write_bytes(b"abc")
        (folder / "nested").mkdir()
        (folder / "nested/data").write_bytes(b"12")
        c.write(bucket / "latest.json", {"project": str(self.project.resolve()),
                                         "checkpoint": str(folder.resolve())})
        for name in ("bindings", "policies", "summary-results", "worker-starts"):
            c.write(self.state / name / "1.json", {})
        for name in ("locks/a.lock", "queue-corruption/a.bin", "pending/bad.json"):
            path = self.state / name
            path.parent.mkdir()
            path.write_bytes(b"{")
        c.write(self.state / "pending/done.json", {"result": "draft_created"})
        c.write(self.state / "pending/active.json", {"result": "export_reapproval_required"})
        before = {p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()}
        report = c.status(self.state, self.project)
        self.assertEqual(report["total_bytes"], sum(map(len, before.values())))
        self.assertEqual((report["checkpoints"], report["checkpoint_bytes"]), (2, 8))
        self.assertEqual((report["project_checkpoints"], report["project_checkpoint_bytes"]), (1, 5))
        self.assertEqual(report["latest"], str(folder.resolve()))
        self.assertEqual(report["pending"], 3)
        for key in ("pending_terminal", "bindings", "policies", "summary_results", "worker_starts",
                    "queue_corruption", "config_backups", "locks", "summary_artifacts"):
            self.assertEqual(report[key], 1, key)
        self.assertEqual(before, {p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()})
        (bucket / "latest.json").write_bytes(b"invalid")
        self.assertIsNone(c.status(self.state, self.project)["latest"])

    def test_status_inside_git_worktree_is_read_only(self):
        (self.base / ".git").mkdir()
        bucket = self.state / c.project_key(self.project)
        folder = bucket / "20261201T121314-0123abcd"
        folder.mkdir(parents=True)
        (folder / "SESSION.md").write_bytes(b"abc")
        c.write(bucket / "latest.json", {"project": str(self.project.resolve()),
                                         "checkpoint": str(folder.resolve())})
        before = set(self.base.rglob("*"))
        report = c.status(self.state, self.project)
        self.assertEqual((report["checkpoints"], report["checkpoint_bytes"]), (1, 3))
        self.assertEqual(report["latest"], str(folder.resolve()))
        self.assertEqual(set(self.base.rglob("*")), before)

    @unittest.skipUnless(os.name == "posix", "POSIX symbolic links")
    def test_status_counts_links_without_following(self):
        folder = self.state / c.project_key(self.project) / "20261201T121314-0123abcd"
        folder.mkdir(parents=True)
        links = [folder / "loop", self.state / "pending", folder.parent / "20261201T121314-12345678"]
        for path in links:
            path.symlink_to(self.base, target_is_directory=True)
        report = c.status(self.state, self.project)
        self.assertEqual(report["total_bytes"], sum(p.lstat().st_size for p in links))
        self.assertEqual(report["checkpoint_bytes"], links[0].lstat().st_size)
        self.assertEqual(report["checkpoints"], 1)
        self.assertEqual(report["pending"], 0)
        self.assertEqual(c.status(links[1])["total_bytes"], links[1].lstat().st_size)

    def test_status_missing_state_cli(self):
        args = ["continuity.py", "status", "--project", str(self.project), "--state", str(self.state)]
        with patch.object(sys, "argv", args), patch("sys.stdout", new_callable=io.StringIO) as output:
            c.main()
        self.assertIn("total bytes: 0", output.getvalue())
        self.assertIn("project checkpoints: 0", output.getvalue())
        self.assertIn("latest: none", output.getvalue())
        self.assertFalse(self.state.exists())

    def test_status_retention(self):
        with patch.dict(os.environ):
            name = "CONTINUE_KEEP_CHECKPOINTS"
            os.environ.pop(name, None)
            self.assertEqual(c.status(self.state)["keep_checkpoints"], 20)
            for value in ("0", "-2", "invalid", "7"):
                os.environ[name] = value
                self.assertEqual(c.status(self.state)["keep_checkpoints"],
                                 7 if value == "7" else "disabled")

    def test_config_backup_cap(self):
        directory = self.state / "config-backups"
        directory.mkdir(parents=True)
        names = [f"20261201T121314-{i:08x}" for i in range(24)]
        for name in reversed(names):
            (directory / name).mkdir()
            (directory / name / "config").write_bytes(b"data")
        unrelated = directory / "manual" / names[0]
        unrelated.mkdir(parents=True)
        matching_file = directory / "20271201T121314-aaaaaaaa"
        matching_file.touch()
        if os.name == "posix":
            link = directory / "20281201T121314-aaaaaaaa"
            link.symlink_to(unrelated, target_is_directory=True)
        install_hooks.trim_config_backups(directory)
        self.assertEqual([n for n in names if (directory / n).exists()], names[-20:])
        self.assertTrue(unrelated.is_dir())
        self.assertTrue(matching_file.is_file())
        if os.name == "posix":
            self.assertTrue(link.is_symlink())

    def test_backup_cleanup_only_after_successful_install(self):
        with patch("recovery.state_path", return_value=self.state), \
                patch.object(install_hooks, "install") as install, \
                patch.object(install_hooks, "trim_config_backups") as trim, patch("sys.stdout"):
            install.side_effect = [True, ValueError]
            with self.assertRaises(ValueError):
                install_hooks.main()
            trim.assert_not_called()
            install.side_effect = None
            install.return_value = False
            install_hooks.main()
            trim.assert_called_once_with(self.state / "config-backups")

    def bind(self, provider="openai"):
        return c.register(self.project, self.transcript, "session-A", provider, self.state)

    def export(self):
        path = self.base / "approved.json"
        path.write_text(json.dumps({"goal": "synthetic goal", "current_state": "tested",
                                    "next_steps": "next synthetic step"}), encoding="utf-8")
        return path

    @unittest.skipUnless(sys.platform != "win32", "POSIX shell")
    def test_hook_paths_are_literal_and_unrelated_commands_are_preserved(self):
        path = self.base / "hooks.json"
        fake = {"type": "command", "command": "echo continuity.py hook --provider openai"}
        c.write(path, {"hooks": {"Stop": [{"hooks": [fake]}]}})
        directory = self.base / "O'Brien $(touch INJECTED); & `touch INJECTED`"
        directory.mkdir()
        (directory / "continuity.py").write_text("import sys; print(sys.argv[1:])")
        with patch.object(install_hooks, "__file__", str(directory / "install_hooks.py")):
            install_hooks.install(path, ("Stop",), "openai", self.base / "backup")
        groups = c.read(path)["hooks"]["Stop"]
        self.assertEqual(groups[0]["hooks"], [fake])
        command = groups[1]["hooks"][0]["command"]
        result = subprocess.run(["sh", "-c", command], cwd=self.base, capture_output=True, text=True)
        self.assertFalse((self.base / "INJECTED").exists())
        self.assertEqual(result.stdout.strip(), "['hook', '--provider', 'openai']")

    @unittest.skipUnless(c.os.name == "posix", "POSIX permissions")
    def test_atomic_write_restricts_existing_file_and_temporary(self):
        path = self.export()
        path.chmod(0o644)
        replace = c.os.replace
        def publish(temp, target):
            self.assertEqual(Path(temp).stat().st_mode & 0o777, 0o600)
            replace(temp, target)
        with patch("recovery.os.replace", side_effect=publish):
            c.recovery.atomic_write(path, "private")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_cli_requires_reapproval_after_export_change(self):
        export = self.export()
        with patch.object(sys, "argv", ["continuity.py", "approve-export", "--project", str(self.project),
                                        "--export", str(export), "--state", str(self.state), "--provider", "zai"]):
            c.main()
        c.save(self.bind(), self.state)
        job = next((self.state / "pending").glob("*.json"))
        c.write(export, dict(c.read(export), goal="changed"))
        with patch("recovery.summarize") as helper:
            self.assertEqual(c.process_summary(job, self.state), "export_reapproval_required")
            helper.assert_not_called()

    def test_export_size_limit_precedes_json_parsing(self):
        path = self.export()
        raw = path.read_bytes().ljust(1024 * 1024)
        path.write_bytes(raw)
        self.assertIn("synthetic goal", c.clean_export(path))
        path.write_bytes(raw + b" ")
        with patch.object(c.json, "loads") as parse:
            with self.assertRaisesRegex(ValueError, "1 MiB"):
                c.export_snapshot(path)
            parse.assert_not_called()

    def test_invalid_provider_cannot_replace_policy(self):
        path = self.export()
        c.approve_export(self.project, path, "unknown", self.state)
        policy = next((self.state / "policies").glob("*.json"))
        original = policy.read_bytes()
        with self.assertRaisesRegex(ValueError, "provider"):
            c.approve_export(self.project, path, "other", self.state)
        self.assertEqual(policy.read_bytes(), original)

    def test_python_approval_pins_content_by_default(self):
        export = self.export()
        c.approve_export(self.project, export, "zai", self.state)
        c.save(self.bind(), self.state)
        job = next((self.state / "pending").glob("*.json"))
        c.write(export, dict(c.read(export), goal="unreviewed"))
        with patch("recovery.summarize") as helper:
            self.assertEqual(c.process_summary(job, self.state), "export_reapproval_required")
            helper.assert_not_called()

    def test_editable_export_warns_and_audits_only_curated_edits(self):
        export = self.export()
        c.approve_export(self.project, export, "zai", self.state, allow_future_edits=True)
        c.save(self.bind(), self.state)
        job = next((self.state / "pending").glob("*.json"))
        data = dict(c.read(export), goal="updated")
        with patch("recovery.summarize", return_value="failed") as helper:
            c.write(export, dict(data, raw="private"))
            with self.assertRaises(ValueError):
                c.process_summary(job, self.state)
            helper.assert_not_called()
            c.write(export, data)
            with patch("sys.stderr", new_callable=io.StringIO) as output:
                c.process_summary(job, self.state)
            self.assertIn("changed curated export", output.getvalue())
            self.assertTrue(c.read(next((self.state / "summary-results").glob("*.json")))["export_changed"])
            helper.assert_called_once()

    def test_export_snapshot_survives_audit_file_replacement(self):
        export = self.export()
        c.approve_export(self.project, export, "zai", self.state)
        c.save(self.bind(), self.state)
        job = next((self.state / "pending").glob("*.json"))
        summarize = c.recovery.summarize
        def swap(folder, helper, snapshot):
            Path(snapshot).write_text("UNREVIEWED")
            return summarize(folder, helper, snapshot)
        with patch("recovery.summarize", side_effect=swap), patch("recovery.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 1, "", "")
            c.process_summary(job, self.state)
            self.assertNotIn("UNREVIEWED", run.call_args.kwargs["input"])
            self.assertIn("synthetic goal", run.call_args.kwargs["input"])

    def link(self, path, target):
        try:
            path.symlink_to(target, target_is_directory=target.is_dir())
        except OSError as exc:
            self.skipTest(str(exc))

    def test_editable_export_rejects_symlink_and_replaced_parent(self):
        directory = self.base / "exports"
        directory.mkdir()
        export = directory / "approved.json"
        other = self.export()
        c.write(export, c.read(other))
        c.approve_export(self.project, export, "zai", self.state, allow_future_edits=True)
        c.save(self.bind(), self.state)
        job = next((self.state / "pending").glob("*.json"))
        export.unlink()
        self.link(export, other)
        with patch("recovery.summarize") as helper:
            with self.assertRaises(ValueError):
                c.process_summary(job, self.state)
            with self.assertRaises(ValueError):
                c.approve_export(self.project, export, "zai", self.state, allow_future_edits=True)
            directory.rename(self.base / "old")
            c.write(export, c.read(other))
            with self.assertRaises(ValueError):
                c.process_summary(job, self.state)
            helper.assert_not_called()

    def test_checkpoint_bucket_cannot_redirect_writes(self):
        self.state.mkdir()
        self.link(self.state / c.project_key(self.project), self.project)
        with self.assertRaises(ValueError):
            c.recovery.checkpoint(self.project, state=self.state)
        self.assertEqual(list(self.project.iterdir()), [])

    def test_linked_project_note_skipped_and_linked_checkpoint_note_rejected(self):
        self.link(self.project / "SESSION.md", self.transcript)
        binding = self.bind()
        folder = c.save(binding, self.state)
        self.assertFalse((folder / "SESSION.previous.md").exists())
        self.assertTrue(c.read(folder / "metadata.json")["warnings"])
        note = folder / "SESSION.md"
        note.unlink()
        self.link(note, self.transcript)
        with self.assertRaises(ValueError):
            c.latest(self.project, self.state)
        with self.assertRaises(ValueError):
            c.save(binding, self.state)
        with self.assertRaises(ValueError):
            c.process_summary(next((self.state / "pending").glob("*.json")), self.state)

    def test_linked_state_directories_cannot_redirect_registration(self):
        self.state.mkdir()
        outside = self.base / "outside"
        outside.mkdir()
        for name in ("locks", "bindings"):
            with self.subTest(name=name):
                directory = self.state / name
                self.link(directory, outside)
                with self.assertRaises(ValueError):
                    self.bind()
                self.assertEqual(list(outside.iterdir()), [])
                directory.unlink()

    def test_binding_links_and_foreign_job_paths_are_rejected(self):
        binding = self.bind()
        c.save(binding, self.state)
        job = next((self.state / "pending").glob("*.json"))
        outside = binding.rename(self.base / "foreign.json")
        self.link(binding, outside)
        with self.assertRaises(ValueError):
            self.bind()
        with self.assertRaises(ValueError):
            c.save(binding, self.state)
        with self.assertRaises(ValueError):
            c.process_summary(job, self.state)
        c.write(job, dict(c.read(job), binding=str(outside)))
        with self.assertRaises(ValueError):
            c.process_summary(job, self.state)
        self.assertTrue(binding.is_symlink())

    def test_binding_directory_is_rechecked_after_checkpoint(self):
        binding = self.bind()
        outside = self.base / "outside"
        outside.mkdir()

        def redirect(*args):
            binding.parent.rename(self.base / "original")
            self.link(binding.parent, outside)

        with patch("continuity.publish_pointer", side_effect=redirect):
            with self.assertRaises(ValueError):
                c.save(binding, self.state)
        self.assertEqual(list(outside.iterdir()), [])

    def test_lock_link_cannot_initialize_an_external_file(self):
        outside = self.base / "empty"
        outside.touch()
        path = self.state / "locks" / "worker.lock"
        path.parent.mkdir(parents=True)
        self.link(path, outside)
        with self.assertRaises(ValueError):
            with c.lock(path):
                self.fail("Linked lock acquired")
        self.assertEqual(outside.read_bytes(), b"")

    def test_binding_rejects_wrong_session_and_project(self):
        with self.assertRaises(ValueError):
            c.register(self.project, self.transcript, "session-B", "openai", self.state)
        with self.assertRaises(ValueError):
            c.register(self.base, self.transcript, "session-A", "openai", self.state)
        self.assertFalse(self.state.exists())

    def test_hook_install_rejects_invalid_config_before_merge(self):
        path = self.base / "hooks.json"
        backup = self.base / "backup"
        cases = ["{", "[]", '{"hooks": null}']
        for groups in ({}, [None], [{"hooks": {}}], [{"hooks": [1]}]):
            cases.append(json.dumps({"hooks": {"Other": groups}}))
        for case in cases:
            with self.subTest(case=case):
                original = case.encode("utf-8-sig") + b"\r\n"
                path.write_bytes(original)
                with self.assertRaises(ValueError) as error:
                    install_hooks.install(path, ("Stop",), "openai", backup)
                self.assertIn(str(path), str(error.exception))
                self.assertEqual(path.read_bytes(), original)
                self.assertFalse(backup.exists())

    def test_hook_install_preserves_existing_settings_and_is_idempotent(self):
        path = self.base / "claude" / "settings.json"
        previous = {"model": "keep-current", "hooks": {"Stop": [
            {"hooks": [{"type": "command", "command": "existing-hook"}]}]}}
        c.write(path, previous)
        backups = self.base / "backups"
        self.assertTrue(install_hooks.install(path, ("SessionStart", "Stop"), "unknown", backups))
        after = c.read(path)
        self.assertEqual(after["model"], "keep-current")
        self.assertEqual(after["hooks"]["Stop"][0], previous["hooks"]["Stop"][0])
        self.assertFalse(install_hooks.install(path, ("SessionStart", "Stop"), "unknown", backups))
        self.assertEqual(c.read(backups / "claude-settings.json"), previous)

    def test_antigravity_install_merges_direct_handlers_once(self):
        path = self.base / ".gemini/config/hooks.json"
        existing = {"command": "keep"}
        previous = {"other": {"Stop": [existing]},
                    "37-continue": {"Stop": [existing], "PreInvocation": [existing]}}
        original = json.dumps(previous).encode("utf-8-sig") + b"\r\n"
        path.parent.mkdir(parents=True)
        path.write_bytes(original)
        with patch.object(Path, "home", return_value=self.base), patch("sys.stdout"), \
                patch("recovery.state_path", return_value=self.state):
            install_hooks.main()
            installed = path.read_bytes()
            install_hooks.main()
        self.assertEqual(path.read_bytes(), installed)
        backups = list(self.state.glob("config-backups/*/config-hooks.json"))
        self.assertEqual([p.read_bytes() for p in backups], [original])
        data = c.read(path)
        self.assertEqual(data["other"], previous["other"])
        group = data["37-continue"]
        self.assertEqual(set(group), {"SessionStart", "Stop", "PreInvocation"})
        self.assertEqual(group["PreInvocation"], [existing])
        self.assertEqual(group["Stop"], [existing, *group["SessionStart"]])
        handler, = group["SessionStart"]
        self.assertEqual(handler["type"], "command")
        expected = [os.path.abspath(sys.executable), str(Path(c.__file__).resolve()),
                    "hook", "--provider", "antigravity"]
        self.assertEqual(handler["command"], install_hooks.shell_command(expected))

    def test_antigravity_statusline_install(self):
        path = self.base / ".gemini/antigravity-cli/settings.json"
        c.write(path, {"theme": "dark"})
        original = path.read_bytes()
        with patch.object(Path, "home", return_value=self.base), patch("sys.stdout"), \
                patch("recovery.state_path", return_value=self.state):
            install_hooks.main()
            install_hooks.main()
        backups = list(self.state.glob("config-backups/*/antigravity-cli-settings.json"))
        self.assertEqual([p.read_bytes() for p in backups], [original])
        args = [os.path.abspath(sys.executable), str(Path(c.__file__).resolve().with_name("statusline.py")),
                "--provider", "antigravity"]
        status = dict(type="command", command=install_hooks.shell_command(args), stack_with_default=True)
        self.assertEqual(c.read(path), {"theme": "dark", "statusLine": status})
        foreign = {"statusLine": {"type": "command", "command": "custom"}}
        c.write(path, foreign)
        warnings = []
        self.assertFalse(install_hooks.install(path, (), "antigravity", self.state, warnings))
        self.assertEqual(c.read(path), foreign)
        self.assertIn(json.dumps(status), warnings[0])
        for raw in (b"{", b"[]"):
            path.write_bytes(raw)
            with self.assertRaises(ValueError):
                install_hooks.install(path, (), "antigravity", self.state)
            self.assertEqual(path.read_bytes(), raw)
        with patch.object(Path, "is_symlink", return_value=True), self.assertRaisesRegex(ValueError, "link"):
            install_hooks.install(path, (), "antigravity", self.state)

    def test_antigravity_install_refuses_invalid_config_and_links(self):
        path = self.base / "hooks.json"
        for raw in (b"{", b"[]", b'{"37-continue":{"Stop":{}}}'):
            path.write_bytes(raw)
            with self.assertRaises(ValueError):
                install_hooks.install(path, ("Stop",), "antigravity", self.state)
            self.assertEqual(path.read_bytes(), raw)
        with patch.object(Path, "is_symlink", return_value=True), self.assertRaisesRegex(ValueError, "link"):
            install_hooks.install(path, ("Stop",), "antigravity", self.state)
        self.assertFalse(self.state.exists())

    def antigravity_log(self, root=".gemini/antigravity-cli"):
        log = self.base / root / "brain/session-A/.system_generated/logs/transcript.jsonl"
        log.parent.mkdir(parents=True)
        log.write_bytes(b'{"text":"first"}\n')
        return log

    def antigravity_stop(self, log):
        return dict(hookEventName="Stop", transcriptPath=str(log), conversationId="session-A",
                    workspacePaths=[str(self.project), str(self.base)], modelName="gemini")

    def test_cli_missing_required_arguments_is_a_clear_error(self):
        for argv, expected in (
                (["save", "--project", str(self.project)], "save requires --project PATH and --transcript PATH"),
                (["register"], "register requires --project PATH and --transcript PATH"),
                (["approve-export", "--project", str(self.project)],
                 "approve-export requires --project PATH and --export PATH"),
                (["summarize"], "summarize requires --project PATH")):
            with self.subTest(argv=argv):
                result = subprocess.run([sys.executable, c.__file__, *argv,
                                         "--state", str(self.state)],
                                        capture_output=True, encoding="utf-8")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(expected, result.stderr)
                self.assertNotIn("TypeError", result.stderr)

    def test_antigravity_stop_cli_saves_workspace_and_allows_stopping(self):
        log = self.antigravity_log()
        result = subprocess.run([sys.executable, c.__file__, "hook", "--provider", "antigravity",
                                 "--state", str(self.state)], input=json.dumps(self.antigravity_stop(log)),
                                capture_output=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"decision": "stop"})
        folder = c.latest(self.project, self.state)
        self.assertEqual((folder / "transcript-tail.jsonl").read_bytes(), log.read_bytes())
        binding = c.read(next((self.state / "bindings").glob("*.json")))
        self.assertEqual(binding["provider"], "antigravity")
        self.assertEqual(binding["session"], "session-A")
        self.assertEqual(binding["checkpoint"], str(folder))
        self.assertFalse((self.state / "usage").exists())
        log.write_bytes(b'{"text":"updated"}\n')
        c.cycle(self.state)
        self.assertNotEqual(folder, c.latest(self.project, self.state))

    def run_antigravity_stop(self, payload):
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            c.hook(payload, "antigravity", self.state)
        return json.loads(output.getvalue())

    def test_antigravity_quota_continuation(self):
        payload = self.antigravity_stop(self.antigravity_log())
        record = usage.parse_antigravity_statusline(dict(session_id="session-A", cwd=str(self.project),
                                                        quota={"day": dict(remaining_fraction=0.1)}))
        usage.record_usage(self.state, record)
        with patch.dict(os.environ, CONTINUE_QUOTA_THRESHOLD_PERCENT="91"):
            self.assertEqual(self.run_antigravity_stop(payload), {"decision": "stop"})
        active = dict(payload, continuationActive=True)
        self.assertEqual(self.run_antigravity_stop(active), {"decision": "stop"})
        result = self.run_antigravity_stop(payload)
        self.assertEqual(result["decision"], "continue")
        self.assertIn("SESSION.md", result["reason"])
        self.assertEqual(c.status(self.state)["handoff_reason"], "quota")
        self.assertEqual(self.run_antigravity_stop(active), {"decision": "stop"})

    def test_antigravity_context_requires_fresh_matching_usage(self):
        payload = self.antigravity_stop(self.antigravity_log())
        record = usage.parse_antigravity_statusline(dict(conversation_id="session-A", cwd=str(self.project),
                                                        context_window=dict(used_percentage=80)))
        usage.record_usage(self.state, dict(record, project=str(self.base)))
        self.assertEqual(self.run_antigravity_stop(payload), {"decision": "stop"})
        path = usage.record_usage(self.state, record)
        c.write(path, dict(record, updated_at=time.time() - 1801))
        self.assertEqual(self.run_antigravity_stop(payload), {"decision": "stop"})
        path.write_bytes(b"{")
        self.assertEqual(self.run_antigravity_stop(payload), {"decision": "stop"})
        self.assertTrue(c.latest(self.project, self.state))
        usage.record_usage(self.state, record)
        self.assertEqual(self.run_antigravity_stop(payload)["decision"], "continue")

    def test_antigravity_start_injects_previous_notes_using_cwd(self):
        payload = dict(hookEventName="SessionStart", cwd=str(self.project), workspacePaths=[str(self.base)],
                       conversationId="new", transcriptPath=str(self.base / "not-created"))
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            c.hook(payload, "antigravity", self.state)
        self.assertEqual(json.loads(output.getvalue()), {"injectSteps": []})
        folder = c.save(self.bind(), self.state)
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            c.hook(payload, "antigravity", self.state)
        step, = json.loads(output.getvalue())["injectSteps"]
        self.assertIn(str(folder / "SESSION.md"), step["systemMessage"]["systemMessage"])
        self.assertEqual(folder, c.latest(self.project, self.state))

    def test_antigravity_expands_home_in_transcript_path(self):
        log = self.antigravity_log()
        payload = self.antigravity_stop(Path("~") / log.relative_to(self.base))
        with patch.dict(os.environ, HOME=str(self.base), USERPROFILE=str(self.base)), patch("sys.stdout"):
            c.hook(payload, "antigravity", self.state)
        binding = c.read(next((self.state / "bindings").glob("*.json")))
        self.assertEqual(binding["transcript"], str(log))

    def test_antigravity_rejects_metadata_free_brain_log_outside_cli_root(self):
        log = self.antigravity_log("other/antigravity-cli")
        with self.assertRaises(ValueError):
            c.hook(self.antigravity_stop(log), "antigravity", self.state)
        self.assertFalse(self.state.exists())

    def test_antigravity_rejects_malformed_stop_and_unverified_paths(self):
        log = self.antigravity_log()
        foreign = self.base / "transcript.jsonl"
        foreign.write_bytes(log.read_bytes())
        payload = self.antigravity_stop(log)
        for change in (dict(workspacePaths=[]), dict(workspacePaths="bad"), dict(cwd=7), dict(modelName=[]),
                       dict(continuationActive=1), dict(continuationActive=None),
                       dict(conversationId=""), dict(conversationId="other"), dict(conversationId=[]),
                       dict(transcriptPath=None), dict(transcriptPath=""), dict(transcriptPath=str(foreign)),
                       dict(hookEventName="PreCompact"), dict(hookEventName="StopFailure")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                c.hook(dict(payload, **change), "antigravity", self.state)
        with self.assertRaises(ValueError):
            c.register(self.project, log, "session-A", "openai", self.state)
        self.assertFalse(self.state.exists())

    def test_antigravity_metadata_fallback_does_not_enable_export_or_usage(self):
        self.transcript.write_text(json.dumps(dict(cwd=str(self.project), sessionId="session-A",
                                                   model_provider="openai")), encoding="utf-8")
        with patch("sys.stdout"), patch("continuity._hook_usage") as usage:
            c.hook(self.antigravity_stop(self.transcript), "antigravity", self.state)
        usage.assert_not_called()
        self.assertTrue((c.latest(self.project, self.state) / "transcript-tail.jsonl").exists())
        with self.assertRaises(ValueError):
            c.approve_export(self.project, self.export(), "antigravity", self.state)
        c.approve_export(self.project, self.export(), "zai", self.state)
        job = next((self.state / "pending").glob("*.json"))
        self.assertEqual(c.process_summary(job, self.state), "provider_not_independent_or_unknown")

    def test_antigravity_mixed_metadata_discards_tail(self):
        log = self.antigravity_log()
        for record in (dict(cwd=str(self.base), sessionId="session-A"), dict(conversationId="other"),
                       dict(type="session_meta", payload=dict(id="other")),
                       dict(type="session_meta", payload=dict(cwd=str(self.project), id="other"))):
            with self.subTest(record=record), patch("sys.stdout"):
                log.write_text('{}\n' + json.dumps(record) + '\n', encoding="utf-8")
                c.hook(self.antigravity_stop(log), "antigravity", self.state)
                folder = c.latest(self.project, self.state)
                self.assertFalse((folder / "transcript-tail.jsonl").exists())
                self.assertFalse(c.read(folder / "metadata.json")["transcript_complete"])

    @unittest.skipUnless(c.os.name == "posix", "POSIX permissions")
    def test_hook_backup_is_private_and_byte_exact(self):
        path = self.base / "claude" / "settings.json"
        path.parent.mkdir()
        original = b'\xef\xbb\xbf{\r\n  "model": "keep"\r\n}\r\n'
        path.write_bytes(original)
        path.chmod(0o644)
        backups = self.base / "backups"
        install_hooks.install(path, ("Stop",), "unknown", backups)
        backup = backups / "claude-settings.json"
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual(backup.read_bytes(), original)

    def test_statusline_only_install_backs_up_settings_once(self):
        path = self.base / ".claude/settings.json"
        backup = self.base / "backup"
        c.write(path, {"hooks": {}, "model": "keep"})
        original = path.read_bytes()
        with patch.object(install_hooks, "__file__", str(self.project / "install_hooks.py")):
            self.assertTrue(install_hooks.install(path, (), "unknown", backup))
            self.assertFalse(install_hooks.install(path, (), "unknown", backup))
        self.assertEqual((backup / ".claude-settings.json").read_bytes(), original)
        args = [os.path.abspath(sys.executable), str(self.project / "statusline.py")]
        expected = ('"{}" "{}"'.format(*args) if os.name == "nt" else shlex.join(args))
        self.assertEqual(c.read(path)["statusLine"], {"type": "command", "command": expected})

    def test_moved_statusline_preserved_even_with_matching_hook(self):
        path = self.base / ".claude/settings.json"
        with patch.object(install_hooks, "__file__", str(self.project / "install_hooks.py")):
            install_hooks.install(path, ("Stop",), "unknown", self.base / "old")
        data = c.read(path)
        data["statusLine"]["padding"] = 2
        c.write(path, data)
        warnings = []
        install_hooks.install(path, ("Stop",), "unknown", self.base / "new", warnings)
        self.assertEqual(c.read(path)["statusLine"], data["statusLine"])
        self.assertIn("enable it manually", warnings[0])

    def test_exact_statusline_variants_preserve_padding(self):
        path = self.base / ".claude/settings.json"
        args = [os.path.abspath(sys.executable), str(Path(c.__file__).resolve().with_name("statusline.py"))]
        expected = install_hooks.shell_command(args)
        for command in (expected, subprocess.list2cmdline(args)):
            c.write(path, {"statusLine": dict(type="command", command=command, padding=2)})
            warnings = []
            install_hooks.install(path, (), "unknown", self.base / "backup", warnings)
            self.assertEqual(warnings, [])
            self.assertEqual(c.read(path)["statusLine"], dict(type="command", command=expected, padding=2))

    def test_foreign_statusline_preserved_and_manual_command_printed_even_on_rerun(self):
        path = self.base / ".claude/settings.json"
        foreign = {"type": "command", "command": install_hooks.shell_command(
            [os.path.abspath(sys.executable), str(self.project / "statusline.py")])}
        c.write(path, {"statusLine": foreign})
        with patch.object(Path, "home", return_value=self.base), patch("sys.stdout"), \
                patch("recovery.state_path", return_value=self.state), \
                patch("sys.stderr", new_callable=io.StringIO) as err:
            install_hooks.main()
            install_hooks.main()
        self.assertEqual(c.read(path)["statusLine"], foreign)
        self.assertNotIn("statusLine", c.read(self.base / ".codex/hooks.json"))
        expected = install_hooks.shell_command(
            [os.path.abspath(sys.executable), str(Path(c.__file__).resolve().with_name("statusline.py"))])
        self.assertEqual(err.getvalue().count("Claude Code usage detection"), 2)
        self.assertEqual(err.getvalue().count(json.dumps({"type": "command", "command": expected})), 2)
        portable = {"type": "command", "command": '"python.exe" "statusline.py"'}
        c.write(path, {"statusLine": portable})
        warnings = []
        install_hooks.install(path, (), "unknown", self.base / "backup", warnings)
        self.assertEqual(c.read(path)["statusLine"], portable)
        self.assertIn("enable it manually", warnings[0])

    def test_explicit_summary_queues_only_project_without_guessing_transcript(self):
        with patch.object(sys, "argv", ["continuity.py", "summarize", "--project", str(self.project),
                                       "--state", str(self.state), "--provider", "openai"]), \
                patch("recovery.discover", side_effect=AssertionError("No guessed session")):
            c.main()
        job = c.read(next((self.state / "pending").glob("manual-*.json")))
        self.assertEqual(job["project"], str(self.project))
        self.assertNotIn("binding", job)
        self.assertTrue((self.project / ".continue/latest.json").exists())

    def test_codex_install_repairs_windows_command_without_duplicate_hooks(self):
        path = self.base / "codex" / "hooks.json"
        existing = {"type": "command", "command": '"python.exe" "continuity.py" hook --provider openai',
                    "timeout": 60}
        c.write(path, {"hooks": {"Stop": [{"hooks": [existing]}]}, "statusLine": "keep"})
        backups = self.base / "backups"
        self.assertTrue(install_hooks.install(path, ("Stop",), "openai", backups))
        self.assertEqual(c.read(path)["statusLine"], "keep")
        after = c.read(path)["hooks"]["Stop"][0]["hooks"]
        self.assertEqual(len(after), 1)
        self.assertNotEqual(after[0]["command"], existing["command"])
        self.assertIn(str(Path(c.__file__).resolve()), after[0]["command"])
        self.assertTrue(after[0]["commandWindows"].startswith("& '"))
        self.assertFalse(install_hooks.install(path, ("Stop",), "openai", backups))

    @unittest.skipUnless(shutil.which("pwsh"), "pwsh not available")
    def test_windows_command_preserves_spaces_unicode_and_apostrophes(self):
        expected = "한글 O'Brien space"
        command = install_hooks.powershell_command([
            sys.executable, "-c", "import json,sys; print(json.dumps(sys.argv[1:]))", expected])
        result = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", command],
                                capture_output=True, timeout=15, **c.recovery.hidden_process())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [expected])

    def test_existing_project_notes_and_foreign_pointer_are_preserved(self):
        original = self.project / "SESSION.md"
        original.write_text("USER_NOTES", encoding="utf-8")
        c.write(self.project / ".continue/latest.json", {"other_app": "preserve"})
        folder = c.save(self.bind(), self.state)
        self.assertEqual(original.read_text(), "USER_NOTES")
        self.assertEqual(c.read(self.project / ".continue/latest.json"), {"other_app": "preserve"})
        self.assertTrue(c.read(folder / "metadata.json")["warnings"])

    def test_repeat_save_deduplicates_and_new_changes_rearm(self):
        binding = self.bind()
        one = c.save(binding, self.state)
        self.assertIsNone(c.save(binding, self.state))
        with self.transcript.open("a", encoding="utf-8") as stream:
            stream.write('{"type":"event_msg","payload":{"type":"synthetic"}}\n')
        two = c.save(binding, self.state)
        self.assertNotEqual(one, two)
        self.assertEqual(c.latest(self.project, self.state), two)

    def test_reregister_does_not_lose_signature(self):
        binding = self.bind()
        c.save(binding, self.state)
        self.bind()
        self.assertIsNone(c.save(binding, self.state))

    def test_restart_preserves_checkpoint_and_pointer(self):
        binding = self.bind()
        folder = c.save(binding, self.state)
        c.cycle(self.state)
        self.assertEqual(c.latest(self.project, self.state), folder)
        pointer = c.read(self.project / ".continue/latest.json")
        self.assertEqual(pointer["checkpoint"], str(folder))
        self.assertFalse((self.project / "SESSION.md").exists())

    def test_pointer_is_ignored_by_git(self):
        subprocess.run(["git", "init", str(self.project)], capture_output=True, check=True)
        c.save(self.bind(), self.state)
        result = subprocess.run(["git", "-C", str(self.project), "status", "--porcelain"],
                                capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout, "")

    def test_no_policy_means_no_network_helper(self):
        binding = self.bind()
        c.save(binding, self.state)
        job = next((self.state / "pending").glob("*.json"))
        with patch("recovery.summarize", side_effect=AssertionError("not approved")):
            self.assertEqual(c.process_summary(job, self.state), "not_approved")

    def test_same_provider_or_unknown_never_calls_helper(self):
        c.approve_export(self.project, self.export(), "zai", self.state)
        for provider in ("zai", "unknown"):
            c.save(self.bind(provider), self.state, force=True)
            job = next((self.state / "pending").glob("*.json"))
            with patch("recovery.summarize", side_effect=AssertionError("not independent")):
                self.assertEqual(c.process_summary(job, self.state), "provider_not_independent_or_unknown")

    def test_approved_export_excludes_raw_log_and_previous_session(self):
        (self.project / "SESSION.md").write_text("PRIVATE_SESSION", encoding="utf-8")
        with self.transcript.open("a") as stream:
            stream.write('{"secret":"PRIVATE_RAW_LOG"}\n')
        c.approve_export(self.project, self.export(), "zai", self.state)
        folder = c.save(self.bind(), self.state)
        job = next((self.state / "pending").glob("*.json"))
        captured = []
        def fake(folder, helper, export):
            captured.append(Path(export).read_text(encoding="utf-8"))
            return "failed_or_timeout"
        with patch("recovery.summarize", side_effect=fake):
            self.assertEqual(c.process_summary(job, self.state), "failed_or_timeout")
            self.assertEqual(c.process_summary(job, self.state), "already_attempted")
        self.assertEqual(len(captured), 1)
        self.assertIn("synthetic goal", captured[0])
        self.assertNotIn("PRIVATE", captured[0])
        self.assertTrue((folder / "SESSION.md").exists())

    def test_export_rejects_extra_fields(self):
        path = self.export()
        data = c.read(path)
        data["transcript"] = "secret"
        c.write(path, data)
        with self.assertRaises(ValueError):
            c.approve_export(self.project, path, "zai", self.state)

    def test_cycle_reports_files_but_ignores_missing_directories(self):
        status = self.state / "worker-status.json"
        c.cycle(self.state)
        self.assertEqual(c.read(status)["errors"], [])
        for name, kind in (("bindings", "binding"), ("pending", "job")):
            with self.subTest(name=name):
                path = self.state / name
                path.write_bytes(b"file")
                c.cycle(self.state)
                self.assertEqual(c.read(status)["errors"][0][kind], name)
                self.assertEqual(path.read_bytes(), b"file")
                path.unlink()

    def test_cycle_skips_linked_pending_and_keeps_local_checkpoint(self):
        binding = self.bind()
        outside = self.base / "outside"
        job = outside / "foreign.json"
        c.write(job, {"checkpoint": "foreign"})
        self.link(self.state / "pending", outside)
        with patch.object(c, "process_summary") as process:
            c.cycle(self.state)
            process.assert_not_called()
        self.assertEqual(list(outside.iterdir()), [job])
        self.assertTrue(c.read(binding)["checkpoint"])
        errors = c.read(self.state / "worker-status.json")["errors"]
        self.assertTrue(any(e.get("job") == "pending" for e in errors))

    def test_hook_rejects_malformed_payloads(self):
        for payload, field in (([], "payload"), ({}, "cwd"), ({"cwd": 1}, "cwd"),
                               ({"cwd": ""}, "cwd"),
                               ({"cwd": ".", "transcript_path": None}, "transcript_path"),
                               ({"cwd": ".", "session_id": []}, "session_id"),
                               ({"cwd": ".", "transcript_path": "log"}, "session_id")):
            with self.subTest(payload=payload), self.assertRaisesRegex(ValueError, field):
                c.hook(payload, "openai", self.state)

    def test_one_broken_binding_does_not_block_others(self):
        binding = self.bind()
        c.write(self.state / "bindings" / "broken.json", {"project": "missing"})
        c.cycle(self.state)
        self.assertTrue(c.read(binding)["checkpoint"])
        self.assertTrue(c.read(self.state / "worker-status.json")["errors"])

    def test_sessionstart_supplies_previous_checkpoint_without_resume(self):
        folder = c.save(self.bind(), self.state)
        payload = {"hook_event_name": "SessionStart", "cwd": str(self.project),
                   "session_id": "session-A", "transcript_path": str(self.transcript)}
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            c.hook(payload, "openai", self.state)
        self.assertIn(str(folder / "SESSION.md"), output.getvalue())

    def test_stopfailure_forces_immediate_save_even_unchanged(self):
        first = c.save(self.bind(), self.state)
        c.hook({"hook_event_name": "StopFailure", "cwd": str(self.project),
                "session_id": "session-A", "transcript_path": str(self.transcript)},
               "openai", self.state)
        self.assertNotEqual(first, c.latest(self.project, self.state))

    def test_two_sessions_keep_separate_bindings_and_only_current_pointer(self):
        one = self.bind()
        other = self.base / "other.jsonl"
        other.write_text(json.dumps({"cwd": str(self.project), "sessionId": "session-B"}) + "\n")
        two = c.register(self.project, other, "session-B", "unknown", self.state)
        c.save(one, self.state)
        c.save(two, self.state)
        self.assertNotEqual(one, two)
        self.assertTrue(one.exists() and two.exists())
        self.assertFalse((self.project / ".continue" / (c.key("session-A") + ".json")).exists())
        self.assertTrue((self.project / ".continue" / (c.key("session-B") + ".json")).exists())

    def test_pointer_failure_keeps_local_checkpoint(self):
        with patch("continuity.publish_pointer", side_effect=ValueError("unsafe")):
            folder = c.save(self.bind(), self.state)
        self.assertTrue((folder / "SESSION.md").exists())
        self.assertTrue(c.read(folder / "metadata.json")["warnings"])

    @unittest.skipUnless(shutil.which("pwsh") and (Path(c.__file__).parent / "poller/codex-limit-resume.ps1").exists(),
                         "pwsh or retired poller script not available")
    def test_retired_entry_never_starts_or_kills_session(self):
        script = Path(c.__file__).parent / "poller/codex-limit-resume.ps1"
        result = subprocess.run(["pwsh", "-NoProfile", "-File", str(script), "-SessionId", "test"],
                                capture_output=True, **c.recovery.hidden_process())
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("Stop-Process", script.read_text())
        self.assertNotIn("Start-Process", script.read_text())

    def test_lock_contention_does_not_overwrite_checkpoint(self):
        binding = self.bind()
        folder = c.save(binding, self.state)
        with c.lock(self.state / "locks" / (binding.stem + ".lock")):
            with self.assertRaises(OSError):
                c.save(binding, self.state, force=True)
        self.assertEqual(c.latest(self.project, self.state), folder)

    def test_same_project_wrong_session_replacement_rejected_in_stream(self):
        binding = self.bind()
        original = c.validate
        def replace_after_validate(*args):
            result = original(*args)
            self.transcript.write_text(json.dumps({"cwd": str(self.project), "sessionId": "OTHER"}) + "\n")
            return result
        with patch("continuity.validate", side_effect=replace_after_validate):
            with self.assertRaises(ValueError):
                c.save(binding, self.state)
        self.assertIsNone(c.latest(self.project, self.state))

    def test_summary_does_not_hold_checkpoint_lock_or_lose_new_job(self):
        c.approve_export(self.project, self.export(), "zai", self.state)
        binding = self.bind()
        c.save(binding, self.state)
        saved = []
        def save_during_summary(*args):
            saved.append(c.save(binding, self.state, force=True))
            return "failed"
        with patch("recovery.summarize", side_effect=save_during_summary):
            c.cycle(self.state)
        self.assertEqual(len(saved), 1)
        job = c.read(next((self.state / "pending").glob("*.json")))
        self.assertEqual(job["checkpoint"], str(saved[0]))
        self.assertNotIn("result", job)

    def test_non_object_binding_is_isolated_from_healthy_sessions(self):
        binding = self.bind()
        for invalid in ([], None, {"project": None, "transcript": None, "session": None}):
            with self.subTest(value=invalid):
                c.write(self.state / "bindings" / "bad.json", invalid)
                c.cycle(self.state)
                self.assertTrue(c.read(binding)["checkpoint"])
                self.assertTrue(c.read(self.state / "worker-status.json")["errors"])

    def test_corrupt_previous_pointer_does_not_prevent_new_registration(self):
        pointer = self.state / c.project_key(self.project) / "latest.json"
        pointer.parent.mkdir(parents=True)
        pointer.write_text("{", encoding="utf-8")
        payload = {"hook_event_name": "SessionStart", "cwd": str(self.project),
                   "session_id": "session-A", "transcript_path": str(self.transcript)}
        with patch("sys.stderr", new_callable=io.StringIO):
            c.hook(payload, "openai", self.state)
        self.assertEqual(len(list((self.state / "bindings").glob("*.json"))), 1)

    def test_export_edit_is_processed_without_transcript_change(self):
        export = self.export()
        c.approve_export(self.project, export, "zai", self.state, allow_future_edits=True)
        c.save(self.bind(), self.state)
        with patch("recovery.summarize", return_value="failed_or_timeout") as helper:
            c.cycle(self.state)
            self.assertEqual(helper.call_count, 1)
            data = c.read(export)
            data["next_steps"] = "Updated approved input"
            c.write(export, data)
            c.cycle(self.state)
            self.assertEqual(helper.call_count, 2)

    def test_summary_result_publication_serializes_with_checkpoint_save(self):
        c.approve_export(self.project, self.export(), "zai", self.state)
        binding = self.bind()
        c.save(binding, self.state)
        pending = self.state / "pending" / (binding.stem + ".json")
        original_write = c.write
        blocked = []
        def concurrent_publication(path, data):
            if Path(path) == pending and data.get("result"):
                try:
                    with c.lock(self.state / "locks" / (binding.stem + ".lock")):
                        pass
                except OSError:
                    blocked.append(True)
                else:
                    c.save(binding, self.state, force=True)
                    blocked.append(False)
            return original_write(path, data)
        with patch("recovery.summarize", return_value="failed"), patch("continuity.write", side_effect=concurrent_publication):
            c.cycle(self.state)
        self.assertEqual(blocked, [True])
        newest = c.save(binding, self.state, force=True)
        self.assertEqual(c.read(pending)["checkpoint"], str(newest))
        self.assertNotIn("result", c.read(pending))

    def test_failed_new_summary_exposes_last_successful_draft(self):
        export = self.export()
        c.approve_export(self.project, export, "zai", self.state, allow_future_edits=True)
        binding = self.bind()
        first = c.save(binding, self.state)
        def successful_summary(folder, helper, reviewed_input):
            c.recovery.atomic_write(Path(folder) / "SESSION.ai-draft.md", "LAST_GOOD")
            return "draft_created"
        with patch("recovery.summarize", side_effect=successful_summary):
            c.cycle(self.state)
        last_good = c.last_good_summary(self.project, self.state)
        data = c.read(export)
        data["next_steps"] = "New export that fails"
        c.write(export, data)
        c.save(binding, self.state, force=True)
        with patch("recovery.summarize", return_value="failed"):
            c.cycle(self.state)
        payload = {"hook_event_name": "SessionStart", "cwd": str(self.project),
                   "session_id": "session-A", "transcript_path": str(self.transcript)}
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            c.hook(payload, "openai", self.state)
        self.assertIn(str(last_good), output.getvalue())
        self.assertEqual(last_good.read_text(), "LAST_GOOD")

    def test_transcript_provider_overrides_hardcoded_openai_hook(self):
        self.transcript.write_text(json.dumps({"type": "session_meta", "payload": {
            "cwd": str(self.project), "id": "session-A", "model_provider": "zai"}}) + "\n", encoding="utf-8")
        binding = self.bind("openai")
        self.assertNotEqual(c.read(binding)["provider"], "openai")
        c.approve_export(self.project, self.export(), "zai", self.state)
        c.save(binding, self.state)
        with patch("recovery.summarize", side_effect=AssertionError("Same provider must not receive export")):
            c.cycle(self.state)

    def checkpoint(self):
        return c.recovery.checkpoint(self.project, state=self.state)

    @patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS="1")
    def test_standalone_glm_protected_from_checkpoint_return_through_summary(self):
        checkpoint = c.recovery.checkpoint

        def concurrent_save(folder):
            new = checkpoint(self.project, state=self.state)
            self.assertTrue(folder.is_dir())
            self.assertTrue(any("summary lock" in w for w in c.read(new / "metadata.json")["warnings"]))

        def after_checkpoint(*args, **kwargs):
            folder = checkpoint(*args, **kwargs)
            concurrent_save(folder)
            return folder

        def summarize(folder, helper, reviewed):
            concurrent_save(folder)
            return "draft_created"

        args = ["recovery.py", "--project", str(self.project), "--state", str(self.state),
                "--glm", "--glm-input", str(self.export())]
        with patch.object(sys, "argv", args), patch("recovery.discover", return_value=[]), \
                patch("recovery.checkpoint", side_effect=after_checkpoint), \
                patch("recovery.summarize", side_effect=summarize) as summary, \
                patch("sys.stdout", new_callable=io.StringIO):
            c.recovery.main()
        self.checkpoint()
        self.assertFalse(summary.call_args.args[0].exists())

    @patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS="1")
    def test_pruning_requires_name_and_identity_but_accepts_legacy_metadata(self):
        legacy = self.checkpoint()
        data = c.read(legacy / "metadata.json")
        del data["created_ns"]
        c.write(legacy / "metadata.json", data)
        c.os.utime(legacy / "SESSION.md", (1, 1))
        unrelated = legacy.parent / "notes"
        copied = legacy.parent / "20000101T000000-deadbeef"
        missing = legacy.parent / "20000101T000001-deadbeef"
        for folder in (unrelated, copied, missing):
            shutil.copytree(legacy, folder)
        c.write(unrelated / "metadata.json", dict(data, checkpoint=str(unrelated)))
        del data["checkpoint"]
        c.write(missing / "metadata.json", data)
        self.checkpoint()
        self.assertFalse(legacy.exists())
        for folder in (unrelated, copied, missing):
            self.assertTrue((folder / "SESSION.md").is_file())

    @unittest.skipUnless(hasattr(c.os, "mkfifo"), "Requires FIFO support")
    @patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS="1")
    def test_pruning_skips_fifo_log_with_warning(self):
        log = self.checkpoint().parent / "pruning.log"
        log.unlink()
        c.os.mkfifo(log)
        # Fail immediately instead of hanging if a blocking read returns.
        def guard(opener):
            def checked(path, *args, **kwargs):
                self.assertNotEqual(path, log)
                return opener(path, *args, **kwargs)
            return checked

        with patch("io.open", guard(io.open)), patch("os.open", guard(c.os.open)):
            new = self.checkpoint()
        self.assertTrue(log.is_fifo())
        self.assertIn("Checkpoint pruning log unavailable.", c.read(new / "metadata.json")["warnings"])

    @patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS="1")
    def test_active_summary_protects_replaced_pending_checkpoint(self):
        binding = self.bind()
        first = c.save(binding, self.state)
        with c.lock(self.state / "locks" / ("summary-" + binding.stem + ".lock")):
            with self.transcript.open("a") as stream:
                stream.write("{}\n")
            replacement = c.save(binding, self.state)
            pending = self.state / "pending" / binding.name
            self.assertEqual(c.read(pending)["checkpoint"], str(replacement))
            new = self.checkpoint()
            self.assertTrue((first / "SESSION.md").exists())
            self.assertTrue(any("summary lock" in w for w in c.read(new / "metadata.json")["warnings"]))
        self.checkpoint()
        self.assertFalse(first.exists())

    @patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS="1")
    def test_summary_result_protects_checkpoint_and_draft_parent(self):
        with patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS="0"):
            source, artifact, obsolete = [self.checkpoint() for _ in range(3)]
        draft = artifact / "SESSION.ai-draft.md"
        draft.write_text("saved draft")
        c.write(self.state / "summary-results/result.json",
                {"status": "draft_created", "checkpoint": str(source), "draft": str(draft)})
        self.checkpoint()
        # The marker needs the draft for reuse. Its source is only an audit reference.
        self.assertFalse(source.exists())
        self.assertEqual(draft.read_text(), "saved draft")
        self.assertFalse(obsolete.exists())

    @patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS="1")
    def test_terminal_jobs_are_audit_only_and_other_jobs_retry(self):
        terminal = ("draft_created", "draft_reused_same_export", "already_attempted",
                    "legacy_success_unverifiable")
        jobs = {}
        for result in (*terminal, "export_reapproval_required", "unknown", None):
            folder = self.checkpoint()
            job = self.state / "pending" / (str(result) + ".json")
            task = {"checkpoint": str(folder)}
            if result:
                task["result"] = result
            c.write(job, task)
            jobs[result] = (folder, job, task)
        self.checkpoint()
        with patch("continuity.process_summary", return_value="not_approved") as process:
            c.cycle(self.state)
        retried = [call.args[0] for call in process.call_args_list]
        for result, (folder, job, task) in jobs.items():
            with self.subTest(result=result):
                self.assertEqual(folder.exists(), result not in terminal)
                self.assertEqual(job in retried, result not in terminal)
                self.assertEqual(c.read(job), task)

    @patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS="1")
    def test_binding_protection_ends_when_pending_target_changes(self):
        binding = self.bind()
        saved = c.save(binding, self.state)
        job = self.state / "pending" / binding.name
        task = dict(c.read(job), result="draft_created")
        c.write(job, task)
        other = self.checkpoint()
        self.assertTrue(saved.exists())
        c.write(job, dict(task, checkpoint=str(other)))
        self.checkpoint()
        self.assertFalse(saved.exists())
        self.assertFalse(other.exists())

    @patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS="1")
    def test_invalid_pending_skips_pruning(self):
        old = self.checkpoint()
        for task in ({"checkpoint": ""}, {"checkpoint": str(old), "result": []}):
            c.write(self.state / "pending/job.json", task)
            new = self.checkpoint()
            self.assertTrue(old.exists())
            self.assertTrue(any("pruning" in w for w in c.read(new / "metadata.json")["warnings"]))

    def test_registration_only_cleans_missing_transcripts_in_same_project(self):
        old = self.bind()
        other = self.base / "other"
        other.mkdir()

        def register(project):
            path = project / "other.jsonl"
            path.write_text(json.dumps({"cwd": str(project), "sessionId": "B"}) + "\n")
            return c.register(project, path, "B", "unknown", self.state)

        c.os.utime(old, (1, 1))
        current = register(self.project)
        self.assertTrue(old.exists())
        self.transcript.unlink()
        foreign = register(other)
        self.assertTrue(old.exists())
        with c.lock(self.state / "locks" / (old.stem + ".lock")):
            register(self.project)
            self.assertTrue(old.exists())
        register(self.project)
        self.assertFalse(old.exists())
        self.assertTrue(current.exists() and foreign.exists())

    def test_registration_respects_pending_and_skips_corrupt_bindings(self):
        current = self.bind()
        old = current.with_name("old.json")
        corrupt = current.with_name("corrupt.json")
        corrupt.write_text("{")
        c.write(old, dict(c.read(current), session="old", transcript=str(self.base / "missing")))
        job = self.state / "pending" / old.name
        for result in ("export_reapproval_required", "unknown", "already_attempted"):
            c.write(job, {"binding": str(old), "checkpoint": str(self.checkpoint()), "result": result})
            self.bind()
            self.assertEqual(old.exists(), result != "already_attempted")
            self.assertTrue(job.exists() and corrupt.exists())

    @unittest.skipUnless(c.os.name == "posix", "POSIX symlinks")
    def test_registration_skips_linked_bindings_and_pending_jobs(self):
        current = self.bind()
        old = current.with_name("old.json")
        link = current.with_name("linked.json")
        c.write(old, dict(c.read(current), session="old", transcript=str(self.base / "missing")))
        link.symlink_to(old)
        job = self.state / "pending" / old.name
        job.parent.mkdir()
        job.symlink_to(self.base / "absent")
        self.bind()
        self.assertTrue(old.exists() and link.is_symlink())
        job.unlink()
        with patch.object(Path, "unlink", side_effect=PermissionError):
            self.assertEqual(self.bind(), current)
        self.assertTrue(old.exists())

    def test_session_pointer_cleanup_preserves_unrelated_files(self):
        folder = self.checkpoint()
        target = self.project / ".continue"
        c.publish_pointer(self.project, folder, "old")
        old = target / (c.key("old") + ".json")
        foreign = target / (c.key("foreign") + ".json")
        corrupt = target / (c.key("corrupt") + ".json")
        c.write(foreign, {"project": "other"})
        corrupt.write_text("{")
        c.write(target / "notes.json", c.read(old))
        if c.os.name == "posix":
            link = target / (c.key("link") + ".json")
            link.symlink_to(target / "notes.json")
        c.publish_pointer(self.project, folder, "new")
        self.assertFalse(old.exists())
        self.assertTrue(foreign.exists() and corrupt.exists() and (target / "notes.json").exists())
        self.assertEqual(c.read(target / "latest.json")["session"], "new")
        if c.os.name == "posix":
            self.assertTrue(link.is_symlink())

    def test_pointer_cleanup_preserves_malformed_same_project_records(self):
        folder = self.checkpoint()
        target = self.project / ".continue"
        record = dict(project=str(self.project.resolve()), session="old", checkpoint=str(folder))
        malformed = [
            {"project": record["project"]}, dict(record, extra=True),
            dict(record, session=""), dict(record, session=42), dict(record, checkpoint=[]),
            dict(record, checkpoint=str(Path(folder.parent.name) / folder.name)),
            dict(record, checkpoint=str(folder.parent / "notes")),
            dict(record, checkpoint=str(self.state / ("g" * 16) / folder.name)),
        ]
        paths = [target / (c.key(str(i)) + ".json") for i in range(len(malformed))]
        for path, data in zip(paths, malformed):
            c.write(path, data)
        c.publish_pointer(self.project, folder, "new")
        for path, data in zip(paths, malformed):
            with self.subTest(record=data):
                self.assertEqual(c.read(path), data)

    def test_worker_starts_keep_newest_numeric_files(self):
        starts = self.state / "worker-starts"
        for n in range(25):
            c.write(starts / f"{n}.json", {})
        c.write(starts / "other.json", {})
        (starts / "100.json").mkdir()
        if c.os.name == "posix":
            (starts / "101.json").symlink_to(starts / "other.json")
        with patch.object(sys, "argv", ["continuity.py", "watch", "--once", "--state", str(self.state)]):
            c.main()
        kept = [int(p.stem) for p in starts.iterdir()
                if p.stem.isdigit() and not p.is_symlink() and p.is_file()]
        self.assertEqual(len(kept), 20)
        self.assertEqual(sorted(kept)[:-1], list(range(6, 25)))
        self.assertTrue((starts / "other.json").exists())
        if c.os.name == "posix":
            self.assertTrue((starts / "101.json").is_symlink())

    def test_queue_backups_keep_newest_by_mtime_and_preserved_file(self):
        directory = self.state / "queue-corruption"
        directory.mkdir(parents=True)
        job = self.base / (c.key("session") + ".json")
        job.write_bytes(b"bad")
        c.preserve_corrupt_queue(job, self.state)
        preserved = next(directory.iterdir())
        c.os.utime(preserved, (1, 1))
        backups = []
        for n in range(25):
            path = directory / f"{job.stem}-{100-n:064x}.bin"
            path.write_bytes(b"old")
            c.os.utime(path, (10+n, 10+n))
            backups.append(path)
        unrelated = directory / "other.bin"
        unrelated.touch()
        if c.os.name == "posix":
            link = directory / f"{job.stem}-{'f'*64}.bin"
            link.symlink_to(unrelated)
        c.preserve_corrupt_queue(job, self.state)
        self.assertEqual(preserved.read_bytes(), b"bad")
        self.assertEqual([p for p in backups if p.exists()], backups[-19:])
        self.assertTrue(unrelated.exists())
        if c.os.name == "posix":
            self.assertTrue(link.is_symlink())

    @patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS="1")
    def test_binding_protects_checkpoint_after_interrupted_queue_publication(self):
        binding = self.bind()
        with patch("continuity.queue_checkpoint", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                c.save(binding, self.state)
        saved = Path(c.read(binding)["checkpoint"])
        pending = self.state / "pending" / binding.name
        self.assertFalse(pending.exists())
        obsolete = self.checkpoint()
        self.checkpoint()
        self.assertFalse(obsolete.exists())
        self.assertTrue((saved / "SESSION.md").is_file())
        self.assertIsNone(c.save(binding, self.state))
        self.assertEqual(c.read(pending)["checkpoint"], str(saved))

    @patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS="1")
    def test_newer_binding_survives_pruning_until_queue_recovery(self):
        binding = self.bind()
        first = c.save(binding, self.state)
        pending = self.state / "pending" / binding.name
        with self.transcript.open("a") as stream:
            stream.write('{"type":"new_data"}\n')
        with patch("continuity.queue_checkpoint", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                c.save(binding, self.state)
        saved = Path(c.read(binding)["checkpoint"])
        self.assertNotEqual(saved, first)
        self.assertEqual(c.read(pending)["checkpoint"], str(first))
        self.checkpoint()
        self.assertTrue((saved / "SESSION.md").is_file())
        self.assertIsNone(c.save(binding, self.state))
        self.assertEqual(c.read(pending)["checkpoint"], str(saved))

    @patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS="1")
    def test_missing_comparison_timestamp_aborts_pruning(self):
        binding = self.bind()
        saved = c.save(binding, self.state)
        other = self.checkpoint()
        pending = self.state / "pending" / binding.name
        c.write(pending, dict(c.read(pending), checkpoint=str(other), result="draft_created"))
        for folder in (saved, other):
            metadata = folder / "metadata.json"
            data = c.read(metadata)
            c.write(metadata, {k: v for k, v in data.items() if k != "created_ns"})
            new = self.checkpoint()
            self.assertTrue(saved.exists() and other.exists())
            self.assertTrue(any("pruning" in w for w in c.read(new / "metadata.json")["warnings"]))
            c.write(metadata, data)

    @patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS="1")
    def test_unreadable_binding_skips_pruning_until_readable(self):
        old = self.checkpoint()
        binding = self.bind()
        read_metadata = c.recovery._read_checkpoint_metadata

        def read_except_binding(path):
            if path == binding:
                raise PermissionError
            return read_metadata(path)

        with patch.object(c.recovery, "_read_checkpoint_metadata", side_effect=read_except_binding):
            self.checkpoint()
        self.assertTrue(old.exists())
        self.checkpoint()
        self.assertFalse(old.exists())

    @patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS="1")
    def test_invalid_binding_skips_pruning(self):
        old = self.checkpoint()
        binding = self.bind()
        for content in ("{", "{}", '{"checkpoint": null}', '{"checkpoint": ""}'):
            with self.subTest(content=content):
                binding.write_text(content, encoding="utf-8")
                new = self.checkpoint()
                self.assertTrue(old.exists())
                self.assertTrue(any("pruning" in w for w in c.read(new / "metadata.json")["warnings"]))

    def test_unchanged_save_restores_pending_only_under_project_lock(self):
        binding = self.bind()
        folder = c.save(binding, self.state)
        pending = self.state / "pending" / binding.name
        pending.unlink()
        with c.lock(self.state / "locks" / (c.project_key(self.project) + ".lock")):
            with self.assertRaises(OSError):
                c.save(binding, self.state)
            self.assertFalse(pending.exists())
        self.assertIsNone(c.save(binding, self.state))
        self.assertEqual(c.read(pending)["checkpoint"], str(folder))

    @patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS="1")
    def test_dormant_bucket_is_untouched_on_read_and_other_project_save(self):
        first = self.checkpoint()
        with patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS="0"):
            old = self.checkpoint()
        c.os.utime(old, (1, 1))
        log = old.parent / "pruning.log"
        before = log.read_bytes()
        other = self.base / "other"
        other.mkdir()
        c.recovery.checkpoint(other, state=self.state)
        self.assertEqual(c.latest(self.project, self.state), old)
        self.assertTrue(first.exists())
        self.assertEqual(old.stat().st_mtime, 1)
        self.assertEqual(log.read_bytes(), before)

    @patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS="2")
    def test_retention_keeps_newest_and_bounds_log(self):
        first, second, third, fourth = [self.checkpoint() for _ in range(4)]
        self.assertFalse(first.exists())
        self.assertFalse(second.exists())
        self.assertTrue(third.exists())
        self.assertTrue(fourth.exists())
        log = first.parent / "pruning.log"
        self.assertEqual(len(log.read_text().splitlines()), 4)
        log.write_bytes(b"x" * c.recovery.MAX_LOG_BYTES)
        self.checkpoint()
        self.assertLessEqual(log.stat().st_size, c.recovery.MAX_LOG_BYTES)
        self.assertIn("removed=1", log.read_text())

    @patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS="1")
    def test_retention_protects_pointer_pending_and_new_checkpoint(self):
        with patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS="0"):
            latest, pending, obsolete, new = [self.checkpoint() for _ in range(4)]
        c.write(latest.parent / "latest.json", c.read(latest / "metadata.json"))
        c.write(self.state / "pending/job.json", {"checkpoint": str(pending)})
        c.recovery.prune_checkpoints(new, [])
        self.assertEqual(c.latest(self.project, self.state), latest)
        self.assertTrue(pending.exists())
        self.assertTrue(new.exists())
        self.assertFalse(obsolete.exists())

    @unittest.skipUnless(c.os.name == "posix", "POSIX symlinks")
    @patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS="1")
    def test_pruning_skips_links_and_incomplete_folders(self):
        old = self.checkpoint()
        outside = self.base / "outside"
        shutil.copytree(old, outside)
        link = old.parent / "link"
        link.symlink_to(outside)
        partial = old.parent / "partial"
        partial.mkdir()
        (partial / "SESSION.md").touch()
        self.checkpoint()
        self.assertFalse(old.exists())
        self.assertTrue(link.is_symlink())
        self.assertTrue((outside / "SESSION.md").exists())
        self.assertTrue(partial.exists())
        bucket = old.parent
        bucket.rename(self.base / "moved")
        bucket.symlink_to(self.base / "moved")
        with self.assertRaises(ValueError):
            self.checkpoint()

    @patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS="1")
    def test_prune_failure_warns_without_exposing_exception(self):
        first = self.checkpoint()
        with patch("recovery.shutil.rmtree", side_effect=PermissionError("SECRET")):
            new = self.checkpoint()
        self.assertTrue(first.exists())
        self.assertTrue(c.read(new / "metadata.json")["warnings"])
        self.assertEqual(c.read(new.parent / "latest.json")["warnings"],
                         c.read(new / "metadata.json")["warnings"])
        self.assertNotIn("SECRET", (new.parent / "pruning.log").read_text())
        self.assertEqual(c.latest(self.project, self.state), new)

    @patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS="1")
    def test_deduplicated_latest_reads_and_protects_original_tail(self):
        def capture():
            return c.recovery.checkpoint(self.project, self.transcript, self.state)

        first, second, third = [capture() for _ in range(3)]
        self.assertFalse(second.exists())
        self.assertTrue((first / "transcript-tail.jsonl").is_file())
        self.assertFalse((third / "transcript-tail.jsonl").exists())
        data = c.read(third / "metadata.json")
        self.assertTrue(data["transcript_complete"])
        self.assertEqual(data["transcript_tail_dedup_from"], str(first))
        self.assertEqual(c.latest(self.project, self.state), third)
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            c.hook({"hook_event_name": "SessionStart", "cwd": str(self.project)}, "openai", self.state)
        self.assertIn(str(third / "SESSION.md"), output.getvalue())
        with self.transcript.open("a") as stream:
            stream.write("{}\n")
        changed = capture()
        self.assertTrue((changed / "transcript-tail.jsonl").is_file())
        self.assertFalse(third.exists())
        self.assertFalse(first.exists())

    @patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS="1")
    def test_failed_dedup_deletion_preserves_tail(self):
        holder = c.recovery.checkpoint(self.project, self.transcript, self.state)
        reference = c.recovery.checkpoint(self.project, self.transcript, self.state)
        with patch("recovery.shutil.rmtree", side_effect=PermissionError) as remove:
            self.checkpoint()
        remove.assert_called_once_with(reference)
        self.assertTrue((holder / "transcript-tail.jsonl").exists())

    @patch.dict(c.os.environ)
    def test_default_retention_and_invalid_values(self):
        c.os.environ.pop("CONTINUE_KEEP_CHECKPOINTS", None)
        folders = [self.checkpoint() for _ in range(21)]
        self.assertFalse(folders[0].exists())
        self.assertTrue(all(folder.exists() for folder in folders[1:]))
        for value in ("0", "-1", "invalid"):
            with self.subTest(value=value), patch.dict(c.os.environ, CONTINUE_KEEP_CHECKPOINTS=value):
                self.checkpoint()
                self.assertTrue(folders[1].exists())

    def test_incomplete_transcript_snapshot_waits_for_signature_change(self):
        binding = self.bind()
        with patch("recovery.transcript_snapshot", return_value=(None, ["Verified transcript stream could not be fully read; tail unavailable."])):
            incomplete = c.save(binding, self.state)
        self.assertFalse((incomplete / "transcript-tail.jsonl").exists())
        self.assertIsNone(c.save(binding, self.state))
        c.cycle(self.state)
        self.assertEqual(list(incomplete.parent.glob("*/SESSION.md")), [incomplete / "SESSION.md"])
        with self.transcript.open("a") as stream:
            stream.write("{}\n")
        recovered = c.save(binding, self.state)
        self.assertIsNotNone(recovered)
        self.assertTrue((recovered / "transcript-tail.jsonl").is_file())

    def test_stop_hook_waits_for_short_worker_lock_contention(self):
        binding = self.bind()
        first = c.save(binding, self.state)
        with self.transcript.open("a", encoding="utf-8") as stream:
            stream.write('{"type":"event_msg","payload":{"type":"synthetic"}}\n')
        marker = self.base / "lock-ready"
        command = ("import continuity,time,pathlib,sys; "
                   "context=continuity.lock(pathlib.Path(sys.argv[1])); context.__enter__(); "
                   "pathlib.Path(sys.argv[2]).write_text('ready'); time.sleep(0.5); context.__exit__(None,None,None)")
        process = subprocess.Popen([sys.executable, "-c", command,
                                   str(self.state / "locks" / (binding.stem + ".lock")), str(marker)],
                                   cwd=Path(c.__file__).parent, **c.recovery.hidden_process())
        try:
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertTrue(marker.exists())
            c.hook({"hook_event_name": "Stop", "cwd": str(self.project), "session_id": "session-A",
                    "transcript_path": str(self.transcript)}, "openai", self.state)
            self.assertNotEqual(c.latest(self.project, self.state), first)
        finally:
            process.wait(timeout=5)

    def test_last_good_summary_recovers_legacy_success_metadata(self):
        folder = c.save(self.bind(), self.state)
        c.recovery.atomic_write(folder / "SESSION.ai-draft.md", "LEGACY_GOOD")
        details = c.read(folder / "metadata.json")
        details["model_status"] = "draft_created"
        c.write(folder / "metadata.json", details)
        recovered = c.last_good_summary(self.project, self.state)
        self.assertEqual(recovered.read_text(), "LEGACY_GOOD")
        self.assertNotEqual(recovered, folder / "SESSION.ai-draft.md")
        self.assertIsNone(c.read(folder.parent / "last-good-summary.json")["input_digest"])
        self.assertTrue((folder.parent / "last-good-summary.json").exists())

    def test_corrupt_export_policy_does_not_prevent_local_registration(self):
        policy = self.state / "policies" / (c.project_key(self.project) + ".json")
        c.write(policy, None)
        payload = {"hook_event_name": "SessionStart", "cwd": str(self.project),
                   "session_id": "session-A", "transcript_path": str(self.transcript)}
        with patch("sys.stderr", new_callable=io.StringIO):
            c.hook(payload, "openai", self.state)
        self.assertEqual(len(list((self.state / "bindings").glob("*.json"))), 1)

    def successful_export_summary(self, folder, helper, reviewed_input):
        c.recovery.atomic_write(Path(folder) / "SESSION.ai-draft.md", "DRAFT:" + c.read(reviewed_input)["goal"])
        metadata = c.read(Path(folder) / "metadata.json")
        metadata["model_status"] = "draft_created"
        c.write(Path(folder) / "metadata.json", metadata)
        return "draft_created"

    def test_export_a_b_a_reuses_original_content_on_same_checkpoint(self):
        export = self.export()
        c.approve_export(self.project, export, "zai", self.state, allow_future_edits=True)
        folder = c.save(self.bind(), self.state)
        pending = next((self.state / "pending").glob("*.json"))
        with patch("recovery.summarize", side_effect=self.successful_export_summary) as helper:
            for goal in ("A", "B", "A"):
                data = c.read(export)
                data["goal"] = goal
                c.write(export, data)
                c.process_summary(pending, self.state)
                self.assertEqual((folder / "SESSION.ai-draft.md").read_text(), "DRAFT:" + goal)
                self.assertEqual(c.read(folder / "handoff-input.json")["goal"], goal)
                last = c.read(folder.parent / "last-good-summary.json")
                self.assertEqual(last["input_digest"], c.key(c.clean_export(export)))
                self.assertEqual(Path(last["draft"]).read_text(), "DRAFT:" + goal)
            self.assertEqual(helper.call_count, 2)

    def test_failed_export_b_keeps_immutable_last_good_a(self):
        export = self.export()
        c.approve_export(self.project, export, "zai", self.state, allow_future_edits=True)
        folder = c.save(self.bind(), self.state)
        pending = next((self.state / "pending").glob("*.json"))
        with patch("recovery.summarize", side_effect=self.successful_export_summary):
            c.cycle(self.state)
        last = c.last_good_summary(self.project, self.state)
        expected = last.read_text()
        data = c.read(export)
        data["goal"] = "B"
        c.write(export, data)
        with patch("recovery.summarize", return_value="failed"):
            c.process_summary(pending, self.state)
        c.recovery.atomic_write(folder / "SESSION.ai-draft.md", "MUTATED_DISPLAY")
        self.assertEqual(last.read_text(), expected)
        self.assertEqual(c.last_good_summary(self.project, self.state), last)

    def test_display_mutation_cannot_corrupt_success_cache(self):
        export = self.export()
        c.approve_export(self.project, export, "zai", self.state)
        folder = c.save(self.bind(), self.state)
        pending = next((self.state / "pending").glob("*.json"))
        with patch("recovery.summarize", side_effect=self.successful_export_summary) as helper:
            c.cycle(self.state)
            expected = (folder / "SESSION.ai-draft.md").read_text()
            c.recovery.atomic_write(folder / "SESSION.ai-draft.md", "WRONG_DISPLAY")
            c.process_summary(pending, self.state)
        self.assertEqual((folder / "SESSION.ai-draft.md").read_text(), expected)
        self.assertEqual(helper.call_count, 1)

    def test_legacy_mutable_success_is_not_reused_as_verified_export(self):
        export = self.export()
        c.approve_export(self.project, export, "zai", self.state)
        folder = c.save(self.bind(), self.state)
        digest = c.key(c.clean_export(export))
        marker = self.state / "summary-results" / (c.key(str(self.project) + digest) + ".json")
        c.write(marker, {"status": "draft_created", "checkpoint": str(folder)})
        c.recovery.atomic_write(folder / "SESSION.ai-draft.md", "UNVERIFIABLE_LEGACY")
        pending = next((self.state / "pending").glob("*.json"))
        with patch("recovery.summarize", side_effect=AssertionError("Do not resubmit old input")):
            self.assertEqual(c.process_summary(pending, self.state), "legacy_success_unverifiable")

    def test_policy_internal_field_damage_never_blocks_registration(self):
        export = self.export()
        for case_index, malformed in enumerate(("missing", None, 123, [], "")):
            with self.subTest(file=malformed):
                c.approve_export(self.project, export, "zai", self.state)
                policy_path = self.state / "policies" / (c.project_key(self.project) + ".json")
                policy = c.read(policy_path)
                if malformed == "missing":
                    policy.pop("file")
                else:
                    policy["file"] = malformed
                c.write(policy_path, policy)
                session = "policy-case-" + str(case_index)
                transcript = self.base / (session + ".jsonl")
                transcript.write_text(json.dumps({"type": "session_meta", "payload": {
                    "cwd": str(self.project), "id": session}}) + "\n", encoding="utf-8")
                payload = {"hook_event_name": "SessionStart", "cwd": str(self.project),
                           "session_id": session, "transcript_path": str(transcript)}
                with patch("sys.stderr", new_callable=io.StringIO), patch("sys.stdout", new_callable=io.StringIO):
                    c.hook(payload, "openai", self.state)
                self.assertEqual(len(list((self.state / "bindings").glob("*.json"))), case_index + 1)
                with patch("recovery.summarize", side_effect=AssertionError("Invalid policy cannot export")):
                    c.cycle(self.state)

    def test_missing_pending_write_recovers_with_unchanged_transcript(self):
        export = self.export()
        c.approve_export(self.project, export, "zai", self.state, allow_future_edits=True)
        binding = self.bind()
        pending = self.state / "pending" / (binding.stem + ".json")
        original_write = c.write
        def fail_pending(path, data):
            if Path(path) == pending:
                raise OSError("Transient queue write failure")
            return original_write(path, data)
        with patch("continuity.write", side_effect=fail_pending):
            c.cycle(self.state)
        folder = Path(c.read(binding)["checkpoint"])
        self.assertTrue((folder / "SESSION.md").is_file())
        self.assertFalse(pending.exists())
        data = c.read(export)
        data["goal"] = "UPDATED_AFTER_QUEUE_FAILURE"
        c.write(export, data)
        with patch("recovery.summarize", side_effect=self.successful_export_summary) as helper:
            c.cycle(self.state)
            c.cycle(self.state)
            self.assertEqual(helper.call_count, 1)
        self.assertEqual(c.read(pending)["checkpoint"], str(folder))
        self.assertEqual((folder / "SESSION.ai-draft.md").read_text(), "DRAFT:UPDATED_AFTER_QUEUE_FAILURE")
        self.assertEqual(c.read(self.state / "worker-status.json")["errors"], [])

    def test_stale_pending_is_repaired_after_new_checkpoint_queue_failure(self):
        binding = self.bind()
        first = c.save(binding, self.state)
        pending = self.state / "pending" / (binding.stem + ".json")
        with self.transcript.open("a") as stream:
            stream.write('{"type":"new_data"}\n')
        original_write = c.write
        def fail_pending(path, data):
            if Path(path) == pending:
                raise OSError("Transient queue update failure")
            return original_write(path, data)
        with patch("continuity.write", side_effect=fail_pending), self.assertRaises(OSError):
            c.save(binding, self.state)
        newest = Path(c.read(binding)["checkpoint"])
        self.assertNotEqual(newest, first)
        c.cycle(self.state)
        self.assertEqual(c.read(pending)["checkpoint"], str(newest))

    def test_queue_repair_preserves_existing_matching_result(self):
        binding = self.bind()
        c.save(binding, self.state)
        pending = self.state / "pending" / (binding.stem + ".json")
        data = c.read(pending)
        data["result"] = "already_attempted"
        c.write(pending, data)
        self.assertIsNone(c.save(binding, self.state))
        self.assertEqual(c.read(pending), data)

    def test_slow_summary_delays_worker_save_until_next_cycle(self):
        c.approve_export(self.project, self.export(), "zai", self.state)
        binding = self.bind()
        first = c.save(binding, self.state)
        entered = threading.Event()
        release = threading.Event()
        failures = []
        def slow_summary(*arguments):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("test synchronization")
            return "failed"
        def run_cycle():
            try:
                c.cycle(self.state)
            except Exception as error:
                failures.append(error)
        with patch("recovery.summarize", side_effect=slow_summary):
            worker = threading.Thread(target=run_cycle)
            worker.start()
            try:
                self.assertTrue(entered.wait(5))
                with self.transcript.open("a") as stream:
                    stream.write('{"marker":"AFTER_SUMMARY_STARTED"}\n')
                self.assertNotIn("AFTER_SUMMARY_STARTED", (first / "transcript-tail.jsonl").read_text())
            finally:
                release.set()
                worker.join(timeout=5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(c.latest(self.project, self.state), first)
        c.cycle(self.state)
        self.assertIn("AFTER_SUMMARY_STARTED", (c.latest(self.project, self.state) / "transcript-tail.jsonl").read_text())

    def test_corrupt_immutable_artifact_is_rejected_without_resubmission(self):
        export = self.export()
        c.approve_export(self.project, export, "zai", self.state)
        c.save(self.bind(), self.state)
        with patch("recovery.summarize", side_effect=self.successful_export_summary):
            c.cycle(self.state)
        artifact = c.last_good_summary(self.project, self.state)
        c.recovery.atomic_write(artifact, "CORRUPTED_ARTIFACT")
        pending = next((self.state / "pending").glob("*.json"))
        with patch("recovery.summarize", side_effect=AssertionError("Do not repeat a submitted input")):
            with self.assertRaises(ValueError):
                c.process_summary(pending, self.state)

    def test_corrupt_pending_is_preserved_and_repaired(self):
        export = self.export()
        c.approve_export(self.project, export, "zai", self.state, allow_future_edits=True)
        binding = self.bind()
        folder = c.save(binding, self.state)
        pending = self.state / "pending" / (binding.stem + ".json")
        with patch("recovery.summarize", side_effect=self.successful_export_summary) as helper:
            for case_index, content in enumerate((b"null", b"{", b"[]", b"\xff")):
                with self.subTest(content=content):
                    data = c.read(export)
                    data["goal"] = "CORRUPT_CASE_" + str(case_index)
                    c.write(export, data)
                    pending.write_bytes(content)
                    c.cycle(self.state)
                    self.assertEqual(c.read(pending)["binding"], str(binding))
                    self.assertEqual(c.read(pending)["checkpoint"], str(folder))
                    self.assertEqual(c.read(binding)["checkpoint"], str(folder))
                    backups = list((self.state / "queue-corruption").glob("*.bin"))
                    self.assertEqual(len(backups), case_index + 1)
                    self.assertIn(content, [backup.read_bytes() for backup in backups])
                    self.assertEqual((folder / "SESSION.ai-draft.md").read_text(), "DRAFT:" + data["goal"])
                    c.cycle(self.state)
                    self.assertEqual(helper.call_count, case_index + 1)
                    self.assertEqual(c.read(self.state / "worker-status.json")["errors"], [])

    def test_corrupt_queue_repair_never_resubmits_failed_or_attempting_input(self):
        export = self.export()
        c.approve_export(self.project, export, "zai", self.state, allow_future_edits=True)
        binding = self.bind()
        folder = c.save(binding, self.state)
        pending = self.state / "pending" / (binding.stem + ".json")
        for status in ("failed", "attempting"):
            with self.subTest(status=status):
                data = c.read(export)
                data["goal"] = status
                c.write(export, data)
                digest = c.key(c.clean_export(export))
                marker = self.state / "summary-results" / (c.key(str(self.project) + digest) + ".json")
                c.write(marker, {"status": status, "checkpoint": str(folder)})
                pending.write_bytes(b"{")
                with patch("recovery.summarize", side_effect=AssertionError("No duplicate submission")):
                    c.cycle(self.state)
                    c.cycle(self.state)
                self.assertEqual(c.read(pending)["result"], "already_attempted")
                self.assertEqual(c.read(marker)["status"], status)
                self.assertEqual(c.read(self.state / "worker-status.json")["errors"], [])

    def test_unreadable_pending_is_not_overwritten(self):
        binding = self.bind()
        c.save(binding, self.state)
        pending = self.state / "pending" / (binding.stem + ".json")
        original = pending.read_bytes()
        original_read = c.read
        def denied_read(path):
            if Path(path) == pending:
                raise PermissionError("Cannot inspect existing queue")
            return original_read(path)
        with patch("continuity.read", side_effect=denied_read), self.assertRaises(PermissionError):
            c.save(binding, self.state)
        self.assertEqual(pending.read_bytes(), original)
        self.assertFalse((self.state / "queue-corruption").exists())

    def test_failed_queue_backup_leaves_original_and_recovers_later(self):
        export = self.export()
        c.approve_export(self.project, export, "zai", self.state)
        binding = self.bind()
        c.save(binding, self.state)
        pending = self.state / "pending" / (binding.stem + ".json")
        pending.write_bytes(b"null")
        original_replace = c.os.replace
        def failed_backup(source, destination):
            if Path(destination).parent == self.state / "queue-corruption":
                raise OSError("Backup publication unavailable")
            return original_replace(source, destination)
        with patch("continuity.os.replace", side_effect=failed_backup), \
                patch("recovery.summarize", side_effect=AssertionError("Do not process corrupt queue")):
            c.cycle(self.state)
        self.assertEqual(pending.read_bytes(), b"null")
        self.assertTrue(c.read(self.state / "worker-status.json")["errors"])
        with patch("recovery.summarize", side_effect=self.successful_export_summary) as helper:
            c.cycle(self.state)
            c.cycle(self.state)
            self.assertEqual(helper.call_count, 1)
        self.assertEqual(c.read(self.state / "worker-status.json")["errors"], [])

    def test_fresh_process_repairs_corrupt_pending_without_log_change(self):
        binding = self.bind()
        folder = c.save(binding, self.state)
        pending = self.state / "pending" / (binding.stem + ".json")
        pending.write_bytes(b"{")
        result = subprocess.run([sys.executable, c.__file__, "watch", "--state", str(self.state), "--once"],
                                capture_output=True, timeout=20, **c.recovery.hidden_process())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(c.read(pending), {"binding": str(binding), "checkpoint": str(folder)})
        self.assertEqual(c.read(binding)["checkpoint"], str(folder))
        backups = list((self.state / "queue-corruption").glob("*.bin"))
        self.assertEqual([backup.read_bytes() for backup in backups], [b"{"])
        self.assertEqual(c.read(self.state / "worker-status.json")["errors"], [])

    def test_malformed_queue_objects_are_backed_up_before_repair(self):
        binding = self.bind()
        folder = c.save(binding, self.state)
        pending = self.state / "pending" / (binding.stem + ".json")
        valid = {"binding": str(binding), "checkpoint": str(folder)}
        cases = [{}, {"binding": None, "checkpoint": 123},
                 dict(valid, binding="relative.json"), dict(valid, checkpoint=""),
                 dict(valid, result={}), dict(valid, binding=str(self.base / "foreign-binding.json")),
                 dict(valid, checkpoint=str(self.base / "foreign-checkpoint"))]
        for malformed in cases:
            with self.subTest(queue=malformed):
                content = json.dumps(malformed, indent=2).encode("utf-8")
                pending.write_bytes(content)
                c.cycle(self.state)
                self.assertEqual(c.read(pending), valid)
                self.assertEqual(c.read(binding)["checkpoint"], str(folder))
                backups = list((self.state / "queue-corruption").glob("*.bin"))
                self.assertIn(content, [backup.read_bytes() for backup in backups])
                self.assertEqual(c.read(self.state / "worker-status.json")["errors"], [])

    def test_normal_stale_queue_update_does_not_create_corruption_backup(self):
        binding = self.bind()
        first = c.save(binding, self.state)
        pending = self.state / "pending" / (binding.stem + ".json")
        previous = c.read(pending)
        previous["result"] = "already_attempted"
        c.write(pending, previous)
        with self.transcript.open("a") as stream:
            stream.write('{"type":"normal_new_data"}\n')
        second = c.save(binding, self.state)
        self.assertNotEqual(first, second)
        self.assertEqual(c.read(pending)["checkpoint"], str(second))
        self.assertFalse((self.state / "queue-corruption").exists())

    def test_malformed_object_backup_failure_keeps_original_until_recovery(self):
        binding = self.bind()
        folder = c.save(binding, self.state)
        pending = self.state / "pending" / (binding.stem + ".json")
        original = b'{"binding":null,"checkpoint":123}'
        pending.write_bytes(original)
        original_replace = c.os.replace
        def failed_backup(source, destination):
            if Path(destination).parent == self.state / "queue-corruption":
                raise OSError("Backup publication unavailable")
            return original_replace(source, destination)
        with patch("continuity.os.replace", side_effect=failed_backup):
            c.cycle(self.state)
        self.assertEqual(pending.read_bytes(), original)
        self.assertTrue(c.read(self.state / "worker-status.json")["errors"])
        c.cycle(self.state)
        self.assertEqual(c.read(pending), {"binding": str(binding), "checkpoint": str(folder)})
        self.assertEqual(c.read(self.state / "worker-status.json")["errors"], [])

    def test_malformed_object_repair_preserves_submission_history(self):
        export = self.export()
        c.approve_export(self.project, export, "zai", self.state, allow_future_edits=True)
        binding = self.bind()
        folder = c.save(binding, self.state)
        pending = self.state / "pending" / (binding.stem + ".json")
        for status in ("failed", "attempting", "draft_created"):
            with self.subTest(status=status):
                data = c.read(export)
                data["goal"] = status
                c.write(export, data)
                if status == "draft_created":
                    with patch("recovery.summarize", side_effect=self.successful_export_summary):
                        c.process_summary(pending, self.state)
                digest = c.key(c.clean_export(export))
                marker = self.state / "summary-results" / (c.key(str(self.project) + digest) + ".json")
                if status != "draft_created":
                    c.write(marker, {"status": status, "checkpoint": str(folder)})
                marker_before = marker.read_bytes()
                pending.write_bytes(b"{}")
                with patch("recovery.summarize", side_effect=AssertionError("No duplicate submission")):
                    c.cycle(self.state)
                    c.cycle(self.state)
                self.assertEqual(marker.read_bytes(), marker_before)
                expected = "draft_reused_same_export" if status == "draft_created" else "already_attempted"
                self.assertEqual(c.read(pending)["result"], expected)
                self.assertIn(b"{}", [backup.read_bytes() for backup in (self.state / "queue-corruption").glob("*.bin")])

    def test_fresh_process_repairs_malformed_queue_object_and_preserves_bytes(self):
        binding = self.bind()
        folder = c.save(binding, self.state)
        pending = self.state / "pending" / (binding.stem + ".json")
        pending.write_bytes(b"{}")
        result = subprocess.run([sys.executable, c.__file__, "watch", "--state", str(self.state), "--once"],
                                capture_output=True, timeout=20, **c.recovery.hidden_process())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(c.read(pending), {"binding": str(binding), "checkpoint": str(folder)})
        self.assertEqual([backup.read_bytes() for backup in (self.state / "queue-corruption").glob("*.bin")], [b"{}"])

    def test_backup_failure_defers_summary_even_with_valid_queue_pointers(self):
        export = self.export()
        c.approve_export(self.project, export, "zai", self.state)
        binding = self.bind()
        folder = c.save(binding, self.state)
        pending = self.state / "pending" / (binding.stem + ".json")
        original = json.dumps({"binding": str(binding), "checkpoint": str(folder), "result": {}}).encode()
        pending.write_bytes(original)
        original_replace = c.os.replace
        def failed_backup(source, destination):
            if Path(destination).parent == self.state / "queue-corruption":
                raise OSError("Backup publication unavailable")
            return original_replace(source, destination)
        with patch("continuity.os.replace", side_effect=failed_backup), \
                patch("recovery.summarize", side_effect=AssertionError("Do not bypass failed backup")):
            c.cycle(self.state)
        self.assertEqual(pending.read_bytes(), original)
        self.assertTrue(c.read(self.state / "worker-status.json")["errors"])
        with patch("recovery.summarize", side_effect=self.successful_export_summary) as helper:
            c.cycle(self.state)
            c.cycle(self.state)
            self.assertEqual(helper.call_count, 1)
        self.assertEqual(c.read(self.state / "worker-status.json")["errors"], [])


    def test_hook_failure_leaves_one_line_log_beside_state(self):
        state = self.base / "AgentContinuity"
        with patch("recovery.default_state", return_value=state):
            c.log_hook_failure(PermissionError("secret path detail"))
            c.log_hook_failure(ValueError("payload detail"))
        log = self.base / "AgentContinuity-hook-errors.log"
        lines = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("PermissionError", lines[0])
        self.assertIn("ValueError", lines[1])
        self.assertNotIn("secret", log.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
