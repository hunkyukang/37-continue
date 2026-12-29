import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import continuity
import usage


class UsageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.state = self.base / "state"
        self.path = self.base / "rollout.jsonl"
        self.payload = dict(session_id="s", cwd=str(self.base / "project"),
                            context_window=dict(used_percentage=12.5, total_input_tokens=10,
                                                context_window_size=20),
                            rate_limits=dict(five_hour=dict(used_percentage=0, resets_at=123),
                                             seven_day=dict(used_percentage=95, resets_at=456)))
        self.record = usage.parse_claude_statusline(self.payload, {})

    def test_claude(self):
        record = usage.parse_claude_statusline(self.payload, {"ANTHROPIC_BASE_URL": "https://api.anthropic.com/"})
        self.assertEqual((record["session"], record["project"]), ("s", self.payload["cwd"]))
        self.assertEqual(record["context_percent"], 12.5)
        self.assertEqual(record["quota_windows"], {"five_hour": dict(used_percent=0, resets_at=123),
                                                   "seven_day": dict(used_percent=95, resets_at=456)})
        del self.payload["context_window"]["used_percentage"]
        self.payload["workspace"] = {"current_dir": self.payload.pop("cwd")}
        fallback = usage.parse_claude_statusline(self.payload, {})
        self.assertEqual(fallback["project"], record["project"])
        self.assertEqual(fallback["context_percent"], 50)

    def test_claude_malformed(self):
        for payload in (None, [], {"session_id": [], "cwd": 3, "workspace": False,
                                  "context_window": {"used_percentage": True, "context_window_size": 0},
                                  "rate_limits": {"five_hour": [], "seven_day": {"used_percentage": "5"}}}):
            record = usage.parse_claude_statusline(payload, {})
            for field in ("session", "project", "context_percent"):
                self.assertIsNone(record[field])
            self.assertIsNone(usage.quota_percent(record))
        self.payload["rate_limits"]["five_hour"]["resets_at"] = {}
        record = usage.parse_claude_statusline(self.payload, {})
        self.assertEqual(record["quota_windows"]["five_hour"], dict(used_percent=0, resets_at=None))

    def test_glm_env(self):
        for url in ("https://proxy.example", "https://api.anthropic.com.example", "http://["):
            record = usage.parse_claude_statusline(self.payload, {"ANTHROPIC_BASE_URL": url})
            self.assertEqual(record, {"disabled": True, "session": "s"})

    def test_glm_model(self):
        for model in ({"id": "vendor/GLM-5"}, {"display_name": "Glm"}, "glm"):
            self.assertEqual(usage.parse_claude_statusline(dict(self.payload, model=model), {}), {"disabled": True, "session": "s"})

    def test_codex_latest(self):
        info = dict(last_token_usage=dict(input_tokens=31, output_tokens=9, total_tokens=90),
                    model_context_window=200)
        limits = dict(primary=dict(used_percent=12, window_minutes=300, resets_at=1234),
                      secondary=dict(used_percent=43, window_minutes=10080, resets_at=5678))
        events = [dict(type="session_meta", payload=dict(id="x", cwd="/project")),
                  dict(type="token_count", info={}),
                  dict(type="event_msg", payload=dict(type="token_count", info=info, rate_limits=limits)),
                  dict(type="event_msg", payload=[])]
        self.path.write_bytes(b"\n".join(json.dumps(e).encode() for e in events) + b'\n\xff\nnull\n{"type":')
        record = usage.parse_codex_transcript(self.path)
        self.assertEqual((record["session"], record["project"]), ("x", "/project"))
        self.assertEqual(record["context_percent"], 20)
        self.assertEqual(record["quota_windows"], limits)

    def test_codex_total_and_tail_bound(self):
        info = dict(last_token_usage=dict(total_tokens=5), model_context_window=20,
                    rate_limits=dict(primary=dict(used_percent=55)))
        line = json.dumps(dict(type="token_count", info=info)).encode()
        self.path.write_bytes(line + b"\n" + b"x" * usage.TAIL_BYTES)
        self.assertIsNone(usage.parse_codex_transcript(self.path)["context_percent"])
        with self.path.open("ab") as stream:
            stream.write(b"\n" + line)
        record = usage.parse_codex_transcript(self.path)
        self.assertEqual(record["context_percent"], 25)
        self.assertEqual(usage.quota_percent(record), 55)
        self.path.write_bytes(b"prefix\n" + (line + b"\n").ljust(usage.TAIL_BYTES, b"x"))
        self.assertEqual(usage.parse_codex_transcript(self.path)["context_percent"], 25)

    def test_codex_missing_and_malformed(self):
        for data in (None, b'[]\nbad', b'{"type":"token_count","info":false,"rate_limits":[1]}',
                     b'{"payload":{"type":"token_count","info":{"last_token_usage":[]}}}'):
            if data is not None:
                self.path.write_bytes(data)
            record = usage.parse_codex_transcript(self.path)
            self.assertIsNone(record["context_percent"])
            self.assertIsNone(record["quota_windows"]["primary"]["resets_at"])
            self.assertIsNone(usage.quota_percent(record))

    def test_record_and_prune(self):
        directory = self.state / "usage"
        nested = directory / "dir.json" / "inside.json"
        nested.parent.mkdir(parents=True)
        nested.touch()
        other = directory / "old.txt"
        other.touch()
        paths = []
        for i in range(52):
            path = usage.record_usage(self.state, dict(self.record, session=str(i)))
            self.assertEqual(path, directory / (continuity.key(str(i)) + ".json"))
            os.utime(path, (1000000000 + i, 1000000000 + i))
            paths.append(path)
        self.assertEqual(set(directory.iterdir()), {*paths[2:], nested.parent, other})
        self.assertTrue(nested.exists())
        saved = continuity.read(paths[-1])
        self.assertGreater(saved.pop("updated_at"), 0)
        self.assertEqual(saved, dict(self.record, session="51"))
        with patch.object(Path, "unlink", side_effect=PermissionError):
            self.assertTrue(usage.record_usage(self.state, self.record).exists())

    def test_link_safety(self):
        directory = self.state / "usage"
        directory.mkdir(parents=True)
        target = self.base / "outside"
        target.write_bytes(b"safe")
        link = directory / (continuity.key("s") + ".json")
        try:
            link.symlink_to(target)
        except OSError:
            self.skipTest("Symlink creation unavailable")
        with self.assertRaises(ValueError):
            usage.record_usage(self.state, self.record)
        for i in range(51):
            (directory / f"{i}.json").touch()
        usage.record_usage(self.state, dict(self.record, session="other"))
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_bytes(), b"safe")
        self.assertEqual(continuity.status(self.state)["usage_records"], 50)

    def test_thresholds(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(usage.thresholds(), dict(context_threshold_percent=80, quota_threshold_percent=90))
            os.environ["CONTINUE_QUOTA_THRESHOLD_PERCENT"] = "100"
            for value in ("0", "-1", "101", "nan", "inf", "", "bad"):
                os.environ["CONTINUE_CONTEXT_THRESHOLD_PERCENT"] = value
                self.assertEqual(usage.thresholds(), dict(context_threshold_percent=None, quota_threshold_percent=100))
            os.environ.update(CONTINUE_QUOTA_THRESHOLD_PERCENT="bad", CONTINUE_CONTEXT_THRESHOLD_PERCENT="82.5")
            self.assertEqual(usage.thresholds(), dict(context_threshold_percent=82.5, quota_threshold_percent=None))

    def test_antigravity_buckets_and_context(self):
        payload = dict(self.payload, quota={
            "daily": dict(remaining_fraction=0.1, reset_time="1970-01-01T01:01:00+01:00"),
            "full": dict(remaining_fraction=1, reset_time="bad"),
            "disabled": dict(disabled=True, remaining_fraction=0),
            "amount": dict(remaining_amount=2)})
        record = usage.parse_antigravity_statusline(payload)
        self.assertEqual(record, dict(provider="antigravity", source="antigravity_statusline",
                                     project=payload["cwd"], session="s", context_percent=12.5,
                                     quota_windows={"daily": dict(used_percent=90, resets_at=60),
                                                    "full": dict(used_percent=0, resets_at=None)}))
        del payload["context_window"]["used_percentage"]
        self.assertEqual(usage.parse_antigravity_statusline(payload)["context_percent"], 50)

    def test_antigravity_bucket_ids(self):
        valid = ("0", "Az_-" * 16)
        invalid = (None, 1, "", "a" * 65, "a b", "a/b", "a.b", "a\n", "한")
        quota = {name: dict(remaining_fraction=0) for name in valid + invalid}
        record = usage.parse_antigravity_statusline(dict(quota=quota))
        self.assertEqual(set(record["quota_windows"]), set(valid))

    def test_antigravity_used_percent_rounding(self):
        for remaining, expected in ((0.55, 45.0), (0.123456784, 87.654322)):
            record = usage.parse_antigravity_statusline(dict(quota={"day": dict(remaining_fraction=remaining)}))
            self.assertEqual(record["quota_windows"]["day"]["used_percent"], expected)

    def test_antigravity_malformed(self):
        for value in (None, True, [], {}, "0", -1, 101, float("nan"), float("inf")):
            record = usage.parse_antigravity_statusline(dict(
                context_window=dict(used_percentage=value), quota={"bad": dict(remaining_fraction=value),
                                                                  "other": [], "large": dict(remaining_fraction=1.1)}))
            self.assertIsNone(record["context_percent"])
            self.assertEqual(record["quota_windows"], {})
            self.assertIsNone(usage.parse_antigravity_statusline(value)["session"])

    def test_antigravity_statusline(self):
        payload = dict(session_id="cli", conversation_id="s", cwd=str(self.base), email="secret@example.org",
                       context_window=dict(used_percentage=80),
                       quota={"hour": dict(remaining_fraction=0, reset_time="1970-01-01T00:01:00Z",
                                           extra="secret"),
                              "secret@example.org": dict(remaining_fraction=0)})
        line = self.statusline(json.dumps(payload).encode(), "--provider", "antigravity")
        self.assertEqual(line, b"context 80% | quota 100%")
        state = self.base / "AgentContinuity"
        record = usage.fresh_statusline_usage(state, "s", "antigravity")
        self.assertEqual(record["quota_windows"]["hour"]["resets_at"], 60)
        self.assertNotIn("secret", json.dumps(record))
        self.assertEqual(usage.fresh_statusline_usage(state, "cli", "antigravity")["context_percent"], 80)
        self.assertIsNone(usage.fresh_claude_usage(state, "s"))

    def statusline(self, data, *args):
        env = dict(os.environ, HOME=str(self.base), USERPROFILE=str(self.base),
                   XDG_STATE_HOME=str(self.base), LOCALAPPDATA=str(self.base))
        env.pop("ANTHROPIC_BASE_URL", None)
        result = subprocess.run([sys.executable, str(Path(__file__).with_name("statusline.py")), *args],
                                input=data, capture_output=True, env=env, check=True)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        return result.stdout.strip()

    def test_closed_stdout_pipe(self):
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as output:
            result = subprocess.run([sys.executable, str(Path(__file__).with_name("statusline.py"))],
                                    input=b"{}", stdout=output, stderr=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_statusline(self):
        state = self.base / "AgentContinuity"
        for data in (b"garbage", b"\xff", b" " * (1024 * 1024) + json.dumps(self.payload).encode()):
            self.assertIn(b"unknown", self.statusline(data))
        self.assertEqual(self.statusline(b'{"model":"GLM"}'), b"disabled")
        self.assertFalse(state.exists())
        self.assertEqual(self.statusline(json.dumps(self.payload).encode()), b"context 12.5% | quota 95%")
        self.assertEqual(continuity.status(state)["usage_records"], 1)

    def test_glm_replaces_usage_before_stop(self):
        state = self.base / "AgentContinuity"
        project = Path(self.payload["cwd"])
        project.mkdir()
        self.path.write_text(json.dumps(dict(sessionId="s", cwd=str(project))) + "\n")
        self.statusline(json.dumps(self.payload).encode())
        self.assertEqual(usage.quota_percent(usage.fresh_claude_usage(state, "s")), 95)
        self.assertEqual(self.statusline(json.dumps(dict(self.payload, model="GLM")).encode()), b"disabled")
        saved = continuity.read(state / "usage" / (continuity.key("s") + ".json"))
        self.assertGreater(saved.pop("updated_at"), 0)
        self.assertEqual(saved, dict(disabled=True, session="s", provider="excluded"))
        self.assertIsNone(usage.fresh_claude_usage(state, "s"))
        self.assertIsNone(continuity.status(state)["usage_updated_at"])
        payload = dict(hook_event_name="Stop", session_id="s", cwd=str(project), transcript_path=str(self.path))
        with patch.dict(os.environ, ANTHROPIC_BASE_URL="", CONTINUE_QUOTA_THRESHOLD_PERCENT="90"), \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            continuity.hook(payload, "unknown", state)
        self.assertEqual(output.getvalue(), "")
        self.assertFalse((state / "handoff").exists())

    def test_status_read_only(self):
        self.assertEqual(continuity.status(self.state)["usage_records"], 0)
        self.assertFalse(self.state.exists())
        with patch("usage.time.time", side_effect=[200, 100, 300]):
            path = usage.record_usage(self.state, self.record)
            usage.record_usage(self.state, dict(self.record, session="older", context_percent=0))
            usage.record_usage(self.state, dict(session="excluded", disabled=True))
        (path.parent / "broken.json").write_bytes(b"{")
        (path.parent / "invalid.json").write_bytes(b'{"updated_at":[]}')
        continuity.write(path.parent / "bad-percent.json", dict(self.record, context_percent=[], updated_at=300))
        before = {p: p.read_bytes() for p in path.parent.iterdir()}
        report = continuity.status(self.state)
        self.assertEqual(report["usage_records"], 6)
        self.assertEqual((report["usage_updated_at"], report["usage_provider"]), (200, "anthropic"))
        self.assertEqual((report["context_percent"], report["quota_percent"]), (12.5, 95))
        for field, value in usage.thresholds().items():
            self.assertEqual(report[field], value)
        self.assertEqual(before, {p: p.read_bytes() for p in path.parent.iterdir()})


COMPLETE_NOTES = """## Goal
ship it
## Current state
working
## Done (with evidence)
tests passed
## Failed attempts
none
## Decisions (with rationale)
chose A because B
## Rejected alternatives (with rationale)
rejected C because D
## Assumptions and constraints
none
## Acceptance criteria
tests pass
## Unresolved
none
## Next steps
continue
"""


class HandoffTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.project = base / "project"
        self.project.mkdir()
        self.notes = self.project / "SESSION.md"
        self.state = base / "state"
        self.handoff = self.state / "handoff" / (continuity.key("s") + ".json")
        self.transcript = base / "session.jsonl"
        self.transcript.write_text(json.dumps(dict(sessionId="s", cwd=str(self.project))) + "\n")
        self.record = usage.parse_claude_statusline(dict(session_id="s", cwd=str(self.project),
            context_window=dict(used_percentage=80), rate_limits=dict(five_hour=dict(used_percentage=30))), {})
        env = patch.dict(os.environ, ANTHROPIC_BASE_URL="", CONTINUE_CONTEXT_THRESHOLD_PERCENT="80",
                         CONTINUE_QUOTA_THRESHOLD_PERCENT="90")
        env.start()
        self.addCleanup(env.stop)

    def evaluate(self, active=False, **changes):
        return usage.evaluate_handoff(self.state, dict(self.record, **changes), self.project, active)

    def hook(self, provider="unknown", event="Stop", **changes):
        payload = dict(hook_event_name=event, cwd=str(self.project), session_id="s",
                       transcript_path=str(self.transcript), **changes)
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            continuity.hook(payload, provider, self.state)
        return json.loads(output.getvalue()) if output.getvalue() else None

    def test_context_once_then_ready_once(self):
        self.assertEqual(self.evaluate(context_percent=79)["action"], "none")
        self.assertEqual(self.evaluate(active=True)["action"], "none")
        self.assertFalse(self.handoff.exists())
        self.notes.write_bytes(b"before")
        result = self.evaluate()
        self.assertEqual(result["action"], "block")
        self.assertIn("context 80%", result["reason"])
        self.assertIn("SESSION.md", result["reason"])
        self.assertIn("Rejected alternatives (with rationale)", result["reason"])
        self.assertIn("relitigate settled", result["reason"])
        before = continuity.read(self.handoff)
        self.assertEqual(before["session_md_sha256"], hashlib.sha256(b"before").hexdigest())
        self.assertEqual(before["phase"], "instructed")
        self.assertFalse(before["notified"])
        self.assertEqual(self.evaluate()["action"], "none")
        self.notes.write_text(COMPLETE_NOTES)
        self.assertEqual(self.evaluate(active=True)["action"], "ready")
        self.assertEqual(self.evaluate()["action"], "none")
        after = continuity.read(self.handoff)
        self.assertEqual(after, dict(before, phase="ready", notified=True, ready_at=after["ready_at"]))
        self.assertGreater(after["ready_at"], 0)

    def test_incomplete_notes_reminded_once_then_ready_when_complete(self):
        self.assertEqual(self.evaluate()["action"], "block")
        self.notes.write_text("## Current state\nonly state, no rationale\n")
        result = self.evaluate()
        self.assertEqual(result["action"], "block")
        self.assertIn("Decisions (with rationale)", result["reason"])
        self.assertIn("Rejected alternatives (with rationale)", result["reason"])
        self.assertEqual(self.evaluate()["action"], "none")
        self.notes.write_text(COMPLETE_NOTES)
        self.assertEqual(self.evaluate()["action"], "ready")

    def test_quota_precedence_and_disabled_threshold(self):
        windows = dict(primary=dict(used_percent=95))
        self.assertIn("quota 95%", self.evaluate(quota_windows=windows)["reason"])
        self.assertEqual(continuity.read(self.handoff)["reason"], "quota")
        os.environ["CONTINUE_QUOTA_THRESHOLD_PERCENT"] = "0"
        self.assertEqual(self.evaluate(session="other", quota_windows=windows, context_percent=20)["action"], "none")

    def test_rearm_both_phases(self):
        for ready in (False, True):
            self.assertEqual(self.evaluate()["action"], "block")
            if ready:
                self.notes.write_text(COMPLETE_NOTES)
                self.assertEqual(self.evaluate()["action"], "ready")
            for context, quota in ((70, 30), (69, 80), (None, 30), (69, None)):
                self.assertEqual(self.evaluate(context_percent=context,
                    quota_windows=dict(primary=dict(used_percent=quota)))["action"], "none")
                self.assertTrue(self.handoff.exists())
            self.assertEqual(self.evaluate(context_percent=69)["action"], "none")
            self.assertFalse(self.handoff.exists())
        self.assertEqual(self.evaluate()["action"], "block")

    def test_malformed(self):
        for record in (None, [], {}, dict(self.record, context_percent=True),
                       dict(self.record, quota_windows={"bad": []}), dict(self.record, session=[])):
            self.assertEqual(usage.evaluate_handoff(self.state, record, self.project), {"action": "none"})
        self.handoff.parent.mkdir(parents=True)
        for data in (b"{", b"[]", b'{"phase":"instructed"}'):
            self.handoff.write_bytes(data)
            self.assertEqual(self.evaluate()["action"], "none")
            self.assertEqual(self.handoff.read_bytes(), data)

    def test_status_and_pruning(self):
        self.assertIsNone(continuity.status(self.state)["handoff_phase"])
        self.assertFalse(self.state.exists())
        self.handoff.parent.mkdir(parents=True)
        for i in range(50):
            path = self.handoff.parent / f"{i}.json"
            path.write_bytes(b"{")
            os.utime(path, (100 + i, 100 + i))
        with patch("usage.time.time", side_effect=[100, 200, 300]):
            self.evaluate()
            self.evaluate(session="other", quota_windows=dict(primary=dict(used_percent=90)))
            self.notes.write_text(COMPLETE_NOTES)
            self.evaluate()
        before = {p: p.read_bytes() for p in self.handoff.parent.iterdir()}
        report = continuity.status(self.state)
        self.assertEqual(report["handoff_records"], 50)
        self.assertEqual((report["handoff_phase"], report["handoff_reason"]), ("ready", "context"))
        self.assertEqual(before, {p: p.read_bytes() for p in self.handoff.parent.iterdir()})

    def test_claude_hook(self):
        self.assertIsNone(self.hook())
        with patch("usage.time.time", return_value=1):
            usage.record_usage(self.state, self.record)
        self.assertIsNone(self.hook())
        usage.record_usage(self.state, self.record)
        self.assertIsNone(self.hook(stop_hook_active=True))
        self.assertEqual(self.hook()["decision"], "block")
        self.assertIsNone(continuity.read(self.handoff)["session_md_sha256"])
        self.notes.write_text(COMPLETE_NOTES)
        self.assertIn("clear-ready", self.hook(stop_hook_active=True)["systemMessage"])
        self.assertIsNone(self.hook())

    def test_excluded_hooks(self):
        usage.record_usage(self.state, self.record)
        self.assertIsNone(self.hook(model={"id": "GLM-5"}))
        with patch.dict(os.environ, ANTHROPIC_BASE_URL="https://api.z.ai"):
            self.assertIsNone(self.hook())
        self.assertIsNone(self.hook("zai"))
        self.assertFalse(self.handoff.exists())

    def test_codex_hook(self):
        with self.transcript.open("a") as stream:
            stream.write(json.dumps(dict(type="token_count", info=dict(total_tokens=85, model_context_window=100))))
        for event in ("PreCompact", "StopFailure"):
            self.assertIsNone(self.hook("openai", event))
            self.assertEqual(continuity.status(self.state)["context_percent"], 85)
            self.assertFalse(self.handoff.exists())
        self.assertEqual(self.hook("openai")["decision"], "block")
        self.assertEqual(continuity.read(self.handoff)["provider"], "openai")

    def test_checkpoint_survives_corrupt_handoff(self):
        usage.record_usage(self.state, self.record)
        self.handoff.parent.mkdir()
        self.handoff.write_bytes(b"{")
        self.assertIsNone(self.hook())
        self.assertTrue((continuity.latest(self.project, self.state) / "SESSION.md").is_file())
        with patch("usage.parse_codex_transcript", side_effect=RuntimeError):
            self.assertIsNone(self.hook("openai", "StopFailure"))
        self.assertEqual(continuity.status(self.state)["checkpoints"], 2)

    def test_bounded_session_hash(self):
        prefix = b"x" * (1024 * 1024)
        self.notes.write_bytes(prefix + b"first")
        self.assertEqual(self.evaluate()["action"], "block")
        self.assertEqual(continuity.read(self.handoff)["session_md_sha256"], hashlib.sha256(prefix).hexdigest())
        self.notes.write_bytes(prefix + b"second")
        self.assertEqual(self.evaluate()["action"], "none")

    def test_linked_notes_and_state(self):
        try:
            self.notes.symlink_to(self.transcript)
        except OSError:
            self.skipTest("Symlink creation unavailable")
        self.assertEqual(self.evaluate()["action"], "block")
        self.assertIsNone(continuity.read(self.handoff)["session_md_sha256"])
        self.handoff.unlink()
        original = self.transcript.read_bytes()
        self.handoff.symlink_to(self.transcript)
        self.assertEqual(self.evaluate()["action"], "none")
        self.assertEqual(continuity.status(self.state)["handoff_records"], 0)
        self.assertTrue(self.handoff.is_symlink())
        self.assertEqual(self.transcript.read_bytes(), original)
