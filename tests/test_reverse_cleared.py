"""Recover only independently identifiable AGY CLEARED steps."""
import json
import unittest
from datetime import datetime, timezone

from agy_2_codex.assets import AssetStore
from agy_2_codex.mapper import map_conversation
from agy_2_codex.reader import discover
from codex_2_agy.protobuf_wire import f_msg, f_str

try:
    from . import test_reverse_reader as fixture
except ImportError:
    import test_reverse_reader as fixture


class ClearedTests(unittest.TestCase):
    def setUp(self):
        self.source = fixture.ReverseReaderTests()
        self.addCleanup(self.source.doCleanups)
        self.source.setUp()
        self.log = self.read().transcript
        self.records = {}

    def read(self):
        return discover(self.source.home, None).conversations[fixture.CID]

    def clear(self, index, tag, body, kind, **record):
        self.source.replace_step(index, tag, body, status=5)
        ts = datetime.fromtimestamp((fixture.START + 1 + index) // 1000, timezone.utc)
        self.records[index] = dict(step_index=index, type=kind, created_at=ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                   status="DONE", **record)

    def save(self):
        # Intentionally reverse the records to exercise the step index join.
        self.log.write_text("".join(json.dumps(r) + "\n" for r in reversed(list(self.records.values()))))

    def test_recovered_user_checkpoint_and_unlogged_error(self):
        self.clear(0, 19, f_msg(3, f_str(1, "hello")), "USER_INPUT",
                   content="<USER_REQUEST>\nhello\n</USER_REQUEST>\nmetadata",
                   media=[dict(uri=self.source.output.as_uri(), mime_type="text/plain")])
        self.clear(3, 30, b"", "CHECKPOINT", content="wrapper<summary>kept</summary>tail")
        self.clear(4, 24, f_msg(3, f_str(2, "failure")), "ERROR_MESSAGE")
        del self.records[4]
        self.save()
        conv = self.read()
        user, _, _, checkpoint, error = conv.steps()
        self.assertEqual(user.text, "hello")
        self.assertEqual(user.media[0].path, self.source.output)
        self.assertEqual(checkpoint.text, "<summary>kept</summary>")
        self.assertEqual(error.text, "failure")
        self.assertEqual(error.recovery, "database_error")
        fingerprint = conv.fingerprint()
        self.records[3]["content"] = "<summary>different</summary>"
        self.save()
        self.assertNotEqual(fingerprint, self.read().fingerprint())
        self.records[3]["content"] = "no verified summary"
        self.save()
        with self.assertRaisesRegex(ValueError, "checkpoint"):
            self.read().steps()

    def test_cross_boundary_calls_must_match_original_result(self):
        self.clear(1, 20, b"", "PLANNER_RESPONSE",
                   tool_calls=[dict(name="invoke_subagent", args={})], model="original")
        self.save()
        steps = self.read().steps()
        self.assertEqual(steps[1].calls, [steps[2].call])
        self.assertEqual(steps[1].model, "original")
        self.records[1]["tool_calls"][0]["args"] = {"different": True}
        self.save()
        with self.assertRaisesRegex(ValueError, "disagree"):
            self.read().steps()
        self.records[1]["tool_calls"][0]["name"] = "different"
        self.save()
        with self.assertRaisesRegex(ValueError, "identity mismatch"):
            self.read().steps()

    def test_rejects_ambiguous_or_absent_evidence(self):
        self.clear(0, 19, f_msg(3, f_str(1, "hello")), "USER_INPUT",
                   content="<USER_REQUEST>\ndifferent\n</USER_REQUEST>\nmetadata hello")
        self.save()
        with self.assertRaisesRegex(ValueError, "user input"):
            self.read().steps()
        self.records[0]["created_at"] = "2020-01-01T00:00:00Z"
        self.save()
        with self.assertRaisesRegex(ValueError, "time"):
            self.read().steps()
        self.log.write_bytes(self.log.read_bytes() * 2)
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            self.read().steps()
        self.log.write_bytes(b"")
        # An absent transcript does not invalidate the user's original text.
        self.assertEqual(self.read().steps()[0].text, "hello")

    def test_discard_incomplete_pair_keep_original_step_indices(self):
        self.clear(1, 20, b"", "PLANNER_RESPONSE",
                   thinking="not needed", tool_calls=[dict(name="run_command", args={"CommandLine": "example"})])
        self.clear(2, 140, b"", "GENERIC", content="only a preview")
        self.records[2]["status"] = "RUNNING"
        self.save()
        c = self.read()
        c._children.clear()  # Replaced the fixture's only subagent call.
        steps = c.steps()
        self.assertEqual([s.idx for s in steps if s.recovery == "skipped"], [1, 2])
        root = self.source.home
        mapped = map_conversation(c, steps, cwd=str(root),
                                  assets=AssetStore(root / "stage", root / "target", self.source.agy))
        self.assertEqual(set(mapped.step_map), {0, 3, 4})
        self.assertEqual(mapped.stats["cleared_skipped"], 2)
        self.assertEqual(mapped.stats["mapped_steps"], 3)
        self.assertFalse(any("call_id" in e["payload"] for e in mapped.events))
        self.assertFalse(any(x["item_type"] == "reasoning" for x in mapped.items))

    def test_keep_complete_database_pair_and_reply(self):
        self.clear(1, 20, f_str(1, "reply"), "PLANNER_RESPONSE", content="reply")
        result = fixture.proto.encode_generic_step(
            args={}, result_text="original",
            payload_any=fixture.proto.encode_tool_invoke_subagent(
                type_name="test", role="test", initial_prompt="prompt", conversation_id=fixture.CHILD))
        self.clear(2, 140, result, "GENERIC")
        self.save()
        steps = self.read().steps()
        self.assertEqual(steps[1].text, "reply")
        self.assertEqual(steps[1].calls, [steps[2].call])
        self.assertEqual(steps[2].text, "original")
        self.assertEqual(steps[2].child_id, fixture.CHILD)

    def test_empty_cleared_error_can_be_omitted(self):
        self.clear(4, 24, b"", "ERROR_MESSAGE")
        self.save()
        self.assertEqual(self.read().steps()[-1].recovery, "skipped")

    def test_null_optional_transcript_fields_are_handled_safely(self):
        self.clear(0, 19, f_msg(3, f_str(1, "hello")), "USER_INPUT", content=None, media=None)
        self.clear(1, 20, b"", "PLANNER_RESPONSE", content=None, tool_calls=None, model="original")
        self.save()
        steps = self.read().steps()
        self.assertEqual(steps[0].text, "hello")
        self.assertEqual(steps[1].calls, [steps[2].call])
        self.records[1]["tool_calls"] = "invalid"
        self.save()
        with self.assertRaisesRegex(ValueError, "tool calls"):
            self.read().steps()
