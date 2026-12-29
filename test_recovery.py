import json
import io
from pathlib import Path, PurePosixPath
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import recovery
import summary_bridge


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.project = self.root / "project with spaces 한글"
        self.project.mkdir()
        self.state = self.root / "local-state"
        self.reviewed = self.root / "reviewed.txt"
        self.reviewed.write_text("Synthetic reviewed project notes", encoding="utf-8")

    def transcript(self, project=None):
        path = self.root / "rollout.jsonl"
        path.write_text(json.dumps({"type": "session_meta", "payload": {"cwd": str(project or self.project), "id": "test"}}) + '\n{"partial":', encoding="utf-8")
        return path

    @unittest.skipUnless(sys.platform == "win32", "Windows 8.3 names")
    def test_unlinked_expands_short_path_with_missing_tail(self):
        import ctypes
        from ctypes import wintypes

        shorten = ctypes.WinDLL("kernel32").GetShortPathNameW
        shorten.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
        shorten.restype = wintypes.DWORD
        buffer = ctypes.create_unicode_buffer(32768)
        length = shorten(str(self.project), buffer, len(buffer))
        if not 0 < length < len(buffer) or Path(buffer.value) == self.project:
            self.skipTest("No distinct 8.3 path available")
        short = Path(buffer.value)
        self.assertEqual(recovery.unlinked(short), self.project)
        tail = Path("missing") / "new.json"
        self.assertEqual(recovery.unlinked(short / tail), self.project / tail)

    @unittest.skipUnless(sys.platform == "win32", "Windows junctions")
    def test_unlinked_rejects_junction_and_redirected_descendants(self):
        (self.root / "target").mkdir()
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", "alias", "target"],
                       cwd=self.root, check=True, capture_output=True)
        alias = self.root / "alias"
        (self.root / "target" / "child").mkdir()
        for path in (alias, alias / "child", alias / "child" / "missing"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                recovery.unlinked(path)

    def test_private_mkdir_concurrent_nested_creation(self):
        target = self.state / "nested"
        mkdir = Path.mkdir

        def competing_mkdir(path, **kwargs):
            if path == self.state:
                mkdir(self.state, mode=0o700)
                mkdir(target, mode=0o700)
            mkdir(path, **kwargs)

        with patch.object(Path, "mkdir", competing_mkdir):
            self.assertEqual(recovery.private_mkdir(target), target)
        self.assertTrue(target.is_dir())

    def test_private_mkdir_rejects_existing_and_racing_files(self):
        with self.assertRaises(NotADirectoryError):
            recovery.private_mkdir(self.reviewed)
        mkdir = Path.mkdir

        def competing_file(path, **kwargs):
            path.touch()
            mkdir(path, **kwargs)

        with patch.object(Path, "mkdir", competing_file), self.assertRaises(FileExistsError):
            recovery.private_mkdir(self.state)

    @unittest.skipUnless(recovery.os.name == "posix", "POSIX permissions and symlinks")
    def test_private_mkdir_only_accepts_preexisting_directory_links(self):
        self.project.chmod(0o755)
        mkdir = Path.mkdir

        def competing_link(path, **kwargs):
            path.symlink_to(self.project)
            mkdir(path, **kwargs)

        target = self.state / "nested"
        with patch.object(Path, "mkdir", competing_link), self.assertRaises(FileExistsError):
            recovery.private_mkdir(target)
        self.assertFalse(target.exists())
        recovery.private_mkdir(target)
        self.assertTrue(self.state.is_symlink())
        self.assertEqual(self.project.stat().st_mode & 0o777, 0o755)
        self.assertEqual(target.stat().st_mode & 0o777, 0o700)

    def test_invalid_cwd_skipped_and_non_string_session_normalized(self):
        logs = self.root / ".codex" / "sessions"
        logs.mkdir(parents=True)
        path = logs / "rollout-test.jsonl"
        invalid = [{"cwd": ""}, {"type": "session_meta", "payload": {"cwd": [1]}}]
        valid = json.dumps({"cwd": str(self.project), "sessionId": 42})
        path.write_text("".join(json.dumps(obj) + "\n" for obj in invalid) + valid, encoding="utf-8")
        info = recovery.metadata(path)
        self.assertEqual(info["session"], "unknown")
        self.assertEqual(recovery.discover(self.root), [info])
        self.assertEqual(recovery.transcript_snapshot(path, self.project), (valid, []))
        with self.assertRaisesRegex(ValueError, "session does not match"):
            recovery.transcript_snapshot(path, self.project, expected_session=42)

    def test_invalid_cwd_after_verification_discards_tail(self):
        path = self.root / "mixed.jsonl"
        valid = json.dumps({"cwd": str(self.project)})
        for record in ({"cwd": 42}, {"type": "session_meta", "payload": {"cwd": [1]}}):
            with self.subTest(record=record):
                path.write_text(valid + "\n" + json.dumps(record), encoding="utf-8")
                tail, warnings = recovery.transcript_snapshot(path, self.project)
                self.assertIsNone(tail)
                self.assertTrue(warnings)

    @unittest.skipIf(recovery.os.name == "nt", "XDG state")
    def test_relative_xdg_state_home_is_ignored(self):
        with patch.object(Path, "home", return_value=self.root), \
                patch.dict(recovery.os.environ, XDG_STATE_HOME="relative"):
            self.assertEqual(recovery.default_state(), self.root / ".local/state/AgentContinuity")

    def test_windows_invalid_localappdata_uses_home(self):
        with patch("recovery.os") as windows, patch.object(Path, "home", return_value=self.root):
            windows.name = "nt"
            for value in ("", "relative"):
                windows.environ = {"LOCALAPPDATA": value}
                self.assertEqual(recovery.default_state(), self.root / "AgentContinuity")

    def test_summary_preserves_metadata_changes_during_helper(self):
        path = self.root / "metadata.json"
        path.write_text('{"model_status": "not_requested"}', encoding="utf-8")

        def run_helper(*args, **kwargs):
            data = json.loads(path.read_text(encoding="utf-8"))
            data["revision"] = 2
            path.write_text(json.dumps(data), encoding="utf-8")
            return subprocess.CompletedProcess([], 0, "draft", "")

        with patch("recovery.subprocess.run", side_effect=run_helper):
            recovery.summarize(self.root, "fake.py", self.reviewed)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")),
                         {"revision": 2, "model_status": "draft_created"})

    def test_summary_requires_valid_metadata_before_helper(self):
        path = self.root / "metadata.json"
        for content in (None, "{", "[]"):
            with self.subTest(content=content), patch("recovery.subprocess.run") as run:
                if content is not None:
                    path.write_text(content, encoding="utf-8")
                with self.assertRaises((FileNotFoundError, ValueError)):
                    recovery.summarize(self.root, "fake.py", self.reviewed)
                run.assert_not_called()

    @unittest.skipUnless(recovery.os.name == "posix", "POSIX symlinks")
    def test_summary_rejects_linked_metadata_before_helper(self):
        self.reviewed.write_text("{}", encoding="utf-8")
        (self.root / "metadata.json").symlink_to(self.reviewed)
        with patch("recovery.subprocess.run") as run, self.assertRaises(ValueError):
            recovery.summarize(self.root, "fake.py", self.reviewed)
        run.assert_not_called()

    @unittest.skipUnless(recovery.os.name == "posix", "POSIX directory fsync")
    def test_parent_fsync_after_replace_is_best_effort(self):
        synced = []

        def sync(fd):
            synced.append(recovery.os.fstat(fd))
            if len(synced) == 2:
                self.assertEqual(self.state.read_bytes(), b"new")
                raise OSError("directory sync unsupported")

        with patch("recovery.os.fsync", side_effect=sync):
            recovery.atomic_write_bytes(self.state, b"new")
        self.assertEqual(len(synced), 2)
        self.assertTrue(recovery.os.path.samestat(synced[1], self.root.stat()))

    def test_select_zero_reports_range_error(self):
        self.state.mkdir()
        (self.state / "selection.json").write_text("[]", encoding="utf-8")
        with patch.object(sys, "argv", ["recovery.py", "--select", "0", "--state", str(self.state)]), \
                patch("sys.stderr", new_callable=io.StringIO) as errors, self.assertRaises(SystemExit):
            recovery.main()
        self.assertIn("Selection out of range", errors.getvalue())

    def test_non_git_without_model_preserves_existing_session(self):
        original = self.project / "SESSION.md"
        original.write_text("last verified notes", encoding="utf-8")
        folder = recovery.checkpoint(self.project, self.transcript(), self.state)
        self.assertEqual(original.read_text(), "last verified notes")
        self.assertEqual((folder / "SESSION.previous.md").read_text(), "last verified notes")
        self.assertTrue((folder / "transcript-tail.jsonl").exists())
        self.assertIn("not a Git repository", (folder / "git-status.txt").read_text())

    def test_wrong_project_rejected_before_writing(self):
        with self.assertRaises(ValueError):
            recovery.checkpoint(self.project, self.transcript(self.root), self.state)
        self.assertFalse(self.state.exists())

    def test_summary_bridge_rejects_non_object_payloads(self):
        for data in (None, b"[]", b"null", b"1", b'"text"', b"false"):
            request = summary_bridge.urllib.request.Request(
                "https://api.z.ai/api/anthropic/v1/messages", data=data)
            with self.subTest(data=data), self.assertRaisesRegex(ValueError, "payload"):
                summary_bridge.summary_open(request, self.fail)

    def test_summary_bridge_rejects_invalid_content(self):
        request = summary_bridge.urllib.request.Request(
            "https://api.z.ai/api/anthropic/v1/messages", data=b"{}")
        for content in ({"text": "invalid"}, {}, 1, 0, False, None):
            result = {"choices": [{"message": {"content": content}}]}
            with self.subTest(content=content), self.assertRaisesRegex(ValueError, "content"):
                summary_bridge.summary_open(request, lambda req: io.StringIO(json.dumps(result)))

    def test_summary_bridge_rejects_malformed_responses(self):
        request = summary_bridge.urllib.request.Request(
            "https://api.z.ai/api/anthropic/v1/messages", data=b"{}")
        for result in ([], {}, {"choices": {}}, {"choices": []}, {"choices": [None]},
                       {"choices": [{"message": []}]}, {"choices": [{"message": {}}], "usage": None}):
            with self.subTest(result=result), self.assertRaises(ValueError):
                summary_bridge.summary_open(request, lambda req: io.StringIO(json.dumps(result)))

    def test_summary_bridge_joins_text_parts_without_authorization(self):
        request = summary_bridge.urllib.request.Request(
            "https://api.z.ai/api/anthropic/v1/messages", data=b"{}")
        parts = [{"type": "text", "text": "first "}, {"type": "reasoning", "text": "private"},
                 {"type": "text", "text": "second"}]

        def opener(converted):
            self.assertFalse(converted.has_header("Authorization"))
            return io.StringIO(json.dumps({"choices": [{"message": {"content": parts}}]}))

        with summary_bridge.summary_open(request, opener) as response:
            self.assertEqual(json.load(response)["content"], [{"type": "text", "text": "first second"}])

    def test_summary_bridge_preserves_reviewed_content_and_omits_reasoning(self):
        content = "ONLY_REVIEWED_SYNTHETIC_FIELDS"
        request = summary_bridge.urllib.request.Request("https://api.z.ai/api/anthropic/v1/messages",
                    data=json.dumps({"model": "glm-5.3", "max_tokens": 3000,
                                     "messages": [{"role": "user", "content": content}]}).encode(),
                    headers={"Authorization": "Bearer SYNTHETIC_TEST_KEY"})
        observed = []
        def opener(converted, **options):
            observed.append(converted)
            return io.StringIO(json.dumps({"choices": [{"finish_reason": "stop", "message": {
                "content": "FINAL_DRAFT", "reasoning_content": "DO_NOT_PUBLISH_REASONING"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 2}}))
        with summary_bridge.summary_open(request, opener, timeout=5) as response:
            data = json.load(response)
        payload = json.loads(observed[0].data)
        self.assertEqual(observed[0].full_url, "https://api.z.ai/api/coding/paas/v4/chat/completions")
        self.assertEqual(observed[0].get_header("Authorization"), "Bearer SYNTHETIC_TEST_KEY")
        self.assertEqual(payload["messages"][0]["content"], content)
        self.assertEqual(payload["reasoning_effort"], "low")
        self.assertEqual(payload["max_tokens"], 3000)
        self.assertEqual(data["content"], [{"type": "text", "text": "FINAL_DRAFT"}])
        self.assertNotIn("DO_NOT_PUBLISH_REASONING", json.dumps(data))

    def test_state_inside_project_is_rejected_before_writing(self):
        for state in (self.project, self.project / '.recovery'):
            with self.subTest(state=state), self.assertRaises(ValueError):
                recovery.checkpoint(self.project, self.transcript(), state)
        self.assertEqual(list(self.project.iterdir()), [])

    def test_state_elsewhere_in_git_worktree_is_rejected(self):
        repo = self.root / 'other-repo'
        subprocess.run(['git', 'init', str(repo)], check=True, capture_output=True)
        state = repo / 'notes' / 'recovery'
        with self.assertRaises(ValueError):
            recovery.checkpoint(self.project, state=state)
        self.assertFalse(state.exists())

    def test_non_utf8_session_keeps_original_and_saves_checkpoint(self):
        original = self.project / 'SESSION.md'
        raw = '이전 작업 기록'.encode('cp949')
        original.write_bytes(raw)
        folder = recovery.checkpoint(self.project, state=self.state)
        self.assertEqual(original.read_bytes(), raw)
        self.assertTrue((folder / 'SESSION.previous.md').exists())
        self.assertTrue((folder.parent / 'latest.json').exists())
        data = json.loads((folder / 'metadata.json').read_text(encoding='utf-8'))
        self.assertTrue(data['warnings'])

    def test_unreadable_session_does_not_abort_checkpoint(self):
        original = self.project / 'SESSION.md'
        original.write_text('previous', encoding='utf-8')
        real_open = Path.open
        def unreadable(path, *args, **kwargs):
            if path == original:
                raise PermissionError('simulated locked note')
            return real_open(path, *args, **kwargs)
        with patch.object(Path, 'open', unreadable):
            folder = recovery.checkpoint(self.project, state=self.state)
        self.assertTrue((folder / 'SESSION.md').exists())
        self.assertTrue((folder.parent / 'latest.json').exists())
        self.assertFalse((folder / 'SESSION.previous.md').exists())
        self.assertIn('warnings', json.loads((folder / 'metadata.json').read_text(encoding='utf-8')))

    def test_discovery_skips_failed_stat_and_keeps_other_sessions(self):
        home = self.root / 'home'
        logs = home / '.codex' / 'sessions'
        logs.mkdir(parents=True)
        bad, good = logs / 'rollout-bad.jsonl', logs / 'rollout-good.jsonl'
        payload = self.transcript().read_bytes()
        bad.write_bytes(payload)
        good.write_bytes(payload)
        stat = Path.stat
        def unavailable(path, *args, **kwargs):
            if path == bad:
                raise FileNotFoundError('removed during discovery')
            return stat(path, *args, **kwargs)
        with patch.object(Path, 'stat', unavailable):
            found = recovery.discover(home)
        self.assertEqual([item['transcript'] for item in found], [str(good)])

    def test_invalid_utf8_helper_output_is_recorded_as_failure(self):
        folder = recovery.checkpoint(self.project, state=self.state)
        before = (folder / 'SESSION.md').read_bytes()
        helper = self.root / 'invalid-output.py'
        helper.write_text("import sys\nsys.stdout.buffer.write(b'\\xff')\n", encoding='utf-8')
        self.assertEqual(recovery.summarize(folder, helper, self.reviewed), 'invalid_encoding')
        data = json.loads((folder / 'metadata.json').read_text(encoding='utf-8'))
        self.assertEqual(data['model_status'], 'invalid_encoding')
        self.assertEqual(before, (folder / 'SESSION.md').read_bytes())
        self.assertFalse((folder / 'SESSION.ai-draft.md').exists())

    def test_checkpoint_session_write_failure_preserves_latest(self):
        previous = recovery.checkpoint(self.project, state=self.state)
        pointer = previous.parent / 'latest.json'
        before = pointer.read_bytes()
        write = recovery.atomic_write
        def fail_note(path, content):
            if Path(path).name == 'SESSION.md':
                raise OSError('simulated SESSION write failure')
            return write(path, content)
        with patch('recovery.atomic_write', side_effect=fail_note):
            with self.assertRaises(OSError):
                recovery.checkpoint(self.project, state=self.state)
        self.assertEqual(pointer.read_bytes(), before)
        self.assertTrue((previous / 'SESSION.md').exists())

    def test_empty_model_output_does_not_replace_notes(self):
        folder = recovery.checkpoint(self.project, state=self.state)
        before = (folder / "SESSION.md").read_bytes()
        with patch("recovery.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "  ", "")):
            self.assertEqual(recovery.summarize(folder, "fake.py", self.reviewed), "empty_response")
        self.assertEqual(before, (folder / "SESSION.md").read_bytes())
        self.assertFalse((folder / "SESSION.ai-draft.md").exists())

    def test_failed_model_and_timeout_keep_checkpoint(self):
        folder = recovery.checkpoint(self.project, state=self.state)
        with patch("recovery.subprocess.run", return_value=subprocess.CompletedProcess([], 1, "", "no API key")):
            self.assertEqual(recovery.summarize(folder, "fake.py", self.reviewed), "failed")
        with patch("recovery.subprocess.run", side_effect=subprocess.TimeoutExpired([], 1)):
            self.assertEqual(recovery.summarize(folder, "fake.py", self.reviewed), "failed_or_timeout")
        self.assertTrue((folder / "SESSION.md").exists())

    def test_git_status_byte_limit_and_marker(self):
        status = subprocess.CompletedProcess([], 0, "한" * 100_000, "")
        with patch("recovery.run_git", return_value=status):
            folder = recovery.checkpoint(self.project, state=self.state)
        content = (folder / "git-status.txt").read_bytes()
        self.assertLessEqual(len(content), 256 * 1024)
        self.assertTrue(content.decode("utf-8").endswith("\n[37_continue: git status truncated]\n"))

    def test_git_state_and_unique_repeated_checkpoints(self):
        subprocess.run(["git", "init", str(self.project)], check=True, capture_output=True)
        (self.project / "changed.txt").write_text("saved content")
        one = recovery.checkpoint(self.project, state=self.state)
        two = recovery.checkpoint(self.project, state=self.state)
        self.assertNotEqual(one, two)
        self.assertIn("changed.txt", (two / "git-status.txt").read_text())
        self.assertEqual(json.loads((two.parent / "latest.json").read_text(encoding="utf-8"))["checkpoint"], str(two))

    def test_model_only_receives_reviewed_export(self):
        folder = recovery.checkpoint(self.project, self.transcript(), self.state)
        (folder / "transcript-tail.jsonl").write_text("PRIVATE_RAW_LOG", encoding="utf-8")
        with patch("recovery.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "draft", "")) as run:
            self.assertEqual(recovery.summarize(folder, "fake.py", self.reviewed), "draft_created")
        self.assertNotIn("PRIVATE_RAW_LOG", run.call_args.kwargs["input"])
        self.assertIn("Synthetic reviewed", run.call_args.kwargs["input"])

    def test_select_writes_korean_path_as_utf8_on_cp1252_stdout(self):
        self.state.mkdir()
        choices = [{"project": str(self.project), "transcript": str(self.transcript())}]
        (self.state / "selection.json").write_text(json.dumps(choices), encoding="utf-8")
        output = io.BytesIO()
        argv = ["recovery.py", "--select", "1", "--state", str(self.state)]
        with io.TextIOWrapper(output, encoding="cp1252") as stdout:
            with patch.object(sys, "argv", argv), patch.object(sys, "stdout", stdout):
                recovery.main()
            stdout.flush()
            self.assertIn(f"Selected: {self.project}", output.getvalue().decode("utf-8"))

    def test_selection_uses_saved_snapshot_not_live_order(self):
        self.state.mkdir()
        transcript = self.transcript()
        (self.state / "selection.json").write_text(json.dumps([{"project": str(self.project), "transcript": str(transcript)}]), encoding="utf-8")
        with patch.object(sys, "argv", ["recovery.py", "--select", "1", "--state", str(self.state)]), patch("recovery.discover", side_effect=AssertionError("Must not rediscover")):
            recovery.main()
        self.assertEqual(len(list(self.state.glob("*/*/SESSION.md"))), 1)

    def test_list_skips_unsafe_project_without_blocking_safe_project(self):
        choices = [
            {'project': str(self.root), 'transcript': 'unsafe.jsonl'},
            {'project': str(self.project), 'transcript': str(self.transcript())},
        ]
        with patch.object(sys, 'argv', ['recovery.py', '--list', '--state', str(self.state)]), \
                patch('recovery.discover', return_value=choices), \
                patch('sys.stdout', new_callable=io.StringIO) as output, \
                patch('sys.stderr', new_callable=io.StringIO) as errors:
            recovery.main()
        saved = json.loads((self.state / 'selection.json').read_text(encoding='utf-8'))
        self.assertEqual(saved, choices[1:])
        self.assertIn('1. ' + str(self.project), output.getvalue())
        self.assertIn('Skipped', errors.getvalue())

    def test_transcript_tail_read_failure_keeps_basic_checkpoint(self):
        for failure in (FileNotFoundError, PermissionError):
            with self.subTest(failure=failure):
                transcript = self.transcript()
                open_file = Path.open
                class FailingStream(io.StringIO):
                    def __next__(self):
                        if self.tell():
                            raise failure('stream failed after metadata verification')
                        return super().__next__()
                stream = FailingStream(transcript.read_text(encoding='utf-8'))
                def fail_tail(path, *args, **kwargs):
                    if path == transcript:
                        return stream
                    return open_file(path, *args, **kwargs)
                with patch.object(Path, 'open', fail_tail):
                    folder = recovery.checkpoint(self.project, transcript, self.state)
                self.assertTrue((folder / 'SESSION.md').exists())
                self.assertFalse((folder / 'transcript-tail.jsonl').exists())
                data = json.loads((folder / 'metadata.json').read_text(encoding='utf-8'))
                self.assertTrue(data['warnings'])
                latest = json.loads((folder.parent / 'latest.json').read_text(encoding='utf-8'))
                self.assertEqual(latest['checkpoint'], str(folder))

    def test_transcript_path_replacement_cannot_mix_other_project_tail(self):
        transcript = self.transcript()
        original = transcript.read_text(encoding='utf-8') + '\nORIGINAL_PROJECT_A_TAIL\n'
        replacement = json.dumps({'type': 'session_meta', 'payload': {'cwd': str(self.root)}}) + '\nPRIVATE_PROJECT_B_TAIL\n'
        open_file = Path.open
        class RotatingSnapshot(io.StringIO):
            def __next__(stream):
                line = super().__next__()
                if stream.tell() == len(line):
                    with open_file(transcript, 'w', encoding='utf-8') as target:
                        target.write(replacement)
                return line
        opened = []
        def open_rotating(path, *args, **kwargs):
            if path == transcript:
                opened.append(path)
                if len(opened) == 1:
                    return RotatingSnapshot(original)
            return open_file(path, *args, **kwargs)
        with patch.object(Path, 'open', open_rotating):
            folder = recovery.checkpoint(self.project, transcript, self.state)
        tail = (folder / 'transcript-tail.jsonl').read_text(encoding='utf-8')
        self.assertEqual(len(opened), 1)
        self.assertIn('ORIGINAL_PROJECT_A_TAIL', tail)
        self.assertNotIn('PRIVATE_PROJECT_B_TAIL', tail)
        self.assertEqual(transcript.read_text(encoding='utf-8'), replacement)

    def test_unverified_transcript_failure_writes_nothing(self):
        transcript = self.root / 'missing.jsonl'
        with self.assertRaises(OSError):
            recovery.checkpoint(self.project, transcript, self.state)
        self.assertFalse(self.state.exists())
        transcript.write_text('{"message": "no cwd"}\n', encoding='utf-8')
        with self.assertRaises(ValueError):
            recovery.checkpoint(self.project, transcript, self.state)
        self.assertFalse(self.state.exists())

    def test_failed_atomic_publication_preserves_previous_pointer(self):
        folder = recovery.checkpoint(self.project, state=self.state)
        pointer = folder.parent / "latest.json"
        before = pointer.read_bytes()
        with patch("recovery.os.replace", side_effect=OSError("simulated disk error")):
            with self.assertRaises(OSError):
                recovery.atomic_write(pointer, "replacement")
        self.assertEqual(pointer.read_bytes(), before)

    @unittest.skipUnless(sys.platform == "win32", "PowerShell hook integration")
    def test_legacy_hook_entry_saves_correct_project_without_model(self):
        import os
        wrapper = Path(recovery.__file__).parent / "codex-handoff.ps1"
        if not wrapper.exists():
            self.skipTest("Local legacy compatibility wrapper is not distributed")
        env = dict(os.environ, LOCALAPPDATA=str(self.state))
        proc = subprocess.run(["pwsh", "-NoProfile", "-File", str(wrapper), "-Sid", "test",
                               "-Transcript", str(self.transcript())], capture_output=True, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode(errors="replace"))
        notes = list(self.state.glob("AgentContinuity/*/*/metadata.json"))
        self.assertEqual(len(notes), 1)
        self.assertEqual(json.loads(notes[0].read_text(encoding="utf-8"))["project"], str(self.project))

    def test_real_cli_handles_unicode_spaces_and_no_api(self):
        proc = subprocess.run([sys.executable, str(Path(recovery.__file__)), "--project", str(self.project),
                               "--transcript", str(self.transcript()), "--state", str(self.state)], capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode(errors="replace"))
        self.assertEqual(len(list(self.state.glob("*/*/SESSION.md"))), 1)

    @unittest.skipUnless(recovery.os.name == "posix", "POSIX permissions")
    def test_state_directories_are_owner_only_despite_umask(self):
        old_umask = recovery.os.umask(0o002)
        try:
            folder = recovery.checkpoint(self.project, self.transcript(), self.state)
        finally:
            recovery.os.umask(old_umask)
        for directory in (self.state, folder.parent, folder):
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700, str(directory))

    @unittest.skipUnless(recovery.os.name == "posix", "POSIX symlinks")
    def test_reviewed_glm_input_symlink_is_refused(self):
        secret = self.root / "secret.txt"
        secret.write_text("SECRET", encoding="utf-8")
        link = self.root / "reviewed-link.txt"
        link.symlink_to(secret)
        with self.assertRaises(ValueError):
            recovery.read_reviewed_file(link)
        self.assertEqual(recovery.read_reviewed_file(self.reviewed),
                         "Synthetic reviewed project notes")

    def test_mixed_project_transcript_tail_is_not_copied(self):
        path = self.root / "mixed.jsonl"
        path.write_text(
            json.dumps({"type": "session_meta", "payload": {"cwd": str(self.project), "id": "test"}}) + "\n"
            + json.dumps({"type": "event", "text": "mine"}) + "\n"
            + json.dumps({"type": "session_meta", "payload": {"cwd": str(self.root), "id": "other"}}) + "\n"
            + json.dumps({"type": "event", "text": "OTHER_PROJECT_SECRET"}) + "\n", encoding="utf-8")
        folder = recovery.checkpoint(self.project, path, self.state)
        self.assertFalse((folder / "transcript-tail.jsonl").exists())
        warnings = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))["warnings"]
        self.assertTrue(any("another project" in warning for warning in warnings))

    def test_oversized_session_note_is_truncated_with_warning(self):
        (self.project / "SESSION.md").write_text("x" * 1_100_000, encoding="utf-8")
        folder = recovery.checkpoint(self.project, self.transcript(), self.state)
        self.assertEqual(len((folder / "SESSION.previous.md").read_bytes()), 1_000_000)
        warnings = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))["warnings"]
        self.assertTrue(any("exceeds 1 MB" in warning for warning in warnings))

    @unittest.skipUnless(recovery.os.name == "posix", "POSIX fsmonitor script")
    def test_git_fsmonitor_from_repo_config_is_not_executed(self):
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        marker = self.root / "FSMONITOR_RAN"
        hook = self.root / "fsmonitor.sh"
        hook.write_text("#!/bin/sh\ntouch " + str(marker) + "\n", encoding="utf-8")
        hook.chmod(0o755)
        subprocess.run(["git", "-C", str(self.project), "config", "core.fsmonitor", str(hook)],
                       check=True)
        recovery.checkpoint(self.project, self.transcript(), self.state)
        self.assertFalse(marker.exists())


    def test_windows_user_access_grants_current_sid(self):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(command)
            if command[0].endswith("whoami.exe"):
                return subprocess.CompletedProcess(
                    command, 0, stdout='"PC\\user","S-1-5-21-1-2-3-1001"\n', stderr="")
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        with patch.object(recovery.os, "name", "nt"), \
                patch.object(recovery, "unlinked", lambda path: path), \
                patch.object(recovery, "Path", PurePosixPath), \
                patch.dict(recovery.os.environ, {"SystemRoot": "C:/Windows"}), \
                patch.object(recovery.subprocess, "run", fake_run):
            self.assertIsNone(recovery.ensure_windows_user_access(self.state))
        self.assertTrue(calls[1][0].endswith("icacls.exe"))
        self.assertEqual(calls[1][1], str(self.state))
        self.assertIn("*S-1-5-21-1-2-3-1001:(OI)(CI)M", calls[1])

    def test_windows_user_access_failure_warns_not_raises(self):
        def fake_run(command, **kwargs):
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="denied")

        with patch.object(recovery.os, "name", "nt"), \
                patch.object(recovery, "unlinked", lambda path: path), \
                patch.object(recovery, "Path", PurePosixPath), \
                patch.dict(recovery.os.environ, {"SystemRoot": "C:/Windows"}), \
                patch.object(recovery.subprocess, "run", fake_run):
            self.assertIsNotNone(recovery.ensure_windows_user_access(self.state))

    def test_windows_user_access_noop_off_windows(self):
        with patch.object(recovery.os, "name", "posix"):
            self.assertIsNone(recovery.ensure_windows_user_access(self.state))


if __name__ == "__main__":
    unittest.main()
