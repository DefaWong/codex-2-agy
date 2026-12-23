"""Paired, offline tests of Codex's model-visible and display histories."""
import json
import os
import tempfile
import unittest
from pathlib import Path

from agy_2_codex.assets import AssetStore
from agy_2_codex.mapper import map_agy_model_to_codex, map_conversation
from agy_2_codex.reader import ArtifactComment, Conversation, Media, Step
from codex_2_agy.agy_proto import (
    ToolCallSpec, UsageStats, encode_tool_file_edit, encode_tool_run_command,
)
from codex_2_agy.protobuf_wire import decode_fields, f_msg, f_str, f_varint


def _typed(any_msg):
    return next(v for k, _, v in decode_fields(any_msg) if k == 2)


START = 1795000000_123456789
CID = "083f02d4-7331-4bfb-bfc7-08ef99cc29d8"


def step(i, ty, text="", status=3, **kwargs):
    start = START + i * 1_000_000_000
    return Step(i, ty, status, start, start+50, start+100_000_010, text=text, **kwargs)


class TestReverseMapper(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.stage, self.codex, self.agy = root / "stage", root / "target", root / "source"
        self.agy.mkdir()
        self.assets = AssetStore(self.stage, self.codex, self.agy)
        self.conv = Conversation(CID, "", "outside-of-project", "Title", "Preview", START,
                                 START+60_000_000_000, START, 0, False, False, self.agy/"db",
                                 self.agy, self.agy/"annotation", "", str(self.agy))

    def mapped(self, steps):
        self.conv.step_count = len(steps)
        return map_conversation(self.conv, steps, cwd=str(self.agy), assets=self.assets)

    def test_paired_history_lifecycle_and_untruncated_output(self):
        source = self.agy / "complete.txt"
        text = "界\r\n" * 25000 + "\0"
        source.write_bytes(text.encode())
        call = ToolCallSpec("test_call", "run_command", '{"CommandLine":"false"}')
        payload = _typed(encode_tool_run_command("false", str(self.agy), exit_code=1))
        steps = [
            step(0, 14, "问"), step(1, 15, thinking="notes", calls=[call], model="Gemini",
                                   usage=UsageStats(input_tokens=2, cache_read_tokens=4, output_tokens=2)),
            step(2, 132, text, call=call, tool_type="RunCommand", tool_payload=payload,
                 output_path=source, output_preview="界"),
            step(3, 15, "答"), step(4, 14, "again"), step(5, 15, "done"),
        ]
        m = self.mapped(steps)
        self.assertEqual(m, self.mapped(steps))
        self.assertEqual(m.first_user, "问")
        self.assertEqual(len(m.turns), 2)
        self.assertEqual(m.turns[0]["rollout_end_ordinal"] + 1, m.turns[1]["rollout_ordinal"])
        self.assertEqual(m.turns[-1]["rollout_end_ordinal"], len(m.events))
        self.assertEqual(m.turns[0]["duration_ms"], 3100)
        self.assertEqual(m.tokens, 8)
        self.assertEqual(m.model, "gpt-6.2-sol")
        self.assertIn("test_call", m.step_map[1])
        self.assertEqual(m.step_map[2], ["test_call"])
        self.assertEqual(m.events[0]["timestamp"][-11:], ".123456789Z")
        for n, event in enumerate(m.events, 1):
            self.assertEqual(n, event["ordinal"])
        for item in m.items:
            raw = m.events[item["rollout_ordinal"] - 1]["payload"]
            self.assertEqual(item["item_id"], raw["item"]["id"])
            self.assertEqual(item["completed_at_ms"], raw["completed_at_ms"])
        command = m.items[2]["item_json"]
        self.assertEqual(command["status"], "failed")
        self.assertEqual(command["aggregatedOutput"], text)
        self.assertEqual(command["exitCode"], 1)
        matched = [e["payload"] for e in m.events if e["payload"].get("call_id") == "test_call"]
        self.assertEqual([e["type"] for e in matched], ["function_call", "function_call_output"])
        self.assertEqual(matched[-1]["output"], text)
        self.assertFalse(self.codex.exists())
        source.write_bytes(b"new")
        with self.assertRaisesRegex(ValueError, "lost bytes"):
            self.mapped(steps)

    def test_attachments_mime_mtime_media_only_and_link_rewrite(self):
        image = self.agy / "actual.jpg"
        image.write_bytes(b"\xff\xd8\xffpayload")
        os.utime(image, ns=(START, START))
        source = self.agy / "README.md"
        source.write_text("text", encoding="utf-8")
        link = source.as_uri() + "#L12"
        message = f"[docs]({link}) and literal {link}"
        media = Media(image, b"", "image/png", "", image.as_uri())
        steps = [step(0, 14, media=[media]), step(1, 15, message, links={link: source})]
        m = self.mapped(steps)
        self.assertEqual(m.first_user, "actual.jpg")
        self.assertEqual(len(self.assets.files), 2)
        item = m.items[0]["item_json"]["content"][0]
        self.assertEqual(item["type"], "localImage")
        path = Path(item["path"]).relative_to(self.codex)
        self.assertEqual((self.stage/path).read_bytes(), image.read_bytes())
        self.assertEqual((self.stage/path).stat().st_mtime_ns, START)
        model = [e["payload"] for e in m.events if e["type"] == "response_item"]
        self.assertTrue(model[0]["content"][1]["image_url"].startswith("data:image/jpeg;base64,"))
        self.assertEqual(model[-1]["content"][0]["text"], message)
        rendered = m.items[-1]["item_json"]["text"]
        self.assertIn(self.codex.as_uri(), rendered)
        self.assertIn("#L12)", rendered)
        self.assertTrue(rendered.endswith(link))
        self.assertFalse(self.codex.exists())

    def test_artifact_approval_is_passive_with_exact_checkpoint_validation(self):
        plan = self.agy / "plan v1.md"
        plan.write_bytes(b"proposal\r\n")
        review = ArtifactComment(plan.as_uri(), plan, True, "")
        original = f"Comments on artifact URI: {review.uri}\n\nThe user has approved this document.\n\n"
        checkpoint = f_msg(30, f_varint(12, 1) + f_msg(30, f_str(1, original)))
        steps = [step(0, 14, artifact_comments=[review]), step(1, 23, "summary", payload=checkpoint)]
        m = self.mapped(steps)
        self.assertEqual(m.stats["artifact_approvals"], 1)
        self.assertEqual(m.stats["artifact_reviews"], 1)
        self.assertEqual(m.stats["retained_requests"], 1)
        note, mention = m.items[0]["item_json"]["content"]
        self.assertIn("已批准", note["text"])
        self.assertIn("不授予当前操作权限", note["text"])
        self.assertIn(review.uri, note["text"])
        self.assertEqual(mention["type"], "mention")
        staged = self.stage / Path(mention["path"]).relative_to(self.codex)
        self.assertEqual(staged.read_bytes(), plan.read_bytes())
        self.assertFalse(self.codex.exists())
        request = next(e["payload"] for e in m.events if e["type"] == "response_item")
        self.assertEqual(request["role"], "user")
        self.assertEqual([part["text"] for part in request["content"]], [note["text"], mention["path"]])
        retained = next(e["payload"]["replacement_history"] for e in m.events if e["type"] == "compacted")
        self.assertEqual(retained[0], request)
        steps[1].payload = checkpoint.replace(b"v1.md", b"v2.md")
        with self.assertRaisesRegex(ValueError, "Unsupported checkpoint"):
            self.mapped(steps)

    def test_comments_preserve_existing_media_and_do_not_imply_approval(self):
        plan = self.agy / "plan.md"
        plan.write_bytes(b"proposal")
        review = ArtifactComment(plan.as_uri(), plan, False, "Needs another review")
        pdf = Media(None, b"%PDF-test", "application/pdf", "source.pdf", "")
        m = self.mapped([step(0, 14, "intro", media=[pdf], artifact_comments=[review])])
        text, first, second = m.items[0]["item_json"]["content"]
        self.assertTrue(text["text"].startswith("intro"))
        self.assertIn(review.comment, text["text"])
        self.assertNotIn("已批准", text["text"])
        self.assertEqual([first["name"], second["name"]], ["source.pdf", "plan.md"])
        self.assertEqual(m.stats["artifact_approvals"], 0)

    def test_missing_results_are_passive_and_preserve_exact_arguments(self):
        call = ToolCallSpec("missing", "run_command", '{ "CommandLine": "example" }')
        for status in (6, 7):
            steps = [step(0, 14, "question"), step(1, 15, calls=[call], status=status,
                                                   missing_result_ids={call.id}), step(2, 14, "next")]
            m = self.mapped(steps)
            self.assertEqual(m.stats["missing_tool_results"], 1)
            self.assertEqual(m.stats["calls"], 0)
            self.assertEqual(m.stats["call_outputs"], 0)
            self.assertEqual(m.step_map[1], [call.id])
            item = m.items[1]["item_json"]
            self.assertEqual(item["type"], "functionCallOutput")
            self.assertEqual(item["name"], "antigravity_missing_tool_result")
            self.assertIn("执行状态未知", item["output"])
            detail = json.loads(item["output"].split("\n", 1)[1])
            self.assertEqual(detail["arguments_json"], call.arguments_json)
            self.assertEqual(detail["id"], call.id)
            self.assertEqual(detail["name"], call.name)
            model = [e["payload"] for e in m.events if e["type"] == "response_item"]
            self.assertEqual(model[1]["output"], item["output"])
            self.assertFalse(any("call_id" in row or row["type"] == "function_call" for row in model))
        with self.assertRaisesRegex(ValueError, "Unexpected missing"):
            self.mapped([step(0, 15, calls=[call], missing_result_ids={call.id})])

    def test_structured_edits_and_subagent(self):
        edit = ToolCallSpec("c", "edit_file", '{"Path":"/tmp/notes"}')
        spawn = ToolCallSpec("d", "invoke_subagent", '{"TypeName":"researcher"}')
        payload = _typed(encode_tool_file_edit("/tmp/notes", kind=3, additions=1, deletions=1,
                                              diff_lines=[("same", 3), ("old", 2), ("new", 1)]))
        m = self.mapped([step(0, 14, "edit"), step(1, 15, calls=[edit, spawn]),
                         step(2, 132, "ok", call=edit, tool_type="FileEdit", tool_payload=payload),
                         step(3, 132, "ok", call=spawn, child_id=CID, tool_type="InvokeSubagent")])
        self.assertEqual(m.step_map[1], ["c", "d"])
        diff = m.items[1]["item_json"]["changes"][0]["diff"]
        self.assertEqual(diff, "@@ -1,2 +1,2 @@\n same\n-old\n+new\n")
        self.assertEqual(m.items[2]["item_json"]["agentThreadId"], CID)
        self.assertEqual(m.items[2]["item_json"]["agentPath"], "/root/" + CID.replace("-", ""))

    def test_errors_cancellation_checkpoint_and_no_live_instructions(self):
        self.conv.termination = 2
        steps = [step(0, 14, "first"), step(1, 101, "archived hook"), step(2, 17, "task failed"),
                 step(3, 14, "second"), step(4, 23, "checkpoint")]
        m = self.mapped(steps)
        self.assertEqual(m.turns[0]["status"], "failed")
        self.assertEqual(json.loads(m.turns[0]["error_json"])["message"], "task failed")
        self.assertEqual(m.turns[1]["status"], "interrupted")
        self.assertFalse(any(e["payload"].get("role") in ("developer", "system") for e in m.events))
        self.assertEqual([e["payload"]["message"] for e in m.events if e["type"] == "compacted"],
                         ["checkpoint"])
        self.assertEqual(m.events[-1]["payload"]["type"], "turn_aborted")

    def test_compaction_preserves_recent_input_and_separate_usage(self):
        media = Media(None, b"\x89PNG\r\n\x1a\nbytes", "image/png", "test.png", "")
        capture = f_str(1, "recent") + f_msg(2, f_str(1, "image/png"))
        payload = f_msg(30, f_varint(12, 2) + f_msg(30, capture))
        steps = [step(0, 14, "recent", media=[media]),
                 step(1, 15, "result", usage=UsageStats(input_tokens=3, output_tokens=7)),
                 step(2, 23, "checkpoint", payload=payload)]
        m = self.mapped(steps)
        checkpoint = next(e["payload"] for e in m.events if e["type"] == "compacted")
        self.assertEqual([e["role"] for e in checkpoint["replacement_history"]], ["user", "assistant"])
        self.assertEqual(checkpoint["replacement_history"][0]["content"][2]["type"], "input_image")
        self.assertEqual(checkpoint["latest_token_usage_record"]["usage"]["total_tokens"], 10)
        steps[0].text = "different"
        with self.assertRaisesRegex(ValueError, "Unsupported checkpoint"):
            self.mapped(steps)

    def test_invalid_data_aborts_before_publication(self):
        call = ToolCallSpec("bad", "run_command", "{}")
        with self.assertRaisesRegex(ValueError, "Unresolved"):
            self.mapped([step(0, 14, "go"), step(1, 15, calls=[call])])
        with self.assertRaisesRegex(ValueError, "Unpaired"):
            self.mapped([step(0, 132, call=call)])
        with self.assertRaisesRegex(ValueError, "Invalid source sequence"):
            self.mapped([step(1, 14, "bad ordering")])
        with self.assertRaisesRegex(ValueError, "outside"):
            AssetStore(self.codex / "staging", self.codex, self.agy)
        outside = self.agy.parent / "other"
        outside.write_bytes(b"content")
        link = self.agy / "link"
        link.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "Unexpected media"):
            self.mapped([step(0, 14, media=[Media(link, b"", "image/png", "", link.as_uri())])])
        self.assertFalse(self.codex.exists())

    def test_model_mapping_in_usage_and_mapped_model(self):
        self.assertEqual(map_agy_model_to_codex("gemini-4-neon-xhigh"), "gpt-6.2-sol")
        self.assertEqual(map_agy_model_to_codex("gemini-4-neon-high"), "gpt-6.2-sol")
        self.assertEqual(map_agy_model_to_codex("gemini-4-carbon-high"), "gpt-6.2-astra")
        self.assertEqual(map_agy_model_to_codex("claude-opus-5-5-high"), "gpt-6.2-astra")
        self.assertEqual(map_agy_model_to_codex("gemini-4-hydrogen-tiered-high"), "gpt-6-luna")
        self.assertEqual(map_agy_model_to_codex("gpt-6.2-sol"), "gpt-6.2-sol")
        self.assertEqual(map_agy_model_to_codex(""), "gpt-6.2-sol")

        steps = [
            step(0, 14, "hi"),
            step(1, 15, "first", model="gemini-4-neon-xhigh",
                 usage=UsageStats(input_tokens=10, cache_read_tokens=20, output_tokens=5)),
            step(2, 14, "next"),
            step(3, 15, "second", model="claude-opus-5-5-high",
                 usage=UsageStats(input_tokens=15, cache_read_tokens=30, output_tokens=8)),
        ]
        m = self.mapped(steps)
        turs = [e["payload"] for e in m.events if e["type"] == "token_usage_record"]
        self.assertEqual([t["model"] for t in turs], ["gpt-6.2-sol", "gpt-6.2-astra"])
        self.assertEqual(m.model, "gpt-6.2-astra")

    @unittest.skipUnless(os.environ.get("AGY_TEST_CODEX_BINARY"), "opt-in isolated native replay")
    def test_native_rollout_projection_from_empty_database(self):
        """Prove the rollout alone can rebuild history, independently of our SQL."""
        import sqlite3
        from contextlib import closing

        from agy_2_codex.verify import server
        from agy_2_codex.writer import iso, rollout_name

        exe = Path(os.environ["AGY_TEST_CODEX_BINARY"]).absolute()
        tool = ToolCallSpec("test_command", "run_command", '{"CommandLine":"echo sample"}')
        m = self.mapped([
            step(0, 14, "hello"),
            step(1, 101, "historical hook output"),
            step(2, 15, "working", thinking="notes", model="Gemini", calls=[tool],
                 usage=UsageStats(input_tokens=5, output_tokens=7)),
            step(3, 132, "sample\n", call=tool, tool_type="RunCommand",
                 tool_payload=_typed(encode_tool_run_command("echo sample", str(self.agy)))),
            step(4, 15, "answer"),
            step(5, 14, "follow up"),
            step(6, 23, "summary"),
            step(7, 17, "historical failure"),
        ])
        stamp = iso(START)
        base = dict(id=CID, session_id=CID, timestamp=stamp, runtime_workspace_roots=[str(self.codex)],
                    cwd=str(self.codex), source="vscode", originator="Codex Desktop",
                    cli_version="0.177.1", model_provider="openai", history_mode="paginated",
                    thread_source="user", context_window={"window_id": CID})
        records = [dict(type="session_meta", ordinal=0, timestamp=stamp, payload=base), *m.events]
        path = self.codex / rollout_name(self.conv)
        path.parent.mkdir(parents=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        with server(self.codex, exe) as rpc:
            # No turn/start, no account or plugins. Only a private synthetic fork.
            rpc.call("thread/fork", threadId=CID, cwd=str(self.codex))
            history = self.codex / "thread_history_1.sqlite"
            with closing(sqlite3.connect(history.as_uri() + "?mode=ro", uri=True)) as db:
                db.row_factory = sqlite3.Row
                for table, expected in [("thread_turns", m.turns), ("thread_items", m.items)]:
                    actual = db.execute(f"SELECT * FROM {table} WHERE thread_id=? ORDER BY rollout_ordinal",
                                        (CID,)).fetchall()
                    self.assertEqual(len(actual), len(expected))
                    for row, wanted in zip(actual, expected):
                        for key, value in wanted.items():
                            if key in ("rollout_byte_offset", "rollout_end_byte_offset"):
                                continue  # computed by writer after serialization
                            if key == "item_json":
                                native = json.loads(row[key])
                                for field, field_value in value.items():
                                    # Native code formats argv and redacts command previews.
                                    if field not in ("command", "commandActions"):
                                        self.assertEqual(native.get(field), field_value, field)
                            elif key == "error_json":
                                self.assertEqual(json.loads(row[key] or "null"), json.loads(value or "null"))
                            elif key == "created_at_ms":
                                self.assertEqual(row[key], wanted["started_at_ms"])
                            else:
                                self.assertEqual(row[key], value, key)
