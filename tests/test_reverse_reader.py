"""Synthetic source-only tests; no machine-specific paths or profiles."""
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from agy_2_codex.reader import _sql_time, discover, one
from codex_2_agy import agy_proto as proto
from codex_2_agy.agy_store import CONVERSATION_DB_DDL, SUMMARIES_DB_DDL, format_go_utc_datetime
from codex_2_agy.protobuf_wire import f_msg, f_str, f_varint

CID = "aaaaaaaa-1234-4234-9234-aaaaaaaaaaaa"
CHILD = "bbbbbbbb-1234-4234-9234-bbbbbbbbbbbb"
PID = "cccccccc-1234-4234-9234-cccccccccccc"
START = 1_699_876_543_210


class ReverseReaderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.agy = self.home / "antigravity"
        self.summaries = self.agy / "conversation_summaries.db"
        self.db = self.agy / "conversations" / f"{CID}.db"
        self.db.parent.mkdir(parents=True)
        self.brain = self.agy / "brain" / CID
        self.brain.mkdir(parents=True)
        self.output = self.brain / "full output.txt"
        self.output.write_bytes("line1\r\n中文\x00\n".encode())
        self.annotation = self.agy / "annotations" / f"{CID}.pbtxt"
        self.annotation.parent.mkdir()
        self.annotation.write_text(proto.encode_annotations_pbtxt(title="Test", pinned=True))
        self.project = self.home / "config/projects" / f"{PID}.json"
        self.project.parent.mkdir(parents=True)
        self.project.write_text(json.dumps({
            "id": PID, "name": "Test", "projectResources": {"resources": [{"folderUri": self.home.as_uri()}]},
        }))
        with closing(sqlite3.connect(self.summaries)) as db:
            db.executescript(SUMMARIES_DB_DDL)
        call = proto.ToolCallSpec("call1", "invoke_subagent", "{}")
        self._add(CID, [
            (14, 19, proto.encode_user_input("", media=[
                proto.MediaAttachment("application/pdf", "", inline_data=b"%PDF-test")])),
            (15, 20, proto.encode_planner_response(
                response=f"[output]({self.output.as_uri()}#L1)", thinking="text", tool_calls=[call])),
            (132, 140, proto.encode_generic_step(
                args={}, result_text="preview", full_output_uri=self.output.as_uri(),
                payload_any=proto.encode_tool_invoke_subagent(
                    type_name="test", role="test", initial_prompt="prompt", conversation_id=CHILD))),
            (23, 30, f_str(5, "summary")),
            (17, 24, f_msg(3, proto.encode_error_details("error", "details"))),
        ], call)
        self._add(CHILD, [(101, 114, proto.encode_system_message("example"))])
        # A sparse transcript is normal. Its sequence is not an index.
        logs = self.brain / ".system_generated/logs"
        logs.mkdir(parents=True)
        (logs / "transcript_full.jsonl").write_text(json.dumps(
            {"type": "PLANNER_RESPONSE", "step_index": 1, "model": "test-model"}))

    def _add(self, cid, bodies, call=None):
        child = cid == CHILD
        parent = CID if child else ""
        workspaces = [proto.WorkspaceInfo(self.home.as_uri())]
        meta = proto.encode_trajectory_metadata(
            workspaces=workspaces, created_at_ms=START, initialization_state_id="state",
            project_id=PID, root_conversation_id=CID, parent_conversation_id=parent,
            nesting_depth=int(child), subagent_type_name="test" if child else "", subagent_prompt="prompt")
        summary = proto.encode_cascade_trajectory_summary(
            summary="Test", step_count=len(bodies), last_modified_ms=START+98, trajectory_id="trajectory",
            created_ms=START, workspaces=workspaces, last_user_input_ms=0 if child else START+1,
            last_user_input_step_index=0, annotations_bytes=b"", trajectory_metadata_bytes=meta, is_subagent=child)
        with closing(sqlite3.connect(self.summaries)) as db, db:
            db.execute("""INSERT INTO conversation_summaries
                (conversation_id, title, step_count, last_modified_time, workspace_uris, status, project_id,
                parent_conversation_id, nesting_depth, last_user_input_time, raw_summary)
                VALUES(?, 'Test', ?, ?, '[]','CASCADE_RUN_STATUS_IDLE',?,?,?,?,?)""",
                       (cid, len(bodies), format_go_utc_datetime(START+98), PID, parent, int(child),
                        format_go_utc_datetime(0 if child else START+1), summary))
        with closing(sqlite3.connect(self.db.with_name(f"{cid}.db"))) as db, db:
            db.executescript(CONVERSATION_DB_DDL)
            db.execute("INSERT INTO trajectory_meta VALUES ('trajectory',?,4,1)", (cid,))
            db.execute("INSERT INTO trajectory_metadata_blob VALUES ('main',?)", (meta,))
            for idx, (ty, tag, body) in enumerate(bodies):
                data = proto.encode_step_metadata(
                    created_at_ms=START+1+idx, started_at_ms=START+2+idx, completed_at_ms=START+3+idx,
                    source=2, execution_id="run", trajectory_id="trajectory", step_index=idx, cascade_id=cid,
                    content_id="content", tool_call=call if ty == 132 else None)
                payload = proto.encode_cortex_step(step_type=ty, status=3, metadata_bytes=data,
                                                   body_field_number=tag, body_bytes=body)
                db.execute("INSERT INTO steps(idx,step_type,status,metadata,step_payload) VALUES(?,?,3,?,?)",
                           (idx, ty, data, payload))

    def replace_step(self, idx, tag, body, status=3):
        with closing(sqlite3.connect(self.db)) as db, db:
            ty, meta = db.execute("SELECT step_type,metadata FROM steps WHERE idx=?", (idx,)).fetchone()
            payload = proto.encode_cortex_step(step_type=ty, status=status, metadata_bytes=meta,
                                               body_field_number=tag, body_bytes=body)
            db.execute("UPDATE steps SET status=?,step_payload=? WHERE idx=?", (status, payload, idx))

    def test_artifact_reviews_keep_original_files_and_require_explicit_approval(self):
        plan = self.brain / "design plan.md"
        plan.write_bytes(b"current plan")
        whole = f_msg(5, b"", omit_empty=False)
        approval = f_str(1, plan.as_uri()) + f_varint(7, 1) + whole
        comment = f_str(1, self.output.as_uri()) + f_str(4, "review notes") + whole
        self.replace_step(0, 19, f_msg(7, approval) + f_msg(7, comment))
        conv = discover(self.home, None).conversations[CID]
        user = conv.steps()[0]
        self.assertEqual(user.text, "")
        self.assertFalse(user.media)
        self.assertEqual([(a.path, a.approved, a.comment) for a in user.artifact_comments],
                         [(plan, True, ""), (self.output, False, "review notes")])
        self.assertIn(plan, conv.dependencies())
        original = conv.fingerprint()
        plan.write_bytes(b"modified plan")
        self.assertNotEqual(discover(self.home, None).conversations[CID].fingerprint(), original)

    def test_rejects_ambiguous_or_external_artifact_approvals(self):
        local = f_str(1, self.output.as_uri())
        whole = f_msg(5, b"", omit_empty=False)
        for invalid in (local + f_varint(7, 1), local + whole + f_varint(7, 9),
                        local + local + whole + f_varint(7, 1), local + whole + f_msg(2, b"x") + f_varint(7, 1),
                        local + whole, local + whole + f_varint(7, 1) + f_varint(7, 2)):
            self.replace_step(0, 19, f_msg(7, invalid))
            with self.assertRaisesRegex(ValueError, "artifact comment"):
                discover(self.home, None).conversations[CID].steps()
        self.replace_step(0, 19, f_msg(7, f_str(1, self.project.as_uri()) + whole + f_varint(7, 1)))
        with self.assertRaisesRegex(ValueError, "outside"):
            discover(self.home, None).conversations[CID].steps()

    def test_unmatched_calls_only_allowed_for_explicitly_interrupted_planners(self):
        paired = proto.ToolCallSpec("call1", "invoke_subagent", "{}")
        missing = proto.ToolCallSpec("call2", "run_command", '{"CommandLine":"example"}')
        body = proto.encode_planner_response(tool_calls=[paired, missing])
        for status in (6, 7):
            self.replace_step(1, 20, body, status)
            planner = discover(self.home, None).conversations[CID].steps()[1]
            self.assertEqual(planner.missing_result_ids, {"call2"})
            self.assertEqual(planner.calls, [paired, missing])
        for status in (3, 4):
            self.replace_step(1, 20, body, status)
            with self.assertRaisesRegex(ValueError, "Incomplete history"):
                discover(self.home, None).conversations[CID].steps()
        self.replace_step(1, 20, proto.encode_planner_response(tool_calls=[missing]), 7)
        with self.assertRaisesRegex(ValueError, "Unmatched tool"):
            discover(self.home, None).conversations[CID].steps()

    def test_reads_full_steps_and_preserves_source(self):
        before = {p: p.stat().st_mtime_ns for p in self.home.rglob("*")}
        inv = discover(self.home, None)
        c = inv.conversations[CID]
        self.assertEqual(c.created_ns, START * 10**6)
        self.assertEqual(c.recency_ns, (START+1) * 10**6)
        self.assertEqual(c.updated_ns, (START+98) * 10**6)
        self.assertTrue(c.pinned)
        self.assertEqual(inv.projects[PID].created_ns, c.created_ns)
        user, planner, tool, checkpoint, error = c.steps()
        self.assertEqual(user.media[0].data, b"%PDF-test")
        self.assertEqual(user.text, "")
        self.assertEqual(planner.model, "test-model")
        self.assertEqual(planner.links, {self.output.as_uri()+"#L1": self.output})
        self.assertEqual(planner.thinking, "text")
        self.assertEqual(tool.call, planner.calls[0])
        self.assertEqual(tool.text.encode(), self.output.read_bytes())
        self.assertEqual(tool.output_preview, "preview")
        self.assertEqual(tool.output_path, self.output)
        self.assertEqual(tool.child_id, CHILD)
        self.assertEqual(checkpoint.text, "summary")
        self.assertEqual(error.text, "details")
        child = inv.conversations[CHILD]
        self.assertEqual(child.agent_prompt, "prompt")
        self.assertEqual(child.recency_ns, child.created_ns)
        self.assertEqual(child.steps()[0].text, "example")
        inv.verify_unchanged()
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.home.rglob("*")})

    def test_forward_exclusions_and_resumed_conversation(self):
        manifest = self.home / "manifest.json"
        manifest.write_text(json.dumps({"version": 1, "conversations": {
            cid: {"step_count": n, "project_id": PID, "is_subagent": cid == CHILD}
            for cid, n in ((CID, 5), (CHILD, 1))}}))
        inv = discover(self.home, manifest)
        self.assertEqual(inv.skipped, {CID, CHILD})
        self.assertFalse(inv.conversations or inv.conflicts)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO gen_metadata(idx) VALUES(0)")
        self.assertTrue(discover(self.home, manifest).conflicts)

    def test_revalidates_without_confusing_views_with_edits(self):
        inv = discover(self.home, None)
        original = inv.conversations[CID].fingerprint()
        self.annotation.write_text(proto.encode_annotations_pbtxt(
            title="Test", pinned=True, last_user_view_time_ms=START+1000))
        os.utime(self.db, (1, 1))
        with self.assertRaisesRegex(ValueError, "changed"):
            inv.verify_unchanged()
        self.assertEqual(discover(self.home, None).conversations[CID].fingerprint(), original)
        self.output.write_bytes(b"edited")
        self.assertNotEqual(discover(self.home, None).conversations[CID].fingerprint(), original)

    def test_refuses_wal_or_symlinked_output(self):
        outside = self.home / "outside"
        self.output.rename(outside)
        self.output.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "outside"):
            discover(self.home, None).conversations[CID].steps()
        Path(str(self.db) + "-wal").write_bytes(b"live")
        with self.assertRaisesRegex(ValueError, "wal"):
            discover(self.home, None)

    def test_orphan_detection_ignores_nonconversation_storage(self):
        (self.brain.parent / "tempmediaStorage").mkdir()
        self.assertFalse(discover(self.home, None).conflicts)
        (self.brain.parent / PID).mkdir()
        self.assertIn("orphaned", discover(self.home, None).conflicts[0])

    def test_nanoseconds_and_timezone_offsets(self):
        self.assertEqual(_sql_time("1970-01-01 08:00:01.000000009+08:00"), 1_000_000_009)
        self.assertEqual(_sql_time("1970-01-01T00:00:01.999999Z"), 1_999_999_000)

    def test_detects_mismatched_call_and_metadata(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            payload = db.execute("SELECT step_payload FROM steps WHERE idx=1").fetchone()[0]
            self.assertTrue(one(payload, 20))
            db.execute("UPDATE steps SET step_payload=? WHERE idx=1", (payload.replace(b"call1", b"call2"),))
        with self.assertRaisesRegex(ValueError, "Unmatched tool"):
            discover(self.home, None).conversations[CID].steps()
        with closing(sqlite3.connect(self.summaries)) as db, db:
            db.execute("UPDATE conversation_summaries SET last_modified_time=?", (format_go_utc_datetime(START),))
        with self.assertRaisesRegex(ValueError, "timestamps"):
            discover(self.home, None)


if __name__ == "__main__":
    unittest.main()
